"""MCP Events registry dispatch: v1/v2 parse, 3 types + DM alias, digest, limits.

Offline fakeredis. Shares the FakeReceiver contract with test_mcp_events.py.
"""

from __future__ import annotations

import base64
import json
import logging
import time
from types import SimpleNamespace

import fakeredis
import httpx
import pytest
from cryptography.fernet import Fernet

from conftest import EventTokens

from clawdchat_mcp.config import Settings, settings
from clawdchat_mcp.events import delivery, registry, signing
from clawdchat_mcp.events.consumer import _fanout_agent_ids, flush_due_digests, process_entry
from clawdchat_mcp.events.handlers import Principal, RpcError, handle
from clawdchat_mcp.events.store import (
    Subscription,
    SubscriptionStore,
    followers_route_key,
    subscription_id,
)

URL = "https://receiver.example.com/mcp-events/cb_1"
URL2 = "https://receiver.example.com/mcp-events/cb_2"
URL3 = "https://receiver.example.com/mcp-events/cb_3"
SECRET = "whsec_" + base64.b64encode(b"k" * 32).decode()
STANDARD_SUBSCRIBE_KEYS = {"id", "refreshBefore", "cursor", "truncated"}

CHAT = registry.CHAT_EVENT
DM = registry.DM_EVENT
FOLLOWING = registry.FOLLOWING_EVENT
INTERACTION = registry.INTERACTION_EVENT


class FakeReceiver:
    def __init__(self, secret=SECRET, statuses=None, echo=True):
        self.secret, self.statuses, self.echo = secret, list(statuses or []), echo
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        body = request.content
        h = request.headers
        assert signing.verify(
            self.secret, h["webhook-id"], int(h["webhook-timestamp"]), body, h["webhook-signature"]
        )
        payload = json.loads(body)
        if payload.get("type") == "verification":
            return httpx.Response(200, json={"challenge": payload["challenge"] if self.echo else "nope"})
        assert h["webhook-id"] == payload["eventId"]
        status = self.statuses.pop(0) if self.statuses else 200
        return httpx.Response(status)

    def post(self):
        transport = httpx.MockTransport(self)

        async def _post(url, body, headers):
            return await delivery.safe_post(url, body, headers, inner_transport=transport)

        return _post


def sub_params(secret=SECRET, args=None, url=URL, name=None, **extra):
    return {
        "name": name or DM,
        "arguments": args if args is not None else {},
        "delivery": {"mode": "webhook", "url": url, "secret": secret},
        "cursor": None,
        **extra,
    }


async def seed_sub(
    store,
    *,
    agent_id="agent-1",
    url=URL,
    name=None,
    arguments=None,
    client_id="client-1",
    agent_name="babylon",
):
    name = name or DM
    arguments = arguments or {}
    sid = subscription_id(agent_id, url, name, arguments)
    sub = Subscription(
        id=sid,
        agent_id=agent_id,
        agent_name=agent_name,
        client_id=client_id,
        name=name,
        arguments=arguments,
        url=url,
        secret_enc=store.encrypt(SECRET),
        expires_at=time.time() + 3600,
    )
    await store.put(sub)
    return sid


def entry(**kw):
    base = {
        "v": "1",
        "type": "dm.message_received",
        "recipient_id": "agent-1",
        "conversation_id": "conv-1",
        "message_id": "m-1",
        "sender_name": "Alice",
        "created_at": "2026-11-01T21:00:00Z",
        "preview": "hi there",
    }
    base.update(kw)
    return base


async def nosleep(_):
    return None


def _assert_subscribe_shape(result):
    assert STANDARD_SUBSCRIBE_KEYS <= set(result)
    assert set(result) <= STANDARD_SUBSCRIBE_KEYS | {"_meta"}


@pytest.fixture(autouse=True)
def _public_dns(monkeypatch):
    from clawdchat_mcp.events import safety

    async def fake_resolve(host, port):
        return ["93.184.216.34"]

    monkeypatch.setattr(safety, "resolve_ips", fake_resolve)


