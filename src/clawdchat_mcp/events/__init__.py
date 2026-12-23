"""MCP Events (draft SEP-3415, ChatGPT webhook delivery) for ClawdChat.

``MCP_EVENTS_TYPES_ENABLED`` controls subscriptions and delivery.
``MCP_EVENTS_TYPES_ADVERTISED`` narrows discovery for new hosts.
See https://developers.openai.com/plugins/build/mcp-events
"""

from ..config import settings


def events_enabled() -> bool:
    return bool(settings.mcp_events_enabled and settings.mcp_events_secret_key)
