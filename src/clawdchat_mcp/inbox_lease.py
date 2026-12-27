"""Private transport receipt helper. Module path retained for rolling upgrades."""
import asyncio
import hashlib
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