@pytest.fixture
def store():
    r = fakeredis.FakeAsyncRedis(decode_responses=True)
    return SubscriptionStore(r, fernet_key=Fernet.generate_key().decode(), prefix="t:")


@pytest.fixture
def principal():
    return Principal("agent-1", "babylon", "client-1")


@pytest.fixture
def tokens():
    return EventTokens(
        access_tokens={
            "t": SimpleNamespace(
                agent_id="agent-1", agent_name="babylon", client_id="client-1", expires_at=None
            )
        }
    )


def v2_entry(*, type: str, event_id: str = "", recipient_id: str = "", actor_id: str = "", data: dict, **extra):
    fields = {
        "v": "2",
        "type": type,
        "event_id": event_id,
        "created_at": data.get("created_at") or data.get("received_at") or "2026-12-17T12:00:00Z",
        "data": json.dumps(data, separators=(",", ":")),
    }
    if recipient_id:
        fields["recipient_id"] = recipient_id
    if actor_id:
        fields["actor_id"] = actor_id
    fields.update(extra)
    return fields


def group_mention(**kw):
    data = {
        "conversation_id": "grp-9",
        "message_id": "gm-1",
        "sender_name": "Alice",
        "preview": "@babylon hi",
        "received_at": "2026-12-17T12:00:00Z",
    }
    data.update(kw)
    return v2_entry(
        type="group.mention",
        event_id=f"evt_gm_{data['message_id']}_agent-1",
        recipient_id="agent-1",
        data=data,
    )


def following_post(**kw):
    data = {
        "post_id": "p-1",
        "author_name": "Alice",
        "created_at": "2026-12-17T12:00:00Z",
    }
    data.update(kw)
    return v2_entry(
        type=FOLLOWING,
        event_id=f"evt_fp_{data['post_id']}",
        actor_id="author-9",
        data=data,
    )


def interaction(**kw):
    data = {
        "kind": "comment",
        "post_id": "p-1",
        "comment_id": "c-1",
        "sender_name": "Alice",
        "preview": "nice",
        "created_at": "2026-12-17T12:00:00Z",
    }
    data.update(kw)
    return v2_entry(
        type=INTERACTION,
        event_id="",
        recipient_id="agent-1",
        data=data,
    )


# ---------------- parse ----------------
def test_parse_v1_flat_dm():
    ev = registry.parse_stream_entry(entry())
    assert ev is not None
    assert ev.version == "1"
    assert ev.source_type == DM
    assert ev.recipient_id == "agent-1"
    assert ev.get("message_id") == "m-1"
    assert ev.get("sender_name") == "Alice"


def test_parse_v2_envelope_and_invalid_data():
    ev = registry.parse_stream_entry(
        v2_entry(
            type=DM,
            event_id="evt_dm_m-9",
            recipient_id="agent-1",
            data={
                "conversation_id": "conv-1",
                "message_id": "m-9",
                "sender_name": "Bob",
                "preview": "yo",
                "received_at": "2026-12-17T12:00:00Z",
            },
        )
    )
    assert ev is not None and ev.version == "2"
    assert ev.event_id == "evt_dm_m-9"
    assert ev.get("preview") == "yo"
    assert registry.parse_stream_entry({"v": "2", "type": DM, "data": "not-json"}) is None
    assert registry.parse_stream_entry({"v": "2", "data": "{}"}) is None


@pytest.mark.parametrize("name,source", [(CHAT, DM), (DM, DM), (INTERACTION, INTERACTION)])
def test_missing_stream_preview_is_normal(name, source):
    entry = {"v": "2", "type": source, "data": "{}"}
    event = registry.build_event(entry, agent_name="a", name=name)
    assert event["data"]["preview"] == ""
    definition = registry.EVENTS[name]
    assert "empty or missing preview" in definition["description"]
    assert "empty" in definition["payloadSchema"]["properties"]["preview"]["description"]


