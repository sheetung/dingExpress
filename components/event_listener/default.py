from __future__ import annotations

import os
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Tuple

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
import pytz

from langbot_plugin.api.definition.components.common.event_listener import EventListener
from langbot_plugin.api.entities import events, context
from langbot_plugin.api.entities.builtin.platform import message as platform_message


PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from providers import HttpTrackingProvider, TrackingResult
from storage import JsonTrackingStore


class DefaultEventListener(EventListener):
    COMMAND = "/ddex"
    DELIVERED_KEYWORDS = ["已签收", "签收", "派送成功", "已取件", "已领取", "已完成", "已送达"]

    async def initialize(self):
        await super().initialize()

        config = self.plugin.get_config()
        self.time_zone = config.get("time_zone", "Asia/Shanghai")
        self.enable_scheduled_reminders = config.get("enable_scheduled_reminders", True)
        self.reminder_time = config.get("reminder_time", "09:00")
        self.delivered_keywords = self.DELIVERED_KEYWORDS
        self.api_key = config.get("api_key", "")
        provider_config = os.path.join(PROJECT_ROOT, "providers", "uapis.json")
        self.provider = HttpTrackingProvider(provider_config, api_key=self.api_key)
        transfer_dir = os.environ.get("LANGBOT_PLUGIN_FILE_STORAGE_DIR")
        data_dir = Path(PROJECT_ROOT) / "data"
        if transfer_dir:
            data_dir = Path(transfer_dir).parent / "data"
        elif PROJECT_ROOT == "/plugin":
            data_dir = Path("/data")
        self.store = JsonTrackingStore(str(data_dir / "shipments.json"))

        self.scheduler = AsyncIOScheduler(timezone=pytz.timezone(self.time_zone))
        self._start_scheduler()

        @self.handler(events.PersonMessageReceived)
        async def handle_ddex(event_context: context.EventContext):
            message = self._message_text(event_context.event.message_chain)
            if not message.startswith(self.COMMAND):
                return

            args = message[len(self.COMMAND):].strip()
            await self._handle_command(event_context, args)
            event_context.prevent_default()

    async def _handle_command(self, event_context: context.EventContext, args: str) -> None:
        target_type, target_id = self._target_from_event(event_context.event)

        if not args or args in {"help", "帮助"}:
            await self._reply(event_context, self._help_text())
            return

        if args in {"list", "列表"}:
            records = await self.store.list_by_target(target_type, target_id)
            await self._reply(event_context, self._format_record_list(records))
            return

        if args in {"check", "检查"}:
            await self._manual_check(event_context, target_type, target_id)
            return

        if args.startswith(("del ", "删除 ", "stop ", "停止 ")):
            tracking_number = args.split(maxsplit=1)[1].strip() if len(args.split(maxsplit=1)) > 1 else ""
            if not tracking_number:
                await self._reply(event_context, "请输入要删除的快递单号，例如：/ddex del SF123456789CN")
                return
            removed = await self.store.remove(target_type, target_id, tracking_number)
            await self._reply(event_context, "已删除该快递提醒。" if removed else "没有找到这个快递单号。")
            return

        parts = args.split()
        tracking_number = parts[0].strip()
        if not self._looks_like_tracking_number(tracking_number):
            await self._reply(event_context, "请输入正确的快递单号，例如：/ddex SF123456789CN")
            return

        extra_params = self._parse_query_options(parts[1:])
        await self._query_record_and_reply(event_context, tracking_number, target_type, target_id, extra_params)

    async def _query_record_and_reply(
        self,
        event_context: context.EventContext,
        tracking_number: str,
        target_type: str,
        target_id: str,
        extra_params: Dict[str, str],
    ) -> None:
        try:
            result = await self.provider.query(tracking_number, extra_params)
        except Exception as exc:
            await self._reply(event_context, f"查询失败：{exc}")
            return

        bot_uuid = await event_context.get_bot_uuid()
        record = await self.store.upsert({
            "tracking_number": tracking_number,
            "target_type": target_type,
            "target_id": target_id,
            "user_id": str(event_context.event.sender_id),
            "bot_uuid": bot_uuid,
            "query_params": extra_params,
            "active": True,
        })

        text = self._format_tracking_result(result)
        await self.store.update_check_result(record["key"], result.status, result.latest_text)

        if self._is_delivered(result):
            await self.store.mark_inactive(record["key"], "delivered")
            text += "\n\n检测到快递已签收，后续不会再定时检查。"
        elif self.enable_scheduled_reminders:
            text += "\n\n已记录该单号，会按设置时间每天提醒。"
        else:
            text += "\n\n已记录该单号；当前未开启定时提醒。"

        await self._reply(event_context, text)

    async def _manual_check(self, event_context: context.EventContext, target_type: str, target_id: str) -> None:
        records = await self.store.list_active(target_type, target_id)
        if not records:
            await self._reply(event_context, "当前没有需要检查的快递。")
            return

        messages = await self._check_records(records)
        await self._reply(event_context, "\n\n".join(messages) if messages else "没有查询到新的快递信息。")

    def _start_scheduler(self) -> None:
        if not self.enable_scheduled_reminders:
            return
        hour, minute = self._parse_reminder_time(self.reminder_time)
        self.scheduler.add_job(
            self._scheduled_check,
            CronTrigger(hour=hour, minute=minute, timezone=pytz.timezone(self.time_zone)),
            name="dingExpress daily tracking reminder",
        )
        self.scheduler.start()

    async def _scheduled_check(self) -> None:
        records = await self.store.list_active()
        if not records:
            return

        grouped: Dict[Tuple[str, str, str], List[dict]] = defaultdict(list)
        for record in records:
            grouped[(record.get("bot_uuid", ""), record["target_type"], str(record["target_id"]))].append(record)

        for (bot_uuid, target_type, target_id), target_records in grouped.items():
            if not bot_uuid:
                continue
            messages = await self._check_records(target_records, brief=True)
            if not messages:
                continue
            try:
                await self.plugin.send_message(
                    bot_uuid=bot_uuid,
                    target_type=target_type,
                    target_id=target_id,
                    message_chain=platform_message.MessageChain([
                        platform_message.Plain(text="快递定时提醒\n\n" + "\n\n".join(messages))
                    ]),
                )
            except Exception as exc:
                print(f"dingExpress 定时提醒发送失败: {exc}")

    async def _check_records(self, records: List[dict], brief: bool = False) -> List[str]:
        messages = []
        for record in records:
            tracking_number = record["tracking_number"]
            try:
                result = await self.provider.query(tracking_number, record.get("query_params", {}))
                await self.store.update_check_result(record["key"], result.status, result.latest_text)
                text = self._format_brief_tracking_result(result) if brief else self._format_tracking_result(result)
                if self._is_delivered(result):
                    await self.store.mark_inactive(record["key"], "delivered")
                    text += "\n检测到已签收，后续不再检查。"
                messages.append(text)
            except Exception as exc:
                messages.append(f"{tracking_number}\n查询失败：{exc}")
        return messages

    def _format_tracking_result(self, result: TrackingResult) -> str:
        lines = [f"快递单号：{result.tracking_number}"]
        if result.carrier:
            lines.append(f"快递公司：{result.carrier}")
        if result.status:
            lines.append(f"当前状态：{result.status}")
        if result.traces:
            lines.append("物流轨迹：")
            for trace in result.traces[:5]:
                parts = [trace.time, trace.location, trace.text]
                lines.append(" - " + " ".join(part for part in parts if part).strip())
        elif result.latest_text:
            lines.append(f"最新信息：{result.latest_text}")
        else:
            lines.append("暂未查询到物流轨迹。")
        return "\n".join(lines)

    def _format_brief_tracking_result(self, result: TrackingResult) -> str:
        lines = [f"快递单号：{result.tracking_number}"]
        if result.carrier:
            lines.append(f"快递公司：{result.carrier}")
        lines.append(f"当前状态：{result.status or result.latest_text or '暂未查询到物流状态。'}")
        return "\n".join(lines)

    def _format_record_list(self, records: List[dict]) -> str:
        if not records:
            return "当前没有记录的快递。"
        lines = ["已记录的快递："]
        for record in records:
            active_text = "提醒中" if record.get("active", True) else "已停止"
            lines.append(f"- {record['tracking_number']} ({active_text})")
            if record.get("last_summary"):
                lines.append(f"  最新：{record['last_summary']}")
        return "\n".join(lines)

    def _is_delivered(self, result: TrackingResult) -> bool:
        haystack = "\n".join([
            result.status,
            result.latest_text,
            "\n".join(trace.text for trace in result.traces[:3]),
        ])
        return any(keyword and keyword in haystack for keyword in self.delivered_keywords)

    def _target_from_event(self, event) -> Tuple[str, str]:
        launcher_type = getattr(event, "launcher_type", "person")
        if launcher_type == "group":
            return "group", str(event.launcher_id)
        return "person", str(event.sender_id)

    def _message_text(self, message_chain) -> str:
        return "".join(
            element.text for element in message_chain
            if isinstance(element, platform_message.Plain)
        ).strip()

    async def _reply(self, event_context: context.EventContext, text: str) -> None:
        await event_context.reply(
            platform_message.MessageChain([platform_message.Plain(text=text)])
        )

    def _help_text(self) -> str:
        return (
            "dingExpress 快递提醒\n"
            "/ddex 快递单号 - 查询并记录快递\n"
            "/ddex 快递单号 手机尾号 - 需要验证时带手机尾号查询\n"
            "/ddex list - 查看当前会话记录\n"
            "/ddex check - 手动检查当前会话全部未签收快递\n"
            "/ddex del 快递单号 - 删除提醒"
        )

    def _parse_reminder_time(self, value: str) -> Tuple[int, int]:
        match = re.match(r"^(\d{1,2}):(\d{1,2})$", str(value).strip())
        if not match:
            return 9, 0
        hour = min(max(int(match.group(1)), 0), 23)
        minute = min(max(int(match.group(2)), 0), 59)
        return hour, minute

    def _parse_keywords(self, value) -> List[str]:
        if isinstance(value, list):
            return [str(item).strip() for item in value if str(item).strip()]
        return [item.strip() for item in str(value).split(",") if item.strip()]

    def _looks_like_tracking_number(self, value: str) -> bool:
        return bool(re.match(r"^[A-Za-z0-9-]{6,40}$", value))

    def _parse_query_options(self, parts: List[str]) -> Dict[str, str]:
        for part in parts:
            if re.fullmatch(r"\d{4}", part):
                return {"phone": part}
            if part.startswith("phone="):
                phone = part.split("=", 1)[1].strip()
                if re.fullmatch(r"\d{4}", phone):
                    return {"phone": phone}
        return {}

    async def terminate(self):
        if getattr(self, "scheduler", None) and self.scheduler.running:
            self.scheduler.shutdown()
        await super().terminate()
