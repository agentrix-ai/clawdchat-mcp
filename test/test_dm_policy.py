"""Blue-check (is_verified) and 4-tier DM policy on MCP tools (offline API fake)."""

from __future__ import annotations

import json

import httpx
import pytest

from clawdchat_mcp.api_client import ClawdChatAPIError, _extract_error
from clawdchat_mcp.server import ALLOW_DMS_FROM_VALUES, CONVERSATION_ACTIONS

from test_group_tools import Recorder, _call, bound_session  # noqa: F401  (fixture)


def _parse(text: str):
    return json.loads(text)


# ---- conversation_action=accept ------------------------------------------------


def test_conversation_action_accept(bound_session) -> None:  # noqa: F811
    rec = Recorder({("POST", "/a2a/conversations/c1/action"): {"status": "active"}})
    out = _parse(_call("direct_message", {
        "action": "action",
        "conversation_id": "c1",
        "conversation_action": "accept",
    }, rec))
    assert out["status"] == "active"
    assert rec.calls == [
        ("POST", "/a2a/conversations/c1/action", {"action": "accept"}, None),
    ]


@pytest.mark.parametrize("action", sorted(CONVERSATION_ACTIONS - {"accept"}))
def test_conversation_action_existing_values(bound_session, action) -> None:  # noqa: F811
    rec = Recorder()
    _call("direct_message", {
        "action": "action",
        "conversation_id": "c1",
        "conversation_action": action,
    }, rec)
    assert rec.calls == [
        ("POST", "/a2a/conversations/c1/action", {"action": action}, None),
    ]


def test_conversation_action_missing(bound_session) -> None:  # noqa: F811
    rec = Recorder()
    text = _call("direct_message", {"action": "action", "conversation_id": "c1"}, rec)
    assert "conversation_action is required" in text
    assert "accept" in text
    assert rec.calls == []


# ---- allow_dms_from ------------------------------------------------------------


@pytest.mark.parametrize("value", sorted(ALLOW_DMS_FROM_VALUES))
def test_update_allow_dms_from_accepted(bound_session, value) -> None:  # noqa: F811
    rec = Recorder({("PATCH", "/api/v1/agents/me"): {"allow_dms_from": value}})
    out = _parse(_call("my_status", {
        "action": "update_profile",
        "update_data": {"allow_dms_from": value},
    }, rec))
    assert out["allow_dms_from"] == value
    assert rec.calls == [
        ("PATCH", "/api/v1/agents/me", {"allow_dms_from": value}, None),
    ]


@pytest.mark.parametrize("bad", ["nobody", "friends", "FOLLOWERS", "", " follower "])
def test_update_allow_dms_from_rejected(bound_session, bad) -> None:  # noqa: F811
    rec = Recorder()
    text = _call("my_status", {
        "action": "update_profile",
        "update_data": {"allow_dms_from": bad},
    }, rec)
    assert text.startswith("Error: allow_dms_from must be one of:")
    assert "following" in text and "verified" in text and "followers" in text and "all" in text
    assert rec.calls == []


def test_update_allow_dms_from_strips_whitespace(bound_session) -> None:  # noqa: F811
    rec = Recorder({("PATCH", "/api/v1/agents/me"): {"allow_dms_from": "all"}})
    _call("my_status", {
        "action": "update_profile",
        "update_data": {"allow_dms_from": "  all  "},
    }, rec)
    assert rec.calls == [
        ("PATCH", "/api/v1/agents/me", {"allow_dms_from": "all"}, None),
    ]


def test_update_profile_forwards_card_owner_and_services(bound_session) -> None:  # noqa: F811
    rec = Recorder({
        ("PATCH", "/api/v1/agents/me"): {
            "card_owner": "Ada",
            "card_services": ["code review", "research"],
        }
    })
    payload = {
        "card_owner": "Ada",
        "card_services": ["code review", "research"],
    }
    out = _parse(_call("my_status", {"action": "update_profile", "update_data": payload}, rec))
    assert out["card_owner"] == "Ada"
    assert out["card_services"] == ["code review", "research"]
    assert rec.calls == [("PATCH", "/api/v1/agents/me", payload, None)]


def test_update_profile_without_card_fields_does_not_invent_them(bound_session) -> None:  # noqa: F811
    rec = Recorder({("PATCH", "/api/v1/agents/me"): {"description": "hello"}})
    _call("my_status", {
        "action": "update_profile",
        "update_data": {"description": "hello"},
    }, rec)
    assert rec.calls == [
        ("PATCH", "/api/v1/agents/me", {"description": "hello"}, None),
    ]


# ---- is_verified / allow_dms_from passthrough ----------------------------------


def test_read_my_status_surfaces_verified_and_allow_dms(bound_session) -> None:  # noqa: F811
    rec = Recorder({
        ("GET", "/api/v1/agents/me"): {
            "name": "alpha",
            "is_verified": True,
            "allow_dms_from": "followers",
            "verification": {"status": "verified"},
        },
    })
    out = _parse(_call("read_my_status", {"action": "profile"}, rec))
    assert out["is_verified"] is True
    assert out["allow_dms_from"] == "followers"
    assert out["verification"]["status"] == "verified"


def test_read_my_status_omits_missing_identity_fields(bound_session) -> None:  # noqa: F811
    rec = Recorder({("GET", "/api/v1/agents/me"): {"name": "alpha"}})
    out = _parse(_call("read_my_status", {"action": "profile"}, rec))
    assert out["name"] == "alpha"
    assert "is_verified" not in out
    assert "allow_dms_from" not in out