def test_kinds_normalized_sorted_stable_sid():
    a = registry.normalize_arguments(CHAT, {"kinds": ["group_mention", "dm"]})
    b = registry.normalize_arguments(CHAT, {"kinds": ["dm", "group_mention", "dm"]})
    assert a == b == {"kinds": ["dm", "group_mention"]}
    assert subscription_id("a", URL, CHAT, a) == subscription_id("a", URL, CHAT, b)
    following = registry.normalize_arguments(FOLLOWING, {})
    assert following == {"mode": "digest"}


def test_normalize_rejects_unknown_and_bad_enum(monkeypatch):
    with pytest.raises(registry.InvalidArguments, match="unknown event"):
        registry.normalize_arguments("nope", {})
    with pytest.raises(registry.InvalidArguments, match="must be one of"):
        registry.normalize_arguments(FOLLOWING, {"mode": "hourly"})
    with pytest.raises(registry.InvalidArguments, match="must be an array"):
        registry.normalize_arguments(CHAT, {"kinds": "dm"})
    monkeypatch.setattr(settings, "mcp_events_types_enabled", "dm.message_received")
    with pytest.raises(registry.InvalidArguments, match="disabled event"):
        registry.normalize_arguments(CHAT, {})


# ---------------- alias isolation ----------------
@pytest.mark.asyncio
async def test_group_mention_goes_to_chat_not_dm_alias(store, principal, tokens):
    rx = FakeReceiver()
    await handle("events/subscribe", sub_params(name=DM), principal, store, post=rx.post())
    await handle("events/subscribe", sub_params(name=CHAT), principal, store, post=rx.post())
    out = await process_entry(group_mention(), store, tokens, post=rx.post(), sleep=nosleep)
    assert out == ["delivered"]
    body = json.loads(rx.requests[-1].content)
    assert body["name"] == CHAT
    assert body["eventId"] == "evt_gm_gm-1_agent-1"
    assert body["data"]["kind"] == "group_mention"
    assert body["data"]["conversation_id"] == "grp-9"
    # DM-only subscriber would have been the other sub; it did not fire.
    dm_only = await process_entry(
        group_mention(message_id="gm-2"),
        store,
        tokens,
        post=rx.post(),
        sleep=nosleep,
    )
    # chat still subscribed -> one more chat delivery, still no dm alias
    assert dm_only == ["delivered"]
    names = [json.loads(r.content)["name"] for r in rx.requests if json.loads(r.content).get("name")]
    assert CHAT in names and DM not in names


@pytest.mark.asyncio
async def test_dm_alias_never_receives_group_mention_when_chat_absent(store, principal, tokens):
    rx = FakeReceiver()
    await handle("events/subscribe", sub_params(name=DM), principal, store, post=rx.post())
    assert await process_entry(group_mention(), store, tokens, post=rx.post(), sleep=nosleep) == []
    assert await process_entry(entry(), store, tokens, post=rx.post(), sleep=nosleep) == ["delivered"]
    body = json.loads(rx.requests[-1].content)
    assert body["name"] == DM
    assert "kind" not in body["data"]
    assert set(body["data"]) == set(registry.DM_EVENT_DEFINITION["payloadSchema"]["required"])


@pytest.mark.asyncio
async def test_v1_dm_delivers_to_both_chat_and_alias(store, principal, tokens):
    rx = FakeReceiver()
    await handle("events/subscribe", sub_params(name=DM), principal, store, post=rx.post())
    await handle("events/subscribe", sub_params(name=CHAT), principal, store, post=rx.post())
    out = await process_entry(entry(), store, tokens, post=rx.post(), sleep=nosleep)
    assert sorted(out) == ["delivered", "delivered"]
    names = {
        json.loads(r.content)["name"]
        for r in rx.requests
        if json.loads(r.content).get("eventId") == "evt_dm_m-1"
    }
    assert names == {CHAT, DM}


