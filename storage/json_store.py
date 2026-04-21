from __future__ import annotations

import asyncio
from datetime import datetime
import json
import os
from typing import Any, Dict, List, Optional


class JsonTrackingStore:
    def __init__(self, file_path: str):
        self.file_path = file_path
        self._lock = asyncio.Lock()
        os.makedirs(os.path.dirname(file_path), exist_ok=True)

    async def upsert(self, record: Dict[str, Any]) -> Dict[str, Any]:
        async with self._lock:
            data = self._load()
            key = self._record_key(record["target_type"], record["target_id"], record["tracking_number"])
            existing = data["shipments"].get(key, {})
            merged = {
                **existing,
                **record,
                "key": key,
                "updated_at": self._now(),
            }
            merged.setdefault("created_at", self._now())
            merged.setdefault("active", True)
            data["shipments"][key] = merged
            self._save(data)
            return merged

    async def list_active(self, target_type: Optional[str] = None, target_id: Optional[str] = None) -> List[Dict[str, Any]]:
        async with self._lock:
            records = list(self._load()["shipments"].values())
        return [
            item for item in records
            if item.get("active", True)
            and (target_type is None or item.get("target_type") == target_type)
            and (target_id is None or str(item.get("target_id")) == str(target_id))
        ]

    async def list_by_target(self, target_type: str, target_id: str) -> List[Dict[str, Any]]:
        async with self._lock:
            records = list(self._load()["shipments"].values())
        return [
            item for item in records
            if item.get("target_type") == target_type and str(item.get("target_id")) == str(target_id)
        ]

    async def mark_inactive(self, key: str, reason: str) -> None:
        async with self._lock:
            data = self._load()
            record = data["shipments"].get(key)
            if not record:
                return
            record["active"] = False
            record["inactive_reason"] = reason
            record["delivered_at"] = self._now()
            record["updated_at"] = self._now()
            self._save(data)

    async def update_check_result(self, key: str, status: str, summary: str) -> None:
        async with self._lock:
            data = self._load()
            record = data["shipments"].get(key)
            if not record:
                return
            record["last_status"] = status
            record["last_summary"] = summary
            record["last_check_at"] = self._now()
            record["updated_at"] = self._now()
            self._save(data)

    async def remove(self, target_type: str, target_id: str, tracking_number: str) -> bool:
        async with self._lock:
            data = self._load()
            key = self._record_key(target_type, target_id, tracking_number)
            existed = data["shipments"].pop(key, None) is not None
            if existed:
                self._save(data)
            return existed

    def _load(self) -> Dict[str, Any]:
        if not os.path.exists(self.file_path):
            return {"shipments": {}}
        with open(self.file_path, "r", encoding="utf-8") as file:
            try:
                data = json.load(file)
            except json.JSONDecodeError:
                data = {"shipments": {}}
        data.setdefault("shipments", {})
        return data

    def _save(self, data: Dict[str, Any]) -> None:
        tmp_path = f"{self.file_path}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=False, indent=2)
        os.replace(tmp_path, self.file_path)

    def _record_key(self, target_type: str, target_id: str, tracking_number: str) -> str:
        return f"{target_type}:{target_id}:{tracking_number}"

    def _now(self) -> str:
        return datetime.now().isoformat(timespec="seconds")
