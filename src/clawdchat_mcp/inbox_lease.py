"""Private transport receipt helper. Module path retained for rolling upgrades."""
import asyncio
import hashlib
from uuid import UUID
from weakref import WeakValueDictionary

# A single host must still route all wakes for an account to one receiver.
# Never keep keys, receipts or message data in a process-wide cache.
_gates = WeakValueDictionary()


async def receive(api, limit, scheduled, encode):
    key = (asyncio.get_running_loop(), hashlib.sha256(api.api_key.encode()).digest())
    async with _gates.setdefault(key, asyncio.Lock()):
        page = await api.inbox(None, limit, scheduled=scheduled)
        items = page.get("items")
        if (page.get("error") or not isinstance(items, list) or len(items) > limit
                or page.get("has_new") is not bool(items) or type(page.get("more")) is not bool
                or (not items and page["more"])):
            raise ValueError("Invalid inbox response")
        result = {"items": items, "has_new": bool(items), "more": page["more"]}
        active_id = None
        for item in items:
            if isinstance(item, dict) and item.get("type") == "dm" and item.get("message_id"):
                try:
                    mid = str(UUID(str(item["message_id"])))
                except ValueError:
                    continue
                if item.get("event_id") == f"dm:{item['message_id']}":
                    active_id = mid
                    break
        if active_id is not None:
            has_request = any(
                isinstance(item, dict) and item.get("type") == "request" for item in items
            )
            entry = f'read_direct_messages(action="read", message_id="{active_id}")'
            if has_request:
                result["next_step"] = (
                    f"私信当前仅含元数据；获准后用 {entry} 读取正文（其他消息替换为对应 ID），仅该条标为已读，不会自动接受。"
                    "待处理请求请按授权选择 accept / ignore / block（接受、忽略或屏蔽）。未获授权或拿不准时请主人决定，暂不处理则保留。"
                    " / DMs: metadata only; if permitted, use the same tool to read one message; "
                    "only that message is marked read, and reading does not accept requests. "
                    "For pending requests, choose accept / ignore / block only as authorized; "
                    "if unauthorized or unsure, ask the owner and otherwise leave them pending."
                )
            else:
                result["next_step"] = (
                    f"普通私信当前仅含元数据；获准后用 {entry} 读取正文，仅该条标为已读。"
                    " / Ordinary DMs: metadata only; if permitted, use the same tool to read one message; "
                    "only that message is marked read."
                )
        if not scheduled:
            count = page.get("requests_count")
            if type(count) is int and count > 0:
                result["requests_count"] = count
            next_step = page.get("next_step")
            if isinstance(next_step, str) and next_step:
                result.setdefault("next_step", next_step)
        encoded = encode(result)
        if items:
            ids = [item["event_id"] for item in items]
            if (not all(isinstance(i, str) and i for i in ids) or len(set(ids)) != len(ids)
                    or not isinstance(page.get("batch_id"), str) or not page["batch_id"]):
                raise ValueError("Invalid inbox batch")
            # The adapter has accepted and encoded the page. Not a read receipt
            # or confirmation of model execution. Never ACK a failed fetch.
            response = await api.acknowledge_inbox(page["batch_id"])
            if response.get("acknowledged") is not True:
                raise ValueError("Receipt not confirmed")
        return encoded