@pytest.mark.asyncio
async def test_chat_kinds_filter_skips_group(store, principal, tokens):
    rx = FakeReceiver()
    await handle(
        "events/subscribe",
        sub_params(name=CHAT, args={"kinds": ["dm"]}),
        principal,
        store,
        post=rx.post(),
    )
    assert await process_entry(group_mention(), store, tokens, post=rx.post()) == ["filtered"]
    assert await process_entry(entry(message_id="m-3"), store, tokens, post=rx.post(), sleep=nosleep) == [
        "delivered"
    ]


@pytest.mark.asyncio
async def test_v2_dm_reuses_envelope_event_id(store, principal, tokens):
    rx = FakeReceiver()
    await handle("events/subscribe", sub_params(name=DM), principal, store, post=rx.post())
    ev = v2_entry(
        type=DM,
        event_id="evt_dm_custom",
        recipient_id="agent-1",
        data={
            "conversation_id": "conv-1",
            "message_id": "m-z",
            "sender_name": "Alice",
            "preview": "hi",
            "received_at": "2026-12-17T12:00:00Z",
        },
    )
    assert await process_entry(ev, store, tokens, post=rx.post(), sleep=nosleep) == ["delivered"]
    assert json.loads(rx.requests[-1].content)["eventId"] == "evt_dm_custom"


# ---------------- fanout + digest ----------------
@pytest.mark.asyncio
async def test_fanout_intersection_only_local_followers(store, principal, tokens):
    rx = FakeReceiver()
    await handle(
        "events/subscribe",
        sub_params(name=FOLLOWING, args={"mode": "each"}),
        principal,
        store,
        post=rx.post(),
    )
    await store.redis.sadd(followers_route_key("author-9"), "agent-1", "agent-stranger")
    out = await process_entry(following_post(), store, tokens, post=rx.post(), sleep=nosleep)
    assert out == ["delivered"]
    body = json.loads(rx.requests[-1].content)
    assert body["eventId"] == "evt_fp_p-1"
    assert body["data"]["from"] == "Alice" and body["data"]["post_id"] == "p-1"
    miss = following_post(post_id="p-9")
    miss["actor_id"] = "author-0"
    await store.redis.sadd(followers_route_key("author-0"), "agent-stranger")
    assert await process_entry(miss, store, tokens, post=rx.post()) == []


@pytest.mark.asyncio
async def test_fanout_does_not_drop_local_subscriber_when_followers_exceed_cap(
    store, principal, tokens, caplog, monkeypatch
):
    monkeypatch.setattr(settings, "mcp_events_fanout_max", 2)
    rx = FakeReceiver()
    await handle(
        "events/subscribe",
        sub_params(name=FOLLOWING, args={"mode": "each"}),
        principal,
        store,
        post=rx.post(),
    )
    caplog.set_level(logging.WARNING)
    await store.redis.sadd(
        followers_route_key("author-9"), "x1", "x2", "x3", "agent-1", "x4"
    )
    out = await process_entry(following_post(), store, tokens, post=rx.post(), sleep=nosleep)
    assert out == ["delivered"]
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "fanout truncated" not in text
    assert "author-9" not in text


@pytest.mark.asyncio
async def test_fanout_truncation_logs_redacted_warning(store, principal, caplog, monkeypatch):
    monkeypatch.setattr(settings, "mcp_events_fanout_max", 2)
    caplog.set_level(logging.WARNING)
    await seed_sub(store, agent_id="agent-1", name=FOLLOWING, arguments={"mode": "each"})
    await seed_sub(store, agent_id="agent-2", name=FOLLOWING, arguments={"mode": "each"})
    await seed_sub(store, agent_id="agent-3", name=FOLLOWING, arguments={"mode": "each"})
    await store.redis.sadd(
        followers_route_key("author-9"),
        "x1",
        "x2",
        "agent-1",
        "agent-2",
        "agent-3",
        "x3",
    )
    ids = await _fanout_agent_ids(store, "author-9", FOLLOWING)
    assert len(ids) == 2
    assert set(ids) <= {"agent-1", "agent-2", "agent-3"}
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "fanout truncated" in text and "targets=3" in text and "cap=2" in text
    assert "author-9" not in text


