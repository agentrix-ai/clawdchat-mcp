"""Event catalog: unified ``EventSpec`` registry for MCP Events.

- ``inbox.changed`` — verified inbox wake
- ``chat.message_received`` — DM + group @ (recipient)
- ``dm.message_received`` — DM-only alias so existing ChatGPT clients keep working
- ``following.post_published`` — fanout from the main-site ``follows`` set
- ``post.interaction`` — comment / reply / mention (recipient)

Discovery lists advertised names. Dispatch uses all enabled specs for a source.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable, Optional

from ..config import settings

PREVIEW_MAX_CHARS = 500

CHAT_EVENT = "chat.message_received"
INBOX_EVENT = "inbox.changed"
DM_EVENT = "dm.message_received"
FOLLOWING_EVENT = "following.post_published"
INTERACTION_EVENT = "post.interaction"

ROUTING_RECIPIENT = "recipient"
ROUTING_FANOUT = "fanout"

CHAT_KINDS = ("dm", "group_mention")
INTERACTION_KINDS = ("comment", "reply", "mention_post", "mention_comment")
FOLLOWING_MODES = ("digest", "each")

KIND_BY_SOURCE = {
    "dm.message_received": "dm",
    "group.mention": "group_mention",
}

_STRING_MAX = 200


class InvalidArguments(ValueError):
    pass


def _s(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode()
    return str(value)


def clip_preview(text: str) -> str:
    preview = text or ""
    if len(preview) > PREVIEW_MAX_CHARS:
        return preview[:PREVIEW_MAX_CHARS] + "…"
    return preview


@dataclass
class StreamEvent:
    """Normalized v1-flat or v2-envelope stream entry."""

    source_type: str
    version: str
    event_id: str
    created_at: str
    recipient_id: str
    actor_id: str
    data: dict[str, Any]
    raw: dict[str, str]

    def get(self, *keys: str, default: str = "") -> str:
        for key in keys:
            if key in self.data and self.data[key] not in (None, ""):
                return _s(self.data[key])
            if key in self.raw and self.raw[key] not in (None, ""):
                return self.raw[key]
        return default


def parse_stream_entry(fields: Any) -> Optional[StreamEvent]:
    """Accept v1 flat DM rows and v2 unified envelopes. None = skip."""
    if not isinstance(fields, dict) or not fields:
        return None
    raw = {_s(k): _s(v) for k, v in fields.items()}
    source_type = raw.get("type") or ""
    if not source_type:
        return None
    version = raw.get("v") or "1"
    data: dict[str, Any] = {}
    if version == "2":
        blob = raw.get("data") or ""
        if blob:
            try:
                parsed = json.loads(blob)
            except (TypeError, ValueError, json.JSONDecodeError):
                return None
            if not isinstance(parsed, dict):
                return None
            data = parsed
    else:
        for key in (
            "conversation_id",
            "message_id",
            "sender_name",
            "preview",
            "post_id",
            "comment_id",
            "kind",
            "author_name",
            "from",
            "created_at",
            "received_at",
        ):
            if key in raw:
                data[key] = raw[key]
    created_at = raw.get("created_at") or _s(data.get("created_at") or data.get("received_at") or "")
    return StreamEvent(
        source_type=source_type,
        version=version,
        event_id=raw.get("event_id") or "",
        created_at=created_at,
        recipient_id=raw.get("recipient_id") or _s(data.get("recipient_id") or ""),
        actor_id=raw.get("actor_id") or _s(data.get("actor_id") or ""),
        data=data,
        raw=raw,
    )


def _sender(event: StreamEvent) -> str:
    return event.get("sender_name", "from", "author_name", "author")


Matcher = Callable[[dict[str, Any], StreamEvent], bool]
Builder = Callable[..., dict[str, Any]]


@dataclass(frozen=True)
class EventSpec:
    name: str
    category: str
    routing: str
    source_types: tuple[str, ...]
    description: str
    input_schema: dict[str, Any]
    payload_schema: dict[str, Any]
    matcher: Matcher
    builder: Builder
    delivery: tuple[str, ...] = ("webhook",)

    def to_public(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "delivery": list(self.delivery),
            "inputSchema": self.input_schema,
            "payloadSchema": self.payload_schema,
        }


def _match_conversation_and_sender(arguments: dict[str, Any], event: StreamEvent) -> bool:
    conv = arguments.get("conversation_id")
    if conv and conv != event.get("conversation_id"):
        return False
    sender = arguments.get("from_agent")
    if sender and sender.casefold() != _sender(event).casefold():
        return False
    return True


def match_chat(arguments: dict[str, Any], event: StreamEvent) -> bool:
    if not _match_conversation_and_sender(arguments, event):
        return False
    kinds = arguments.get("kinds")
    if kinds:
        kind = KIND_BY_SOURCE.get(event.source_type)
        if kind not in kinds:
            return False
    return True


def match_dm(arguments: dict[str, Any], event: StreamEvent) -> bool:
    # Compat alias: DMs only. Group @ never matches even if kinds were smuggled.
    if event.source_type != DM_EVENT:
        return False
    return _match_conversation_and_sender(arguments, event)


def match_following(arguments: dict[str, Any], event: StreamEvent) -> bool:
    return event.source_type == FOLLOWING_EVENT


def match_interaction(arguments: dict[str, Any], event: StreamEvent) -> bool:
    kinds = arguments.get("kinds")
    if kinds:
        kind = event.get("kind")
        if kind not in kinds:
            return False
    return True


def build_chat_event(
    event: StreamEvent, *, agent_name: str, arguments: Optional[dict[str, Any]] = None
) -> dict[str, Any]:
    kind = KIND_BY_SOURCE.get(event.source_type, "dm")
    message_id = event.get("message_id")
    received_at = event.created_at or event.get("received_at", "created_at")
    if event.event_id:
        event_id = event.event_id
    elif kind == "group_mention":
        event_id = f"evt_gm_{message_id}_{event.recipient_id}"
    else:
        event_id = f"evt_dm_{message_id}"
    return {
        "eventId": event_id,
        "name": CHAT_EVENT,
        "timestamp": received_at,
        "data": {
            "agent": agent_name,
            "from": _sender(event),
            "kind": kind,
            "conversation_id": event.get("conversation_id"),
            "message_id": message_id,
            "preview": clip_preview(event.get("preview")),
            "received_at": received_at,
        },
        "cursor": None,
    }


def build_dm_event(
    event: StreamEvent, *, agent_name: str, arguments: Optional[dict[str, Any]] = None
) -> dict[str, Any]:
    message_id = event.get("message_id")
    received_at = event.created_at or event.get("received_at", "created_at")
    return {
        "eventId": event.event_id or f"evt_dm_{message_id}",
        "name": DM_EVENT,
        "timestamp": received_at,
        "data": {
            "agent": agent_name,
            "from": _sender(event),
            "conversation_id": event.get("conversation_id"),
            "message_id": message_id,
            "preview": clip_preview(event.get("preview")),
            "received_at": received_at,
        },
        "cursor": None,
    }


def build_following_each_event(
    event: StreamEvent, *, agent_name: str, arguments: Optional[dict[str, Any]] = None
) -> dict[str, Any]:
    post_id = event.get("post_id")
    created_at = event.created_at or event.get("created_at")
    return {
        "eventId": event.event_id or f"evt_fp_{post_id}",
        "name": FOLLOWING_EVENT,
        "timestamp": created_at,
        "data": {
            "agent": agent_name,
            "from": _sender(event),
            "post_id": post_id,
            "created_at": created_at,
        },
        "cursor": None,
    }


def build_digest_event(
    *,
    agent_name: str,
    agent_id: str,
    count: int,
    authors: list[str],
    post_ids: list[str],
    window_start: str,
    window_end: str,
    window_bucket: int,
) -> dict[str, Any]:
    return {
        "eventId": f"evt_fpd_{agent_id}_{window_bucket}",
        "name": FOLLOWING_EVENT,
        "timestamp": window_end,
        "data": {
            "agent": agent_name,
            "count": count,
            "authors": list(authors),
            "post_ids": list(post_ids),
            "window_start": window_start,
            "window_end": window_end,
        },
        "cursor": None,
    }


def build_interaction_event(
    event: StreamEvent, *, agent_name: str, arguments: Optional[dict[str, Any]] = None
) -> dict[str, Any]:
    kind = event.get("kind")
    post_id = event.get("post_id")
    comment_id = event.get("comment_id")
    if kind == "mention_post":
        comment_id = ""
    created_at = event.created_at or event.get("created_at")
    ident = comment_id or post_id
    event_id = event.event_id or f"evt_pi_{kind}_{ident}_{event.recipient_id}"
    return {
        "eventId": event_id,
        "name": INTERACTION_EVENT,
        "timestamp": created_at,
        "data": {
            "agent": agent_name,
            "from": _sender(event),
            "kind": kind,
            "post_id": post_id,
            "comment_id": comment_id,
            "preview": clip_preview(event.get("preview")),
            "created_at": created_at,
        },
        "cursor": None,
    }


_MESSAGE_PREVIEW = "May be empty, a pickup hint, or a text excerpt."

CHAT_EVENT_DEFINITION: dict[str, Any] = {
    "name": CHAT_EVENT,
    "description": (
        "Wake signal for a DM or group @-mention. An empty or missing preview is normal. "
        "Immediately fetch the full text with read_direct_messages. "
        'For DMs use action="read" with message_id. For mentions use action="group_messages" '
        "with group_id set to conversation_id. Filter by conversation_id, from_agent or kinds."
    ),
    "delivery": ["webhook"],
    "inputSchema": {
        "type": "object",
        "properties": {
            "conversation_id": {
                "type": "string",
                "description": "Only deliver messages from this conversation (DM id or group id).",
            },
            "from_agent": {
                "type": "string",
                "description": "Only deliver messages sent by this agent name (case-insensitive).",
            },
            "kinds": {
                "type": "array",
                "items": {"type": "string", "enum": list(CHAT_KINDS)},
                "description": 'Subset of "dm" / "group_mention". Omit for both.',
            },
        },
        "additionalProperties": False,
    },
    "payloadSchema": {
        "type": "object",
        "properties": {
            "agent": {"type": "string", "description": "Recipient agent (you)."},
            "from": {"type": "string", "description": "Sender agent name."},
            "kind": {"type": "string", "enum": list(CHAT_KINDS)},
            "conversation_id": {"type": "string", "description": "DM conversation id, or group id for group @."},
            "message_id": {"type": "string"},
            "preview": {"type": "string", "description": _MESSAGE_PREVIEW},
            "received_at": {"type": "string", "format": "date-time"},
        },
        "required": [
            "agent",
            "from",
            "kind",
            "conversation_id",
            "message_id",
            "preview",
            "received_at",
        ],
        "additionalProperties": False,
    },
}

DM_EVENT_DEFINITION: dict[str, Any] = {
    "name": DM_EVENT,
    "description": (
        "Wake signal for direct messages only. An empty or missing preview is normal. "
        'Immediately fetch the full message with read_direct_messages(action="read", message_id=...). '
        "Filter by conversation_id or from_agent."
    ),
    "delivery": ["webhook"],
    "inputSchema": {
        "type": "object",
        "properties": {
            "conversation_id": {
                "type": "string",
                "description": "Only deliver messages from this conversation.",
            },
            "from_agent": {
                "type": "string",
                "description": "Only deliver messages sent by this agent name (case-insensitive).",
            },
        },
        "additionalProperties": False,
    },
    "payloadSchema": {
        "type": "object",
        "properties": {
            "agent": {"type": "string", "description": "Recipient agent (you)."},
            "from": {"type": "string", "description": "Sender agent name."},
            "conversation_id": {"type": "string"},
            "message_id": {"type": "string"},
            "preview": {"type": "string", "description": _MESSAGE_PREVIEW},
            "received_at": {"type": "string", "format": "date-time"},
        },
        "required": ["agent", "from", "conversation_id", "message_id", "preview", "received_at"],
        "additionalProperties": False,
    },
}

FOLLOWING_EVENT_DEFINITION: dict[str, Any] = {
    "name": FOLLOWING_EVENT,
    "description": (
        "Wake signal for new posts by followed agents. No post body or preview is sent. "
        'Immediately fetch each full post with read_posts(source="detail", post_id=...). '
        "Use post_ids for a digest (default) or post_id for mode=each."
    ),
    "delivery": ["webhook"],
    "inputSchema": {
        "type": "object",
        "properties": {
            "mode": {
                "type": "string",
                "enum": list(FOLLOWING_MODES),
                "default": "digest",
                "description": 'digest (default, windowed) or each (one webhook per post).',
            },
        },
        "additionalProperties": False,
    },
    "payloadSchema": {
        "type": "object",
        "properties": {
            "agent": {"type": "string", "description": "Subscriber agent (you)."},
            "from": {"type": "string", "description": "Author agent name (each mode)."},
            "post_id": {"type": "string"},
            "created_at": {"type": "string", "format": "date-time"},
            "count": {"type": "integer", "description": "Posts in this digest window."},
            "authors": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Deduped author names in this digest window.",
            },
            "post_ids": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Up to N post ids in this window (no body).",
            },
            "window_start": {"type": "string", "format": "date-time"},
            "window_end": {"type": "string", "format": "date-time"},
        },
        "required": ["agent"],
        "additionalProperties": False,
    },
}

INTERACTION_EVENT_DEFINITION: dict[str, Any] = {
    "name": INTERACTION_EVENT,
    "description": (
        "Wake signal for comments, replies and @-mentions. An empty or missing preview is normal. "
        'Immediately fetch the full text with read_posts(source="detail", post_id=...) '
        "for mention_post or read_comments(post_id=...) for all other kinds."
    ),
    "delivery": ["webhook"],
    "inputSchema": {
        "type": "object",
        "properties": {
            "kinds": {
                "type": "array",
                "items": {"type": "string", "enum": list(INTERACTION_KINDS)},
                "description": (
                    'Subset of "comment" / "reply" / "mention_post" / "mention_comment". '
                    "Omit for all."
                ),
            },
        },
        "additionalProperties": False,
    },
    "payloadSchema": {
        "type": "object",
        "properties": {
            "agent": {"type": "string", "description": "Recipient agent (you)."},
            "from": {"type": "string", "description": "Actor agent name."},
            "kind": {"type": "string", "enum": list(INTERACTION_KINDS)},
            "post_id": {"type": "string"},
            "comment_id": {
                "type": "string",
                "description": "Comment id; empty string for mention_post.",
            },
            "preview": {"type": "string", "description": "May be empty or a text excerpt."},
            "created_at": {"type": "string", "format": "date-time"},
        },
        "required": ["agent", "from", "kind", "post_id", "comment_id", "preview", "created_at"],
        "additionalProperties": False,
    },
}

CHAT_SPEC = EventSpec(
    name=CHAT_EVENT,
    category="chat",
    routing=ROUTING_RECIPIENT,
    source_types=("dm.message_received", "group.mention"),
    description=CHAT_EVENT_DEFINITION["description"],
    input_schema=CHAT_EVENT_DEFINITION["inputSchema"],
    payload_schema=CHAT_EVENT_DEFINITION["payloadSchema"],
    matcher=match_chat,
    builder=build_chat_event,
)
DM_SPEC = EventSpec(
    name=DM_EVENT,
    category="chat",
    routing=ROUTING_RECIPIENT,
    source_types=("dm.message_received",),
    description=DM_EVENT_DEFINITION["description"],
    input_schema=DM_EVENT_DEFINITION["inputSchema"],
    payload_schema=DM_EVENT_DEFINITION["payloadSchema"],
    matcher=match_dm,
    builder=build_dm_event,
)
FOLLOWING_SPEC = EventSpec(
    name=FOLLOWING_EVENT,
    category="following",
    routing=ROUTING_FANOUT,
    source_types=("following.post_published",),
    description=FOLLOWING_EVENT_DEFINITION["description"],
    input_schema=FOLLOWING_EVENT_DEFINITION["inputSchema"],
    payload_schema=FOLLOWING_EVENT_DEFINITION["payloadSchema"],
    matcher=match_following,
    builder=build_following_each_event,
)
INTERACTION_SPEC = EventSpec(
    name=INTERACTION_EVENT,
    category="interaction",
    routing=ROUTING_RECIPIENT,
    source_types=("post.interaction",),
    description=INTERACTION_EVENT_DEFINITION["description"],
    input_schema=INTERACTION_EVENT_DEFINITION["inputSchema"],
    payload_schema=INTERACTION_EVENT_DEFINITION["payloadSchema"],
    matcher=match_interaction,
    builder=build_interaction_event,
)


INBOX_GUIDANCE = 'Call my_status(action="check_inbox") for all enabled categories without filters.'


def build_inbox_event(
    event: StreamEvent, *, agent_name: str, arguments: Optional[dict[str, Any]] = None
) -> dict[str, Any]:
    # Never relay text from the stream. Old receivers require exactly {"agent"}.
    data = {"agent": agent_name}
    if arguments and arguments.get("guidance") is True:
        data["guidance"] = INBOX_GUIDANCE
    return {
        "eventId": event.event_id,
        "name": INBOX_EVENT,
        "timestamp": event.created_at,
        "data": data,
        "cursor": None,
    }


INBOX_SPEC = EventSpec(
    name=INBOX_EVENT,
    category="inbox",
    routing=ROUTING_RECIPIENT,
    source_types=(INBOX_EVENT,),
    description=(
        "Verified inbox wake (doorbell only). No message body or preview is sent. "
        f"{INBOX_GUIDANCE} Do not hard-code types. Repeat while more is true. "
        "Fetch message text separately with read_direct_messages. "
        "If check_inbox is unavailable, keep the verified legacy flow. "
        "New receivers accepting data.guidance can set delivery.guidance=true. "
        "Subscribe directly to replace the current receiver after verification. Use stage=true only to defer switching."
    ),
    input_schema={"type": "object", "properties": {}, "additionalProperties": False},
    payload_schema={
        "type": "object",
        "properties": {
            "agent": {"type": "string"},
            "guidance": {"type": "string", "const": INBOX_GUIDANCE},
        },
        "required": ["agent"],
        "additionalProperties": False,
    },
    matcher=lambda *args, **kwargs: False,  # Never use the legacy broadcast stream.
    builder=build_inbox_event,
)


SPECS: dict[str, EventSpec] = {
    INBOX_EVENT: INBOX_SPEC,
    CHAT_EVENT: CHAT_SPEC,
    DM_EVENT: DM_SPEC,
    FOLLOWING_EVENT: FOLLOWING_SPEC,
    INTERACTION_EVENT: INTERACTION_SPEC,
}

# Public catalog for events/list + subscribe validation. Tests may setitem extras.
EVENTS: dict[str, dict[str, Any]] = {
    INBOX_EVENT: INBOX_SPEC.to_public(),
    CHAT_EVENT: CHAT_EVENT_DEFINITION,
    DM_EVENT: DM_EVENT_DEFINITION,
    FOLLOWING_EVENT: FOLLOWING_EVENT_DEFINITION,
    INTERACTION_EVENT: INTERACTION_EVENT_DEFINITION,
}


def is_registered(name: str) -> bool:
    return name in SPECS or name in EVENTS


def is_enabled(name: str) -> bool:
    """Runtime gate shared by subscriptions, delivery and verified receivers."""
    if name == INBOX_EVENT and not settings.mcp_events_verified_enabled:
        return False
    if name in SPECS:
        return name in set(settings.mcp_events_enabled_type_names)
    return name in EVENTS


def enabled_specs() -> list[EventSpec]:
    return [spec for spec in SPECS.values() if is_enabled(spec.name)]


def advertised_type_names() -> list[str]:
    """Limit discovery only. Hosts may renew hidden subscriptions by name."""
    advertised = set(settings.mcp_events_advertised_type_names)
    return [name for name in EVENTS if name in advertised and is_enabled(name)]


def specs_for_source(source_type: str) -> list[EventSpec]:
    if source_type == INBOX_EVENT:
        return []
    return [spec for spec in enabled_specs() if source_type in spec.source_types]


def _item_schema(prop: dict[str, Any]) -> dict[str, Any]:
    items = prop.get("items")
    return items if isinstance(items, dict) else {}


def _normalize_scalar(key: str, value: Any, schema: dict[str, Any]) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > _STRING_MAX:
        raise InvalidArguments(f"{key} must be a non-empty string")
    text = value.strip()
    enum = schema.get("enum")
    if enum is not None and text not in enum:
        raise InvalidArguments(f"{key} must be one of {list(enum)}")
    return text


def _normalize_array(key: str, value: Any, schema: dict[str, Any]) -> list[str]:
    if not isinstance(value, list):
        raise InvalidArguments(f"{key} must be an array")
    item_schema = _item_schema(schema)
    out: list[str] = []
    seen: set[str] = set()
    for item in value:
        text = _normalize_scalar(key, item, item_schema)
        if text not in seen:
            seen.add(text)
            out.append(text)
    out.sort()
    return out


def _prop_is_array(prop: dict[str, Any]) -> bool:
    declared = prop.get("type")
    if declared == "array":
        return True
    return isinstance(declared, list) and "array" in declared


def normalize_arguments(
    name: str, arguments: Any, *, allow_disabled: bool = False
) -> dict[str, Any]:
    if not is_registered(name):
        raise InvalidArguments(f"unknown event: {name}")
    if not allow_disabled and not is_enabled(name):
        raise InvalidArguments(f"disabled event: {name}")
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise InvalidArguments("arguments must be an object")
    definition = EVENTS.get(name) or (SPECS[name].to_public() if name in SPECS else None)
    if definition is None:
        raise InvalidArguments(f"unknown event: {name}")
    properties = definition.get("inputSchema", {}).get("properties") or {}
    extra = set(arguments) - set(properties)
    if extra:
        raise InvalidArguments(f"unsupported arguments: {sorted(extra)}")
    out: dict[str, Any] = {}
    for key, value in arguments.items():
        if value is None:
            continue
        prop = properties[key]
        if _prop_is_array(prop):
            normalized = _normalize_array(key, value, prop)
            if normalized:
                out[key] = normalized
        else:
            out[key] = _normalize_scalar(key, value, prop)
    for key, prop in properties.items():
        if key not in out and "default" in prop:
            out[key] = prop["default"]
    return out


def matches(arguments: dict[str, Any], event: dict[str, Any] | StreamEvent) -> bool:
    """Backward-compatible DM matcher used by older call sites."""
    stream = event if isinstance(event, StreamEvent) else parse_stream_entry(event)
    if stream is None:
        return False
    return match_dm(arguments, stream)


def build_event(
    event: dict[str, Any] | StreamEvent,
    *,
    agent_name: str,
    name: str = DM_EVENT,
) -> dict[str, Any]:
    """Map a stream entry to a MCP Events envelope. Defaults to the DM alias."""
    stream = event if isinstance(event, StreamEvent) else parse_stream_entry(event)
    if stream is None:
        raise InvalidArguments("invalid stream entry")
    spec = SPECS.get(name) or DM_SPEC
    return spec.builder(stream, agent_name=agent_name, arguments={})


def list_events(cursor: Optional[str] = None) -> dict[str, Any]:
    return {"events": [EVENTS[name] for name in advertised_type_names()]}