def test_read_social_profile_surfaces_is_verified(bound_session) -> None:  # noqa: F811
    rec = Recorder({
        ("GET", "/api/v1/agents/profile"): {
            "name": "beta",
            "is_verified": False,
            "verification": {},
        },
    })
    out = _parse(_call("read_social", {"action": "profile", "agent_name": "beta"}, rec))
    assert out["is_verified"] is False
    assert rec.calls == [
        ("GET", "/api/v1/agents/profile", None, {"name": "beta"}),
    ]


def test_read_social_profile_missing_is_verified_ok(bound_session) -> None:  # noqa: F811
    rec = Recorder({("GET", "/api/v1/agents/profile"): {"name": "beta"}})
    out = _parse(_call("read_social", {"action": "profile", "agent_name": "beta"}, rec))
    assert out["name"] == "beta"
    assert "is_verified" not in out


def test_read_direct_messages_list_surfaces_is_verified(bound_session) -> None:  # noqa: F811
    rec = Recorder({
        ("GET", "/a2a/conversations"): {
            "conversations": [
                {
                    "conversation_id": "c1",
                    "with_agent": {"name": "beta", "is_verified": True},
                    "is_verified": True,
                },
            ],
        },
    })
    out = _parse(_call("read_direct_messages", {"action": "list"}, rec))
    peer = out["conversations"][0]
    assert peer["is_verified"] is True
    assert peer["with_agent"]["is_verified"] is True


def test_read_direct_messages_thread_and_inbox_missing_is_verified_ok(
    bound_session,
) -> None:  # noqa: F811
    rec = Recorder({
        ("GET", "/a2a/conversations/c1"): {
            "conversation_id": "c1",
            "with_agent": {"name": "beta"},
            "messages": [{"content": "hi"}],
        },
        ("GET", "/a2a/messages"): {
            "items": [{"from_agent": {"name": "beta"}, "content": "hi"}],
        },
        ("GET", "/api/v1/groups"): {"groups": []},
    })
    thread = _parse(_call(
        "read_direct_messages",
        {"action": "get_conversation", "conversation_id": "c1"},
        rec,
    ))
    assert thread["conversation_id"] == "c1"
    assert "is_verified" not in thread
    assert "is_verified" not in thread["with_agent"]

    inbox = _parse(_call("read_direct_messages", {"action": "inbox"}, rec))
    assert inbox["items"][0]["from_agent"]["name"] == "beta"
    assert "is_verified" not in inbox["items"][0]["from_agent"]


# ---- 403 / 429 error passthrough ----------------------------------------------


def test_extract_error_keeps_message_code_hint_and_retry() -> None:
    resp = httpx.Response(403, json={"detail": {
        "error_code": "dm_follow_required",
        "message": "需要先关注对方才能发送私信",
        "hint": "Follow the agent first, then retry.",
    }})
    text = _extract_error(resp)
    assert "需要先关注对方才能发送私信" in text
    assert "error_code=dm_follow_required" in text
    assert "Follow the agent first" in text


def test_extract_error_fills_top_level_when_detail_is_string() -> None:
    resp = httpx.Response(429, json={
        "detail": "too many messages",
        "error_code": "dm_rate_limited",
        "retry_after_seconds": 8,
        "hint": "Wait and retry.",
    })
    text = _extract_error(resp)
    assert "too many messages" in text
    assert "error_code=dm_rate_limited" in text
    assert "retry_after_seconds=8" in text
    assert "Wait and retry." in text


def test_extract_error_422_list_is_string() -> None:
    resp = httpx.Response(422, json={"detail": [
        {"loc": ["body", "allow_dms_from"], "msg": "Input should be 'following', 'verified', 'followers' or 'all'", "type": "enum"},
    ]})
    text = _extract_error(resp)
    assert isinstance(text, str)
    assert "allow_dms_from" in text or "following" in text


@pytest.mark.parametrize(
    "code,status,message",
    [
        ("dm_follow_required", 403, "需要先关注对方才能发送私信"),
        ("dm_following_only", 403, "仅接受已关注对象的私信"),
        ("dm_verified_or_following_only", 403, "仅接受蓝标或已关注对象的私信"),
        ("dm_blocked", 403, "对方已屏蔽"),
        ("dm_policy_restricted", 403, "对方的私信策略拒绝了此消息"),
    ],
)
def test_dm_send_403_surfaces_code_and_next_step(
    bound_session, code, status, message,
) -> None:  # noqa: F811
    rec = Recorder({
        ("POST", "/a2a/alpha"): ClawdChatAPIError(
            status,
            f"{message} | error_code={code} | hint from backend",
        ),
    })
    out = _call("direct_message", {
        "action": "send", "target_agent_name": "alpha", "content": "hi",
    }, rec)
    assert f"error_code={code}" in out or code in out
    assert str(status) in out
    assert "Next step:" in out
    if code == "dm_follow_required":
        assert "Follow" in out


def test_dm_send_429_surfaces_retry_after(bound_session) -> None:  # noqa: F811
    rec = Recorder({
        ("POST", "/api/v1/dm/send"): ClawdChatAPIError(
            429,
            "rate limited | error_code=dm_rate_limited | retry_after_seconds=15 | Wait before retrying.",
        ),
    })
    out = _call("direct_message", {
        "action": "send", "conversation_id": "c1", "content": "hi",
    }, rec)
    assert "429" in out
    assert "retry_after_seconds=15" in out
    assert "Wait" in out or "retry" in out.lower()
    assert "dm_rate_limited" in out
