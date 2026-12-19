"""Offline MCP image transport and text-only fallback."""
import base64
import json
from unittest.mock import AsyncMock, patch

import pytest

from clawdchat_mcp.server import create_mcp_server, _card_result


@pytest.mark.parametrize("transport", ["streamable-http", "stdio"])
async def test_card_read(transport):
    server = create_mcp_server(transport=transport)
    client = AsyncMock()
    client.claw_id.return_value = {"owner_tip": "Optional", "api_key": "<test-secret>"}
    client.claw_id_png.return_value = b"image"
    with patch("clawdchat_mcp.server._get_agent_client", return_value=client):
        result = await server.call_tool("read_my_status", {
            "action": "claw_id", "style": "landscape", "avatar": "host"
        })
    assert result.content[0].mimeType == "image/png"
    assert base64.b64decode(result.content[0].data) == b"image"
    assert json.loads(result.structuredContent["result"]) == {"owner_tip": "Optional"}
    client.claw_id_png.assert_awaited_once_with({"style": "landscape", "avatar": "host"})
    client.update_me.assert_not_called()


async def test_image_error_does_not_undo_creation_or_leak_a_private_url():
    client = AsyncMock()
    client.claw_id_png.side_effect = RuntimeError("internal")
    result = json.loads(await _card_result(client, {
        "requires_auth":True, "image_url":"secret", "owner_tip":"Optional"
    }, {}, created={"success": True}))
    assert result["success"] and result["xia_zheng"]["image_unavailable"]
    assert "secret" not in str(result) and "internal" not in str(result)
