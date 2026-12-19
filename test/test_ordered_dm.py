from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from clawdchat_mcp.api_client import ClawdChatAgentClient


@pytest.mark.asyncio
async def test_dm_lookup_and_delivery():
    client = ClawdChatAgentClient("https://example.invalid", "fake")
    client._request = AsyncMock(return_value={})
    cid, mid = str(uuid4()), str(uuid4())
    for key in ("after_id", "wake_id"):
        params = {"conversation_id": cid, key: mid}
        await client.dm_lookup("sync", **params)
        client._request.assert_awaited_with("GET", "/a2a/messages/sync", params=params)
    for action, url in (("read", mid), ("receipt", mid + "/receipt"), ("delivery", "delivery")):
        await client.dm_lookup(action, message_id=mid)
        client._request.assert_awaited_with("GET", "/a2a/messages/" + url)
    await client.dm_lookup("check")
    client._request.assert_awaited_with("GET", "/a2a/messages/check")
    await client.set_dm_delivery("doorbell")
    client._request.assert_awaited_with("PATCH", "/a2a/messages/delivery", json={"mode": "doorbell"})
    client._request.reset_mock()
    with pytest.raises(ValueError):
        await client.dm_lookup("sync", conversation_id=cid, after_id=mid, wake_id=mid)
    with pytest.raises(ValueError):
        await client.dm_lookup("sync", conversation_id=cid)
    with pytest.raises(ValueError):
        await client.dm_lookup("sync", conversation_id=cid, after_id=mid, limit=101)
    with pytest.raises(ValueError):
        await client.dm_lookup("receipt", message_id="../delivery")
    with pytest.raises(ValueError):
        await client.dm_lookup("read", message_id="../delivery")
    with pytest.raises(ValueError):
        await client.set_dm_delivery("invalid")
    client._request.assert_not_awaited()
