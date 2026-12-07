from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
import os
from typing import Any, Dict, Iterable, List, Optional

import aiohttp


logger = logging.getLogger("dingExpress.provider")


@dataclass
class TrackingTrace:
    time: str = ""
    text: str = ""
    location: str = ""


@dataclass
class TrackingResult:
    tracking_number: str
    carrier: str = ""
    status: str = ""
    traces: List[TrackingTrace] = field(default_factory=list)
    raw: Dict[str, Any] = field(default_factory=dict)

    @property
    def latest_text(self) -> str:
        if self.traces:
            trace = self.traces[0]
            parts = [trace.time, trace.location, trace.text]
            return " ".join(part for part in parts if part).strip()
        return self.status


class HttpTrackingProvider:
    """Config-driven HTTP tracking provider.

    The request and response mapping live in a JSON file so provider changes do
    not require touching command or scheduler code.
    """

    def __init__(self, config_path: str, api_key: str = ""):
        self.config_path = config_path
        self.api_key = api_key
        self.config = self._load_config(config_path)

    async def query(self, tracking_number: str, extra_params: Optional[Dict[str, str]] = None) -> TrackingResult:
        method = str(self.config.get("method", "GET")).upper()
        url = self.config["url"]
        timeout = aiohttp.ClientTimeout(total=int(self.config.get("timeout", 15)))
        headers = self._build_headers()
        params = dict(self.config.get("params", {}))
        number_param = self.config.get("tracking_number_param", "number")
        params[number_param] = tracking_number
        if extra_params:
            params.update({key: value for key, value in extra_params.items() if value})

        self._log_request(method, url, params, headers)

        async with aiohttp.ClientSession(timeout=timeout) as session:
            if method == "POST":
                async with session.post(url, json=params, headers=headers, ssl=False) as response:
                    payload = await self._read_json(response, method, url, params)
            else:
                async with session.get(url, params=params, headers=headers, ssl=False) as response:
                    payload = await self._read_json(response, method, url, params)

        self._raise_for_api_error(payload)
        return self._normalize(tracking_number, payload)

    def _load_config(self, config_path: str) -> Dict[str, Any]:
        if not os.path.exists(config_path):
            raise FileNotFoundError(f"快递 API 配置不存在: {config_path}")
        with open(config_path, "r", encoding="utf-8") as file:
            return json.load(file)

    def _build_headers(self) -> Dict[str, str]:
        headers = dict(self.config.get("headers", {}))
        if not self.api_key:
            return headers

        auth_headers = dict(self.config.get("auth_headers", {}))
        for key, value in auth_headers.items():
            headers[key] = str(value).format(api_key=self.api_key)
        return headers

    async def _read_json(
        self,
        response: aiohttp.ClientResponse,
        method: str,
        url: str,
        params: Dict[str, str],
    ) -> Dict[str, Any]:
        text = await response.text()
        payload: Dict[str, Any] = {}
        try:
            parsed = json.loads(text) if text else {}
            if isinstance(parsed, dict):
                payload = parsed
        except json.JSONDecodeError:
            payload = {}

        self._log_response(response.status, method, url, params, text)

        if response.status >= 400:
            message = payload.get("message") or payload.get("msg") or text[:200]
            if response.status == 404 or payload.get("code") == "NO_TRACKING_DATA":
                message = f"{message}。如果是顺丰等需要验证的快递，请使用 /ddex 单号 手机尾号 再试。"
            raise RuntimeError(f"快递 API 请求失败: HTTP {response.status} {message}")
        try:
            data = payload or json.loads(text)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"快递 API 返回不是 JSON: {text[:200]}") from exc
        if not isinstance(data, dict):
            raise RuntimeError("快递 API 返回格式不正确")
        return data

    def _raise_for_api_error(self, payload: Dict[str, Any]) -> None:
        success_codes = set(self.config.get("success_codes", [0, 200]))
        code_path = self.config.get("response_code_path")
        code = self._get_path(payload, code_path) if code_path else payload.get("code", payload.get("status"))
        success = payload.get("success")
        if success is False:
            raise RuntimeError(str(payload.get("message") or payload.get("msg") or "快递 API 查询失败"))
        if code is not None and code not in success_codes and str(code) not in {str(item) for item in success_codes}:
            raise RuntimeError(str(payload.get("message") or payload.get("msg") or f"快递 API 返回错误码: {code}"))

    def _normalize(self, tracking_number: str, payload: Dict[str, Any]) -> TrackingResult:
        paths = self.config.get("response_paths", {})
        carrier = self._first_path(payload, paths.get("carrier", []))
        status = self._first_path(payload, paths.get("status", []))
        trace_items = self._first_path(payload, paths.get("traces", []), raw=True)
        traces = self._normalize_traces(trace_items, paths)

        return TrackingResult(
            tracking_number=tracking_number,
            carrier=str(carrier or ""),
            status=str(status or ""),
            traces=traces,
            raw=payload,
        )

    def _normalize_traces(self, trace_items: Any, paths: Dict[str, Any]) -> List[TrackingTrace]:
        if isinstance(trace_items, dict):
            trace_items = list(trace_items.values())
        if not isinstance(trace_items, list):
            return []

        traces: List[TrackingTrace] = []
        for item in trace_items:
            if isinstance(item, str):
                traces.append(TrackingTrace(text=item))
                continue
            if not isinstance(item, dict):
                continue
            traces.append(
                TrackingTrace(
                    time=str(self._first_path(item, paths.get("trace_time", [])) or ""),
                    text=str(self._first_path(item, paths.get("trace_text", [])) or ""),
                    location=str(self._first_path(item, paths.get("trace_location", [])) or ""),
                )
            )
        return traces

    def _first_path(self, data: Dict[str, Any], paths: Iterable[str], raw: bool = False) -> Any:
        for path in paths:
            value = self._get_path(data, path)
            if value not in (None, "", [], {}):
                return value if raw else self._stringify(value)
        return None

    def _get_path(self, data: Dict[str, Any], path: str) -> Any:
        value: Any = data
        for part in path.split("."):
            if isinstance(value, dict) and part in value:
                value = value[part]
            elif isinstance(value, list) and part.isdigit():
                index = int(part)
                if index >= len(value):
                    return None
                value = value[index]
            else:
                return None
        return value

    def _stringify(self, value: Any) -> str:
        if isinstance(value, (dict, list)):
            return json.dumps(value, ensure_ascii=False)
        return str(value)

    def _log_request(self, method: str, url: str, params: Dict[str, str], headers: Dict[str, str]) -> None:
        print(
            "[dingExpress] request "
            f"method={method} url={url} params={params} "
            f"api_key_configured={bool(self.api_key)} headers={self._safe_headers(headers)}"
        )
        logger.info(
            "request method=%s url=%s params=%s api_key_configured=%s headers=%s",
            method,
            url,
            params,
            bool(self.api_key),
            self._safe_headers(headers),
        )

    def _log_response(
        self,
        status: int,
        method: str,
        url: str,
        params: Dict[str, str],
        body: str,
    ) -> None:
        body_preview = body[:1000].replace("\n", "\\n")
        print(
            "[dingExpress] response "
            f"status={status} method={method} url={url} params={params} body={body_preview}"
        )
        logger.info(
            "response status=%s method=%s url=%s params=%s body=%s",
            status,
            method,
            url,
            params,
            body_preview,
        )

    def _safe_headers(self, headers: Dict[str, str]) -> Dict[str, str]:
        safe = dict(headers)
        for key in list(safe.keys()):
            if key.lower() in {"authorization", "x-api-key", "token"}:
                safe[key] = "***"
        return safe