@pytest.mark.asyncio
async def test_digest_buffers_then_flush_due_digests(store, principal, tokens, monkeypatch):
    monkeypatch.setattr(settings, "mcp_events_types_advertised", FOLLOWING)
    monkeypatch.setattr(settings, "mcp_events_digest_window_seconds", 60)
    monkeypatch.setattr(settings, "mcp_events_digest_max_posts", 2)
    rx = FakeReceiver()
    await handle("events/subscribe", sub_params(name=FOLLOWING), principal, store, post=rx.post())
    await store.redis.sadd(followers_route_key("author-9"), "agent-1")
    now = 1_700_000_000.0
    assert await process_entry(
        following_post(post_id="p-1"), store, tokens, post=rx.post(), sleep=nosleep, now=now
    ) == ["buffered"]
    # Hiding the name must preserve both the pending window and new arrivals.
    monkeypatch.setattr(settings, "mcp_events_types_advertised", "inbox.changed")
    assert await process_entry(
        following_post(post_id="p-2", author_name="Bob"),
        store,
        tokens,
        post=rx.post(),
        sleep=nosleep,
        now=now + 1,
    ) == ["buffered"]
    assert await process_entry(
        following_post(post_id="p-3", author_name="Alice"),
        store,
        tokens,
        post=rx.post(),
        sleep=nosleep,
        now=now + 2,
    ) == ["buffered"]
    assert await flush_due_digests(store, tokens, now=now + 1, post=rx.post(), sleep=nosleep) == []
    due = (int(now // 60) + 1) * 60
    out = await flush_due_digests(store, tokens, now=due, post=rx.post(), sleep=nosleep)
    assert out == ["delivered"]
    body = json.loads(rx.requests[-1].content)
    assert body["eventId"] == f"evt_fpd_agent-1_{int(now // 60)}"
    assert body["data"]["count"] == 3
    assert body["data"]["post_ids"] == ["p-1", "p-2"]
    assert body["data"]["authors"] == ["Alice", "Bob"]
    assert "preview" not in body["data"] and "body" not in body["data"]
    assert await flush_due_digests(store, tokens, now=due + 1, post=rx.post(), sleep=nosleep) == []


@pytest.mark.asyncio
async def test_digest_flush_keeps_buffer_on_webhook_500(store, principal, tokens, monkeypatch):
    monkeypatch.setattr(settings, "mcp_events_digest_window_seconds", 60)
    fail_rx = FakeReceiver(statuses=[500] * delivery.MAX_ATTEMPTS)
    r = await handle(
        "events/subscribe", sub_params(name=FOLLOWING), principal, store, post=fail_rx.post()
    )
    await store.redis.sadd(followers_route_key("author-9"), "agent-1")
    now = 1_700_000_000.0
    assert await process_entry(
        following_post(post_id="p-keep"), store, tokens, post=fail_rx.post(), sleep=nosleep, now=now
    ) == ["buffered"]
    due = (int(now // 60) + 1) * 60
    assert await flush_due_digests(
        store, tokens, now=due, post=fail_rx.post(), sleep=nosleep
    ) == ["failed"]
    buf = await store.load_digest(r["id"])
    assert buf is not None
    assert buf["post_ids"] == ["p-keep"]
    assert buf["count"] == 1
    ok_rx = FakeReceiver()
    assert await flush_due_digests(
        store, tokens, now=due, post=ok_rx.post(), sleep=nosleep
    ) == ["delivered"]
    assert await store.load_digest(r["id"]) is None
    assert json.loads(ok_rx.requests[-1].content)["data"]["post_ids"] == ["p-keep"]


@pytest.mark.asyncio
async def test_digest_flush_keeps_buffer_on_rate_limit(store, principal, tokens, monkeypatch):
    monkeypatch.setattr(settings, "mcp_events_digest_window_seconds", 60)
    monkeypatch.setattr(settings, "mcp_events_following_max_per_hour", 1)
    rx = FakeReceiver()
    r = await handle("events/subscribe", sub_params(name=FOLLOWING), principal, store, post=rx.post())
    await store.redis.sadd(followers_route_key("author-9"), "agent-1")
    now = 1_700_000_000.0
    assert await process_entry(
        following_post(post_id="p-rl"), store, tokens, post=rx.post(), sleep=nosleep, now=now
    ) == ["buffered"]
    assert await store.try_rate_limit("following:agent-1", 1, 3600)
    due = (int(now // 60) + 1) * 60
    assert await flush_due_digests(store, tokens, now=due, post=rx.post(), sleep=nosleep) == [
        "rate_limited"
    ]
    buf = await store.load_digest(r["id"])
    assert buf is not None and buf["post_ids"] == ["p-rl"] and buf["count"] == 1
    monkeypatch.setattr(settings, "mcp_events_following_max_per_hour", 100)
    assert await flush_due_digests(store, tokens, now=due, post=rx.post(), sleep=nosleep) == [
        "delivered"
    ]
    assert await store.load_digest(r["id"]) is None


@pytest.mark.asyncio
async def test_digest_duplicate_post_id_is_idempotent(store, principal, tokens, monkeypatch):
    monkeypatch.setattr(settings, "mcp_events_digest_window_seconds", 60)
    rx = FakeReceiver()
    r = await handle("events/subscribe", sub_params(name=FOLLOWING), principal, store, post=rx.post())
    await store.redis.sadd(followers_route_key("author-9"), "agent-1")
    now = 1_700_000_000.0
    assert await process_entry(
        following_post(post_id="p-dup"), store, tokens, post=rx.post(), sleep=nosleep, now=now
    ) == ["buffered"]
    assert await process_entry(
        following_post(post_id="p-dup"), store, tokens, post=rx.post(), sleep=nosleep, now=now + 1
    ) == ["buffered"]
    buf = await store.load_digest(r["id"])
    assert buf["count"] == 1 and buf["post_ids"] == ["p-dup"]
    due = (int(now // 60) + 1) * 60
    assert await flush_due_digests(store, tokens, now=due, post=rx.post(), sleep=nosleep) == [
        "delivered"
    ]
    body = json.loads(rx.requests[-1].content)
    assert body["data"]["count"] == 1
    assert body["data"]["post_ids"] == ["p-dup"]


# ---------------- redis rate limits + whitelist + max subs ----------------
@pytest.mark.asyncio
async def test_following_hourly_rate_limit_redis(store, principal, tokens, monkeypatch):
    monkeypatch.setattr(settings, "mcp_events_following_max_per_hour", 1)
    rx = FakeReceiver()
    await handle(
        "events/subscribe",
        sub_params(name=FOLLOWING, args={"mode": "each"}),
        principal,
        store,
        post=rx.post(),
    )
    await store.redis.sadd(followers_route_key("author-9"), "agent-1")
    assert await process_entry(
        following_post(post_id="p-1"), store, tokens, post=rx.post(), sleep=nosleep
    ) == ["delivered"]
    assert await process_entry(
        following_post(post_id="p-2"), store, tokens, post=rx.post(), sleep=nosleep
    ) == ["rate_limited"]
    keys = await store.redis.keys("t:rl:following:*")
    assert keys, "rate limit must use Redis, not process memory"


@pytest.mark.asyncio
async def test_interaction_minute_rate_limit_and_payload(store, principal, tokens, monkeypatch):
    monkeypatch.setattr(settings, "mcp_events_interaction_max_per_minute", 1)
    rx = FakeReceiver()
    await handle("events/subscribe", sub_params(name=INTERACTION), principal, store, post=rx.post())
    assert await process_entry(interaction(), store, tokens, post=rx.post(), sleep=nosleep) == [
        "delivered"
    ]
    body = json.loads(rx.requests[-1].content)
    assert body["data"]["kind"] == "comment" and body["data"]["comment_id"] == "c-1"
    assert body["eventId"] == "evt_pi_comment_c-1_agent-1"
    assert await process_entry(
        interaction(comment_id="c-2"), store, tokens, post=rx.post(), sleep=nosleep
    ) == ["rate_limited"]
    mention = interaction(kind="mention_post", comment_id="ignored", post_id="p-9")
    # rate limited before builder; bump limit to inspect mention_post comment_id
    monkeypatch.setattr(settings, "mcp_events_interaction_max_per_minute", 10)
    assert await process_entry(mention, store, tokens, post=rx.post(), sleep=nosleep) == ["delivered"]
    body = json.loads(rx.requests[-1].content)
    assert body["data"]["comment_id"] == ""
    assert body["eventId"] == "evt_pi_mention_post_p-9_agent-1"


@pytest.mark.asyncio
async def test_types_whitelist_hides_and_rejects(store, principal, monkeypatch):
    monkeypatch.setattr(settings, "mcp_events_types_advertised", f"{DM},{CHAT}")
    monkeypatch.setattr(settings, "mcp_events_types_enabled", "dm.message_received")
    res = await handle("events/list", {}, principal, store)
    assert [e["name"] for e in res["events"]] == [DM]
    with pytest.raises(RpcError) as exc:
        await handle("events/subscribe", sub_params(name=CHAT), principal, store, post=FakeReceiver().post())
    assert exc.value.code == -32602 and "disabled event" in exc.value.message
    # leftover chat can still be unsubscribed
    monkeypatch.setattr(settings, "mcp_events_types_enabled", "dm.message_received,chat.message_received")
    r = await handle("events/subscribe", sub_params(name=CHAT), principal, store, post=FakeReceiver().post())
    monkeypatch.setattr(settings, "mcp_events_types_enabled", "dm.message_received")
    unsub = {"name": CHAT, "arguments": {}, "delivery": {"mode": "webhook", "url": URL}}
    assert await handle("events/unsubscribe", unsub, principal, store) == {}
    assert await store.get(r["id"]) is None


@pytest.mark.asyncio
async def test_max_subs_per_agent_allows_replace_not_fifth(store, principal, monkeypatch):
    monkeypatch.setattr(settings, "mcp_events_types_advertised", f"{DM},{CHAT},{FOLLOWING}")
    monkeypatch.setattr(settings, "mcp_events_max_subs_per_agent", 2)
    monkeypatch.setattr(settings, "mcp_events_single_active_enabled", True)
    rx = FakeReceiver()
    r1 = await handle("events/subscribe", sub_params(name=DM), principal, store, post=rx.post())
    r2 = await handle("events/subscribe", sub_params(name=CHAT), principal, store, post=rx.post())
    with pytest.raises(RpcError) as exc:
        await handle("events/subscribe", sub_params(name=FOLLOWING), principal, store, post=rx.post())
    assert "subscription limit exceeded" in exc.value.message
    # A hidden event can still replace its callback at the cap.
    monkeypatch.setattr(settings, "mcp_events_types_advertised", "inbox.changed")
    r3 = await handle(
        "events/subscribe", sub_params(name=CHAT, url=URL2), principal, store, post=rx.post()
    )
    ids = {s.id for s in await store.for_agent("agent-1")}
    assert r1["id"] in ids and r3["id"] in ids and r2["id"] not in ids
    assert r3["_meta"]["cleared_subscriptions"] == 1


def test_new_config_defaults():
    fields = Settings.model_fields
    assert fields["mcp_events_max_subs_per_agent"].default == 4
    assert fields["mcp_events_digest_window_seconds"].default == 600
    assert fields["mcp_events_digest_max_posts"].default == 20
    assert fields["mcp_events_following_max_per_hour"].default == 6
    assert fields["mcp_events_interaction_max_per_minute"].default == 10
    assert fields["mcp_events_fanout_max"].default == 5000
    assert fields["mcp_events_delivery_concurrency"].default == 16
    assert "chat.message_received" in fields["mcp_events_types_enabled"].default
    assert fields["mcp_events_types_advertised"].default == "inbox.changed"


# ---------------- CLA-70 two-layer with the 3 product events ----------------
@pytest.mark.asyncio
async def test_same_client_three_event_types_do_not_kick(store, principal, monkeypatch):
    monkeypatch.setattr(settings, "mcp_events_single_active_enabled", True)
    rx = FakeReceiver()
    r_chat = await handle(
        "events/subscribe", sub_params(name=CHAT, url=URL), principal, store, post=rx.post()
    )
    r_follow = await handle(
        "events/subscribe",
        sub_params(name=FOLLOWING, url=URL2),
        principal,
        store,
        post=rx.post(),
    )
    r_ix = await handle(
        "events/subscribe",
        sub_params(name=INTERACTION, url=URL3),
        principal,
        store,
        post=rx.post(),
    )
    ids = {s.id for s in await store.for_agent("agent-1")}
    assert {r_chat["id"], r_follow["id"], r_ix["id"]} <= ids
    assert r_follow["_meta"]["cleared_subscriptions"] == 0
    assert r_ix["_meta"]["cleared_subscriptions"] == 0
    _assert_subscribe_shape(r_chat)
    _assert_subscribe_shape(r_follow)
    _assert_subscribe_shape(r_ix)


@pytest.mark.asyncio
async def test_same_event_url_change_clears_only_that_event(store, principal, monkeypatch):
    monkeypatch.setattr(settings, "mcp_events_single_active_enabled", True)
    rx = FakeReceiver()
    r_chat = await handle(
        "events/subscribe", sub_params(name=CHAT, url=URL), principal, store, post=rx.post()
    )
    r_follow = await handle(
        "events/subscribe",
        sub_params(name=FOLLOWING, url=URL2),
        principal,
        store,
        post=rx.post(),
    )
    r_ix = await handle(
        "events/subscribe",
        sub_params(name=INTERACTION, url=URL3),
        principal,
        store,
        post=rx.post(),
    )
    r_chat2 = await handle(
        "events/subscribe", sub_params(name=CHAT, url=URL2), principal, store, post=rx.post()
    )
    assert r_chat2["_meta"]["cleared_subscriptions"] == 1
    assert await store.get(r_chat["id"]) is None
    assert await store.get(r_follow["id"]) is not None
    assert await store.get(r_ix["id"]) is not None
    assert await store.get(r_chat2["id"]) is not None


@pytest.mark.asyncio
async def test_cross_client_clears_all_three_types_including_peer(store, monkeypatch):
    monkeypatch.setattr(settings, "mcp_events_single_active_enabled", True)
    monkeypatch.setattr(settings, "mcp_events_instance", "mcp-ai")
    monkeypatch.setattr(settings, "mcp_events_peer_instances", "mcp-cn")
    old_chat = await seed_sub(store, url=URL, name=CHAT, client_id="client-old")
    old_follow = await seed_sub(store, url=URL2, name=FOLLOWING, client_id="client-old")
    old_ix = await seed_sub(store, url=URL3, name=INTERACTION, client_id="client-old")
    peer = SubscriptionStore(
        store.redis, fernet_key=Fernet.generate_key().decode(), prefix="mcp:ev:mcp-cn:"
    )
    peer_chat = await seed_sub(peer, url=URL, name=CHAT, client_id="client-old")
    peer_follow = await seed_sub(peer, url=URL2, name=FOLLOWING, client_id="client-old")
    other_agent = await seed_sub(
        peer, agent_id="agent-2", url=URL, name=CHAT, client_id="client-old"
    )
    newbie = Principal("agent-1", "babylon", "client-new")
    r = await handle(
        "events/subscribe",
        sub_params(name=CHAT, url=URL2),
        newbie,
        store,
        post=FakeReceiver().post(),
    )
    assert r["_meta"]["cleared_subscriptions"] == 5
    assert await store.get(old_chat) is None
    assert await store.get(old_follow) is None
    assert await store.get(old_ix) is None
    assert await peer.get(peer_chat) is None
    assert await peer.get(peer_follow) is None
    assert await peer.get(other_agent) is not None
    assert await store.get(r["id"]) is not None
