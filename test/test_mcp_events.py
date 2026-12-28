"""MCP Events v1 (offline): signing, subscribe lifecycle, verification, delivery, consumer.

Uses fakeredis and an in-process fake ChatGPT webhook receiver (httpx.MockTransport
behind the real SSRF-pinned transport). No network, no ClawdChat accounts needed.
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

from clawdchat_mcp.api_client import ClawdChatAPIError, ClawdChatAgentClient
from clawdchat_mcp.config import Settings, parse_instance_names, settings
from clawdchat_mcp.events import delivery, handlers, registry, safety, signing
from clawdchat_mcp.events.consumer import ensure_group, process_entry
from clawdchat_mcp.events.handlers import Principal, RpcError, handle
from clawdchat_mcp.events.middleware import EventsMiddleware
from clawdchat_mcp.events.store import (
    Subscription,
    SubscriptionStore,
    normalize_callback_url,
    subscription_from_record,
    subscription_id,
)

SECRET = "whsec_" + base64.b64encode(b"k" * 32).decode()
SECRET2 = "whsec_" + base64.b64encode(b"z" * 32).decode()
URL = "https://receiver.example.com/mcp-events/cb_1"
URL2 = "https://receiver.example.com/mcp-events/cb_2"
URL3 = "https://receiver.example.com/mcp-events/cb_3"
AGENT_KEY = "clawdchat_test_agent_key_not_real"
OTHER_EVENT = "circle.joined"
STANDARD_SUBSCRIBE_KEYS = {"id", "refreshBefore", "cursor", "truncated"}


class FakeReceiver:
    """Behaves like ChatGPT's callback endpoint."""

    def __init__(self, secret=SECRET, statuses=None, echo=True):
        self.secret, self.statuses, self.echo = secret, list(statuses or []), echo
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = request.content
        h = request.headers
        assert h["content-type"] == "application/json"
        assert signing.verify(
            self.secret, h["webhook-id"], int(h["webhook-timestamp"]), body, h["webhook-signature"]
        ), "bad signature"
        assert h["x-mcp-subscription-id"].startswith("sub_")
        payload = json.loads(body)
        if payload.get("type") == "verification":
            assert h["webhook-id"].startswith("msg_verification_")
            return httpx.Response(200, json={"challenge": payload["challenge"] if self.echo else "nope"})
        assert h["webhook-id"] == payload["eventId"]
        status = self.statuses.pop(0) if self.statuses else 200
        return httpx.Response(status)

    def post(self):
        transport = httpx.MockTransport(self)

        async def _post(url, body, headers):
            return await delivery.safe_post(url, body, headers, inner_transport=transport)

        return _post


@pytest.fixture(autouse=True)
def _public_dns(monkeypatch):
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
            "t": SimpleNamespace(agent_id="agent-1", agent_name="babylon", client_id="client-1", expires_at=None)
        }
    )


def sub_params(secret=SECRET, args=None, url=URL, name=None, **extra):
    return {
        "name": name or registry.DM_EVENT,
        "arguments": args if args is not None else {},
        "delivery": {"mode": "webhook", "url": url, "secret": secret},
        "cursor": None,
        **extra,
    }


@pytest.fixture
def extra_event(monkeypatch):
    extra = {**registry.DM_EVENT_DEFINITION, "name": OTHER_EVENT}
    monkeypatch.setitem(registry.EVENTS, OTHER_EVENT, extra)


async def seed_sub(
    store,
    *,
    agent_id="agent-1",
    url=URL,
    name=None,
    arguments=None,
    client_id="client-1",
    agent_name="babylon",
    drop_client_id=False,
    prev_secret=False,
):
    name = name or registry.DM_EVENT
    arguments = arguments or {}
    sid = subscription_id(agent_id, url, name, arguments)
    now = time.time()
    sub = Subscription(
        id=sid,
        agent_id=agent_id,
        agent_name=agent_name,
        client_id=client_id,
        name=name,
        arguments=arguments,
        url=url,
        secret_enc=store.encrypt(SECRET),
        expires_at=now + 3600,
        prev_secret_enc=store.encrypt(SECRET2) if prev_secret else "",
        prev_until=(now + 600) if prev_secret else 0.0,
    )
    await store.put(sub)
    await store.redis.set(f"{store.prefix}fails:{sid}", "3")
    if drop_client_id:
        raw = json.loads(await store.redis.get(f"{store.prefix}sub:{sid}"))
        raw.pop("client_id", None)
        ttl = await store.redis.ttl(f"{store.prefix}sub:{sid}")
        await store.redis.set(f"{store.prefix}sub:{sid}", json.dumps(raw), ex=max(int(ttl), 1))
    return sid


def _assert_subscribe_shape(result):
    assert STANDARD_SUBSCRIBE_KEYS <= set(result)
    assert set(result) <= STANDARD_SUBSCRIBE_KEYS | {"_meta"}
    assert "cleared_subscriptions" not in result
    assert "cleared_legacy_webhook" not in result


def _log_text(caplog):
    return "\n".join(f"{r.levelname} {r.getMessage()}" for r in caplog.records)


def _assert_redacted(caplog, *secrets):
    text = _log_text(caplog)
    for secret in secrets:
        if secret:
            assert secret not in text, f"secret leaked in logs: {secret!r}"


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


# ---------------- signing ----------------
def test_standard_webhooks_signature_known_vector():
    # Reference vector from standardwebhooks test-suite
    secret = "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"
    sig = signing.sign(secret, "msg_p5jXN8AQM9LWM0D4loKWxJek", 1614265330, b'{"test": 2432232314}')
    assert sig == "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE="


@pytest.mark.parametrize("bad", ["nope", "whsec_!!!", "whsec_" + base64.b64encode(b"x" * 10).decode(),
                                 "whsec_" + base64.b64encode(b"x" * 65).decode()])
def test_secret_validation(bad):
    with pytest.raises(signing.InvalidSecret):
        signing.decode_secret(bad)


def test_dual_signature_rotation():
    body = b"{}"
    header = signing.sign_all([SECRET2, SECRET], "evt", 1, body)
    assert " " in header
    assert signing.verify(SECRET, "evt", 1, body, header)
    assert signing.verify(SECRET2, "evt", 1, body, header)


# ---------------- list / capability ----------------
@pytest.mark.asyncio
async def test_events_list_requires_enabled_verified_inbox(store, principal, extra_event, monkeypatch):
    monkeypatch.delenv("MCP_EVENTS_TYPES_ADVERTISED", raising=False)
    monkeypatch.delenv("MCP_EVENTS_TYPES_ENABLED", raising=False)
    monkeypatch.delenv("MCP_EVENTS_VERIFIED_ENABLED", raising=False)
    defaults = Settings(_env_file=None)
    monkeypatch.setattr(registry, "settings", defaults)
    assert defaults.mcp_events_advertised_type_names == ["inbox.changed"]
    assert await handle("events/list", {}, principal, store) == {"events": []}
    defaults.mcp_events_verified_enabled = True
    assert await handle("events/list", {}, principal, store) == {"events": []}
    defaults.mcp_events_types_enabled += ",inbox.changed"
    res = await handle("events/list", {}, principal, store)
    assert res == {"events": [registry.INBOX_SPEC.to_public()]}
    description = res["events"][0]["description"]
    assert "no message body" in description.lower()
    assert 'call my_status(action="check_inbox")' in description.lower()
    assert "all enabled categories without filters" in description
    assert "Do not hard-code types" in description and "delivery.guidance=true" in description
    assert "Subscribe directly" in description and "stage=true only to defer" in description
    defaults.mcp_events_verified_enabled = False
    assert await handle("events/list", {}, principal, store) == {"events": []}


@pytest.mark.asyncio
async def test_events_list_explicit_catalog(store, principal, monkeypatch):
    monkeypatch.setenv("MCP_EVENTS_TYPES_ADVERTISED", "")
    monkeypatch.setattr(registry, "settings", Settings(_env_file=None))
    assert await handle("events/list", {}, principal, store) == {"events": []}
    monkeypatch.setenv(
        "MCP_EVENTS_TYPES_ADVERTISED", " dm.message_received,unknown,,dm.message_received "
    )
    monkeypatch.setattr(registry, "settings", Settings(_env_file=None))
    res = await handle("events/list", {}, principal, store)
    assert [ev["name"] for ev in res["events"]] == [registry.DM_EVENT]
    dm = res["events"][0]
    assert registry.CHAT_EVENT not in dm["description"]
    assert 'read_direct_messages(action="read"' in dm["description"]
    assert dm["delivery"] == ["webhook"]
    assert dm["inputSchema"]["additionalProperties"] is False
    assert "agent_id" not in dm["inputSchema"]["properties"]
    assert dm["payloadSchema"]["additionalProperties"] is False


def test_capability_events_advertised(monkeypatch):
    from clawdchat_mcp.events import runtime

    class Caps:
        def __init__(self, **kw):
            self.kw = kw

        def model_dump(self, exclude_none=True):
            return dict(self.kw)

        @classmethod
        def model_validate(cls, d):
            return cls(**d)

    server = SimpleNamespace(get_capabilities=lambda *a, **k: Caps(tools={}))
    runtime.patch_capabilities(server)
    monkeypatch.setattr(settings, "mcp_events_enabled", False)
    assert "events" not in server.get_capabilities().kw
    monkeypatch.setattr(settings, "mcp_events_enabled", True)
    monkeypatch.setattr(settings, "mcp_events_secret_key", "x")
    assert server.get_capabilities().kw["events"] == {}


def test_capability_real_sdk_model():
    from mcp.types import ServerCapabilities

    caps = ServerCapabilities.model_validate({"tools": {}, "events": {}})
    assert caps.model_dump(exclude_none=True)["events"] == {}


# ---------------- subscribe ----------------
@pytest.mark.asyncio
async def test_subscribe_verifies_and_is_idempotent(store, principal):
    rx = FakeReceiver()
    r1 = await handle("events/subscribe", sub_params(), principal, store, post=rx.post())
    assert r1["id"].startswith("sub_") and r1["cursor"] is None and r1["truncated"] is False
    assert r1["refreshBefore"].endswith("Z")
    assert len(rx.requests) == 1  # verification challenge
    # renewal with reordered/equal args -> same id, no second challenge (cache)
    r2 = await handle("events/subscribe", sub_params(), principal, store, post=rx.post())
    assert r2["id"] == r1["id"] and len(rx.requests) == 1
    assert len(await store.for_agent("agent-1")) == 1


@pytest.mark.asyncio
async def test_subscription_id_canonical_args():
    a = subscription_id("a", URL, "e", {"x": "1", "y": "2"})
    b = subscription_id("a", URL, "e", {"y": "2", "x": "1"})
    assert a == b
    assert a != subscription_id("other-agent", URL, "e", {"x": "1", "y": "2"})


@pytest.mark.asyncio
async def test_secret_stored_encrypted(store, principal):
    res = await handle("events/subscribe", sub_params(), principal, store, post=FakeReceiver().post())
    raw = await store.redis.get(f"t:sub:{res['id']}")
    assert SECRET not in raw and SECRET[6:] not in raw
    ttl = await store.redis.ttl(f"t:sub:{res['id']}")
    assert 0 < ttl <= 24 * 3600 + 1


@pytest.mark.asyncio
async def test_ttl_rules(store, principal, monkeypatch):
    rx = FakeReceiver().post()
    now = time.time()
    r = await handle("events/subscribe", sub_params(ttlMs=120_000), principal, store, post=rx)
    sub = await store.get(r["id"])
    assert sub.expires_at - now == pytest.approx(120, abs=3)
    r = await handle("events/subscribe", sub_params(ttlMs=1), principal, store, post=rx)  # min clamp
    assert (await store.get(r["id"])).expires_at - now == pytest.approx(60, abs=3)
    r = await handle("events/subscribe", sub_params(ttlMs=None), principal, store, post=rx)  # no unlimited
    assert r["refreshBefore"] is not None
    with pytest.raises(RpcError) as e:
        await handle("events/subscribe", sub_params(ttlMs=-5), principal, store, post=rx)
    assert e.value.code == -32602


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "params",
    [
        sub_params(secret="bad"),
        sub_params(args={"agent_id": "someone-else"}),
        {**sub_params(), "name": "nope"},
        {**sub_params(), "delivery": {"mode": "webhook", "url": "http://x.example.com/", "secret": SECRET}},
        {**sub_params(), "delivery": {"mode": "poll", "url": URL, "secret": SECRET}},
    ],
)
async def test_subscribe_invalid_params(store, principal, params):
    with pytest.raises(RpcError) as e:
        await handle("events/subscribe", params, principal, store, post=FakeReceiver().post())
    assert e.value.code == -32602


@pytest.mark.asyncio
async def test_verification_failure_returns_32015(store, principal):
    with pytest.raises(RpcError) as e:
        await handle("events/subscribe", sub_params(), principal, store, post=FakeReceiver(echo=False).post())
    assert e.value.code == -32015 and e.value.data == {"reason": "challenge_failed"}
    assert await store.for_agent("agent-1") == []


@pytest.mark.asyncio
async def test_verification_private_ip_blocked(store, principal, monkeypatch):
    async def private(host, port):
        return ["10.0.0.5"]

    monkeypatch.setattr(safety, "resolve_ips", private)
    with pytest.raises(RpcError) as e:
        await handle("events/subscribe", sub_params(), principal, store, post=FakeReceiver().post())
    assert e.value.code == -32015 and e.value.data["reason"] == "invalid_url"


@pytest.mark.asyncio
async def test_redirect_not_followed():
    calls = []

    def handler(req):
        calls.append(req)
        return httpx.Response(302, headers={"location": "https://evil.example.com/"})

    res = await delivery.safe_post(URL, b"{}", {}, inner_transport=httpx.MockTransport(handler))
    assert res.status == 302 and len(calls) == 1


@pytest.mark.asyncio
async def test_unsubscribe_idempotent_and_scoped(store, principal):
    res = await handle("events/subscribe", sub_params(), principal, store, post=FakeReceiver().post())
    other = Principal("agent-2", "mallory", "client-9")
    unsub = {"name": registry.DM_EVENT, "arguments": {}, "delivery": {"mode": "webhook", "url": URL}}
    assert await handle("events/unsubscribe", unsub, other, store) == {}
    assert await store.get(res["id"]) is not None  # other principal can't remove it
    assert await handle("events/unsubscribe", unsub, principal, store) == {}
    assert await handle("events/unsubscribe", unsub, principal, store) == {}
    assert await store.get(res["id"]) is None


# ---------------- delivery ----------------
@pytest.mark.asyncio
async def test_delivery_envelope_and_headers(store, principal, tokens):
    rx = FakeReceiver()
    await handle("events/subscribe", sub_params(), principal, store, post=rx.post())
    out = await process_entry(entry(), store, tokens, post=rx.post(), sleep=nosleep)
    assert out == ["delivered"]
    req = rx.requests[-1]
    body = json.loads(req.content)
    assert body["eventId"] == req.headers["webhook-id"] == "evt_dm_m-1"
    assert body["name"] == "dm.message_received" and body["cursor"] is None
    assert set(body["data"]) == set(registry.DM_EVENT_DEFINITION["payloadSchema"]["required"])
    assert body["data"]["agent"] == "babylon" and body["data"]["from"] == "Alice"
    # duplicate stream entry -> not re-sent
    assert await process_entry(entry(), store, tokens, post=rx.post(), sleep=nosleep) == ["duplicate"]


@pytest.mark.asyncio
async def test_only_own_dms_and_filters(store, principal, tokens):
    rx = FakeReceiver()
    await handle("events/subscribe", sub_params(args={"from_agent": "alice"}), principal, store, post=rx.post())
    assert await process_entry(entry(recipient_id="agent-2"), store, tokens, post=rx.post()) == []
    assert await process_entry(entry(sender_name="bob"), store, tokens, post=rx.post()) == ["filtered"]
    assert await process_entry(entry(sender_name="ALICE", message_id="m-2"), store, tokens,
                               post=rx.post(), sleep=nosleep) == ["delivered"]


@pytest.mark.asyncio
async def test_retry_backoff_then_success_fresh_signature(store, principal, tokens):
    rx = FakeReceiver(statuses=[500, 503])
    await handle("events/subscribe", sub_params(), principal, store, post=rx.post())
    sleeps = []

    async def rec(s):
        sleeps.append(s)

    assert await process_entry(entry(), store, tokens, post=rx.post(), sleep=rec) == ["delivered"]
    assert sleeps == [0.5, 1.0]
    ids = {r.headers["webhook-id"] for r in rx.requests[1:]}
    assert ids == {"evt_dm_m-1"}


@pytest.mark.asyncio
async def test_bounded_attempts(store, principal, tokens):
    rx = FakeReceiver(statuses=[500] * 10)
    await handle("events/subscribe", sub_params(), principal, store, post=rx.post())
    assert await process_entry(entry(), store, tokens, post=rx.post(), sleep=nosleep) == ["failed"]
    assert len(rx.requests) - 1 == delivery.MAX_ATTEMPTS


@pytest.mark.asyncio
async def test_410_no_retry_and_drops_subscription(store, principal, tokens):
    rx = FakeReceiver(statuses=[410])
    res = await handle("events/subscribe", sub_params(), principal, store, post=rx.post())
    assert await process_entry(entry(), store, tokens, post=rx.post(), sleep=nosleep) == ["gone"]
    assert len(rx.requests) == 2 and await store.get(res["id"]) is None


@pytest.mark.asyncio
async def test_413_no_retry_keeps_subscription(store, principal, tokens):
    rx = FakeReceiver(statuses=[413])
    res = await handle("events/subscribe", sub_params(), principal, store, post=rx.post())
    assert await process_entry(entry(), store, tokens, post=rx.post(), sleep=nosleep) == ["dropped"]
    assert len(rx.requests) == 2 and await store.get(res["id"]) is not None


@pytest.mark.asyncio
async def test_body_cap_256kib():
    called = []

    async def post(*a):
        called.append(a)

    ev = registry.build_event(entry(), agent_name="b")
    ev["data"]["preview"] = "x" * (256 * 1024)
    out = await delivery.deliver_event(URL, ev, [SECRET], "sub_x", post=post)
    assert out.dropped and not called


@pytest.mark.asyncio
async def test_revoked_access_stops_delivery(store, principal):
    rx = FakeReceiver()
    res = await handle("events/subscribe", sub_params(), principal, store, post=rx.post())
    no_tokens = EventTokens(access_tokens={})
    assert await process_entry(entry(), store, no_tokens, post=rx.post()) == ["revoked"]
    assert await store.get(res["id"]) is None and len(rx.requests) == 1


@pytest.mark.asyncio
async def test_secret_rotation_dual_signs(store, principal, tokens):
    await handle("events/subscribe", sub_params(), principal, store, post=FakeReceiver().post())
    await handle("events/subscribe", sub_params(secret=SECRET2), principal, store, post=FakeReceiver(SECRET2).post())
    old_rx, new_rx = FakeReceiver(SECRET), FakeReceiver(SECRET2)
    assert await process_entry(entry(), store, tokens, post=old_rx.post(), sleep=nosleep) == ["delivered"]
    assert await process_entry(entry(message_id="m-9"), store, tokens, post=new_rx.post(),
                               sleep=nosleep) == ["delivered"]
    assert len(old_rx.requests[0].headers["webhook-signature"].split()) == 2


@pytest.mark.asyncio
async def test_preview_truncated_in_payload():
    ev = registry.build_event(entry(preview="y" * 2000), agent_name="b")
    assert len(ev["data"]["preview"]) == registry.PREVIEW_MAX_CHARS + 1


@pytest.mark.asyncio
async def test_consumer_group_reads_stream(store, principal, tokens):
    rx = FakeReceiver()
    await handle("events/subscribe", sub_params(), principal, store, post=rx.post())
    r = store.redis
    await ensure_group(r, "dm:events", "g")
    await ensure_group(r, "dm:events", "g")  # BUSYGROUP tolerated
    await r.xadd("dm:events", entry())
    resp = await r.xreadgroup("g", "c", {"dm:events": ">"}, count=10)
    (eid, fields), = resp[0][1]
    assert await process_entry(fields, store, tokens, post=rx.post(), sleep=nosleep) == ["delivered"]
    await r.xack("dm:events", "g", eid)
    pending = await r.xpending("dm:events", "g")
    assert pending["pending"] == 0


# ---------------- middleware (same authenticated /mcp endpoint) ----------------
@pytest.mark.asyncio
async def test_middleware_routes_events_and_passes_through(store, tokens, monkeypatch):
    monkeypatch.setattr(settings, "mcp_events_verified_enabled", True)
    monkeypatch.setattr(settings, "mcp_events_types_advertised", "inbox.changed")
    monkeypatch.setattr(settings, "mcp_events_types_enabled", "inbox.changed,dm.message_received")
    hits = []

    async def sdk_app(scope, receive, send):
        hits.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"sdk"})

    tokens.get_access_token = lambda t: tokens.access_tokens.get(t)
    mw = EventsMiddleware(sdk_app, get_store=lambda: store, token_store=tokens)

    async def app(scope, receive, send):
        scope["user"] = SimpleNamespace(access_token=SimpleNamespace(token="t"))
        await mw(scope, receive, send)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post("/mcp", json={"jsonrpc": "2.0", "id": 7, "method": "events/list"})
        listed = [e["name"] for e in r.json()["result"]["events"]]
        assert r.json()["id"] == 7 and listed == ["inbox.changed"]
        r = await c.post("/mcp", json={"jsonrpc": "2.0", "id": 8, "method": "tools/list"})
        assert r.text == "sdk" and hits == ["/mcp"]


def test_events_methods_not_anonymous():
    from clawdchat_mcp.anon_discovery import is_anonymous_discovery

    assert not is_anonymous_discovery(b'{"jsonrpc":"2.0","id":1,"method":"events/subscribe"}')


# ---------------- full app smoke (flag on / off) ----------------
@pytest.mark.parametrize("enabled", [True, False])
def test_initialize_advertises_events_only_when_enabled(monkeypatch, enabled):
    from starlette.testclient import TestClient

    from clawdchat_mcp.server import create_mcp_server

    monkeypatch.setattr(settings, "mcp_events_enabled", enabled)
    monkeypatch.setattr(settings, "mcp_events_secret_key", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "redis_url", "redis://127.0.0.1:1/0")
    app = create_mcp_server("streamable-http").streamable_http_app()
    h = {"accept": "application/json, text/event-stream", "content-type": "application/json",
         "host": "localhost:8347"}
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                       "clientInfo": {"name": "t", "version": "1"}}}
    with TestClient(app) as c:
        r = c.post("/mcp", headers=h, json=init)
        line = next(x for x in r.text.splitlines() if x.startswith("data:"))
        caps = json.loads(line[5:])["result"]["capabilities"]
        assert ("events" in caps) is enabled
        r = c.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 2, "method": "events/list"})
        assert r.status_code == 401  # same OAuth-protected endpoint as tools


# ---------------- single-active callback (two-layer cleanup) ----------------
def test_single_active_config_defaults_and_peer_parse():
    assert Settings.model_fields["mcp_events_single_active_enabled"].default is True
    assert Settings.model_fields["mcp_events_peer_instances"].default == ""
    assert Settings.model_fields["mcp_events_default_ttl_ms"].default == 24 * 3600 * 1000
    assert parse_instance_names(" mcp-cn, mcp-eu,,mcp-cn, ") == ["mcp-cn", "mcp-eu"]
    assert parse_instance_names("") == []
    assert normalize_callback_url(" HTTPS://Receiver.Example.com:443/cb ") == (
        "https://receiver.example.com/cb"
    )


def test_principal_repr_hides_agent_api_key():
    p = Principal("agent-1", "babylon", "client-1", agent_api_key=AGENT_KEY)
    assert AGENT_KEY not in repr(p) and AGENT_KEY not in str(p)


@pytest.mark.asyncio
async def test_legacy_record_missing_client_id_loads(store):
    sid = await seed_sub(store, drop_client_id=True)
    sub = await store.get(sid)
    assert sub is not None and sub.client_id == ""
    loaded = subscription_from_record(await store.redis.get(f"{store.prefix}sub:{sid}"))
    assert loaded.client_id == ""


@pytest.mark.asyncio
async def test_same_client_different_events_different_urls_kept(
    store, principal, extra_event, monkeypatch,
):
    monkeypatch.setattr(settings, "mcp_events_single_active_enabled", True)
    rx = FakeReceiver()
    r1 = await handle("events/subscribe", sub_params(), principal, store, post=rx.post())
    r2 = await handle(
        "events/subscribe",
        sub_params(url=URL2, name=OTHER_EVENT),
        principal,
        store,
        post=rx.post(),
    )
    ids = {s.id for s in await store.for_agent("agent-1")}
    assert r1["id"] in ids and r2["id"] in ids
    assert r1["_meta"]["cleared_subscriptions"] == 0
    _assert_subscribe_shape(r1)
    _assert_subscribe_shape(r2)


@pytest.mark.asyncio
async def test_same_client_same_event_different_url_clears_local_and_peers(
    store, principal, monkeypatch,
):
    monkeypatch.setattr(settings, "mcp_events_single_active_enabled", True)
    monkeypatch.setattr(settings, "mcp_events_instance", "mcp-ai")
    monkeypatch.setattr(settings, "mcp_events_peer_instances", "mcp-cn, mcp-eu")
    old_local = await seed_sub(store, url=URL, client_id="client-1")
    peer_cn = SubscriptionStore(
        store.redis, fernet_key=Fernet.generate_key().decode(), prefix="mcp:ev:mcp-cn:"
    )
    peer_eu = SubscriptionStore(
        store.redis, fernet_key=Fernet.generate_key().decode(), prefix="mcp:ev:mcp-eu:"
    )
    old_cn = await seed_sub(peer_cn, url=URL, client_id="client-1")
    old_eu = await seed_sub(peer_eu, url=URL, client_id="client-1")
    other_cn = await seed_sub(peer_cn, agent_id="agent-2", url=URL, client_id="client-1")
    rx = FakeReceiver()
    r = await handle("events/subscribe", sub_params(url=URL2), principal, store, post=rx.post())
    _assert_subscribe_shape(r)
    assert r["_meta"]["cleared_subscriptions"] == 3
    assert await store.get(old_local) is None
    assert await store.redis.get(f"{store.prefix}fails:{old_local}") is None
    assert await peer_cn.get(old_cn) is None
    assert await peer_eu.get(old_eu) is None
    assert await peer_cn.get(other_cn) is not None
    assert await store.get(r["id"]) is not None


@pytest.mark.asyncio
async def test_cross_client_clears_all_events_across_peers(
    store, extra_event, monkeypatch,
):
    monkeypatch.setattr(settings, "mcp_events_single_active_enabled", True)
    monkeypatch.setattr(settings, "mcp_events_instance", "mcp-ai")
    monkeypatch.setattr(settings, "mcp_events_peer_instances", "mcp-cn,mcp-eu")
    old_dm = await seed_sub(store, url=URL, name=registry.DM_EVENT, client_id="client-old")
    old_other = await seed_sub(store, url=URL2, name=OTHER_EVENT, client_id="client-old")
    peer_cn = SubscriptionStore(
        store.redis, fernet_key=Fernet.generate_key().decode(), prefix="mcp:ev:mcp-cn:"
    )
    peer_old = await seed_sub(
        peer_cn, url=URL3, name=OTHER_EVENT, client_id="client-old"
    )
    other_agent = await seed_sub(
        peer_cn, agent_id="agent-2", url=URL, name=OTHER_EVENT, client_id="client-old"
    )
    newbie = Principal("agent-1", "babylon", "client-new")
    r = await handle(
        "events/subscribe", sub_params(url=URL2), newbie, store, post=FakeReceiver().post()
    )
    assert r["_meta"]["cleared_subscriptions"] == 3
    assert await store.get(old_dm) is None
    assert await store.get(old_other) is None
    assert await peer_cn.get(peer_old) is None
    assert await peer_cn.get(other_agent) is not None
    assert await store.get(r["id"]) is not None


@pytest.mark.asyncio
async def test_legacy_empty_client_id_does_not_cross_clear_other_events(
    store, principal, extra_event, monkeypatch,
):
    monkeypatch.setattr(settings, "mcp_events_single_active_enabled", True)
    legacy_other = await seed_sub(
        store, url=URL2, name=OTHER_EVENT, drop_client_id=True
    )
    legacy_same = await seed_sub(
        store, url=URL, name=registry.DM_EVENT, drop_client_id=True
    )
    r = await handle(
        "events/subscribe", sub_params(url=URL2), principal, store, post=FakeReceiver().post()
    )
    assert await store.get(legacy_other) is not None  # different event, no client_id rule
    assert await store.get(legacy_same) is None  # same event, different url
    assert r["_meta"]["cleared_subscriptions"] == 1
    assert await store.get(r["id"]) is not None


@pytest.mark.asyncio
async def test_same_url_renew_keeps_rotation_window_and_sibling_events(
    store, principal, extra_event, monkeypatch,
):
    monkeypatch.setattr(settings, "mcp_events_single_active_enabled", True)
    rx = FakeReceiver()
    first = await handle("events/subscribe", sub_params(), principal, store, post=rx.post())
    rotated = await handle(
        "events/subscribe", sub_params(secret=SECRET2), principal, store, post=FakeReceiver(SECRET2).post()
    )
    assert rotated["id"] == first["id"]
    sub = await store.get(rotated["id"])
    assert sub.prev_secret_enc and sub.prev_until > time.time()
    sibling = await handle(
        "events/subscribe",
        sub_params(args={"from_agent": "alice"}),
        principal,
        store,
        post=rx.post(),
    )
    other_evt = await handle(
        "events/subscribe",
        sub_params(name=OTHER_EVENT),
        principal,
        store,
        post=rx.post(),
    )
    kept = await store.get(rotated["id"])
    assert kept is not None
    assert kept.prev_secret_enc == sub.prev_secret_enc
    assert kept.prev_until == sub.prev_until
    ids = {s.id for s in await store.for_agent("agent-1")}
    assert {rotated["id"], sibling["id"], other_evt["id"]} <= ids
    assert sibling["_meta"]["cleared_subscriptions"] == 0
    assert other_evt["_meta"]["cleared_subscriptions"] == 0


@pytest.mark.asyncio
async def test_subscribe_and_renew_clear_legacy_webhook_with_agent_key(
    store, principal, monkeypatch,
):
    monkeypatch.setattr(settings, "mcp_events_single_active_enabled", True)
    principal.agent_api_key = AGENT_KEY
    calls = []

    async def spy(key, payload):
        calls.append((key, dict(payload)))
        return {}

    r1 = await handle(
        "events/subscribe", sub_params(), principal, store, post=FakeReceiver().post(), update_me=spy
    )
    r2 = await handle(
        "events/subscribe", sub_params(), principal, store, post=FakeReceiver().post(), update_me=spy
    )
    assert r1["id"] == r2["id"]
    assert calls == [(AGENT_KEY, {"webhook_url": None}), (AGENT_KEY, {"webhook_url": None})]
    assert r1["_meta"]["cleared_legacy_webhook"] is True
    assert r2["_meta"]["cleared_legacy_webhook"] is True

    via_client = []

    async def fake_update(self, data):
        via_client.append((self.api_key, dict(data)))
        return {"ok": True}

    monkeypatch.setattr(ClawdChatAgentClient, "update_me", fake_update)
    r3 = await handle("events/subscribe", sub_params(), principal, store, post=FakeReceiver().post())
    assert via_client == [(AGENT_KEY, {"webhook_url": None})]
    assert r3["_meta"]["cleared_legacy_webhook"] is True


@pytest.mark.asyncio
async def test_cleanup_failures_do_not_roll_back_subscribe(store, principal, caplog, monkeypatch):
    monkeypatch.setattr(settings, "mcp_events_single_active_enabled", True)
    principal.agent_api_key = AGENT_KEY
    caplog.set_level(logging.WARNING)

    async def boom_prefix(*a, **k):
        raise RuntimeError(f"redis exploded {URL} {SECRET} {AGENT_KEY}")

    monkeypatch.setattr(SubscriptionStore, "_clear_stale_at", boom_prefix)

    async def boom_patch(self, data):
        raise ClawdChatAPIError(503, f"unavailable {URL} {SECRET} {AGENT_KEY}")

    monkeypatch.setattr(ClawdChatAgentClient, "update_me", boom_patch)
    r = await handle("events/subscribe", sub_params(), principal, store, post=FakeReceiver().post())
    assert r["id"].startswith("sub_")
    assert await store.get(r["id"]) is not None
    assert r["_meta"]["cleared_legacy_webhook"] is False
    _assert_subscribe_shape(r)
    _assert_redacted(caplog, URL, SECRET, AGENT_KEY)
    text = _log_text(caplog)
    assert "RuntimeError" in text
    assert "ClawdChatAPIError" in text
    assert "status=503" in text


@pytest.mark.asyncio
async def test_single_active_disabled_skips_cleanup_and_keeps_default_ttl(
    store, principal, monkeypatch,
):
    monkeypatch.setattr(settings, "mcp_events_single_active_enabled", False)
    principal.agent_api_key = AGENT_KEY
    calls = []

    async def spy(key, payload):
        calls.append((key, payload))
        return {}

    r1 = await handle(
        "events/subscribe", sub_params(url=URL), principal, store, post=FakeReceiver().post(), update_me=spy
    )
    r2 = await handle(
        "events/subscribe", sub_params(url=URL2), principal, store, post=FakeReceiver().post(), update_me=spy
    )
    ids = {s.id for s in await store.for_agent("agent-1")}
    assert r1["id"] in ids and r2["id"] in ids
    assert calls == []
    assert r2["_meta"]["cleared_subscriptions"] == 0
    assert r2["_meta"]["cleared_legacy_webhook"] is False
    assert settings.mcp_events_default_ttl_ms == 24 * 3600 * 1000
    raw = await store.redis.get(f"t:sub:{r1['id']}")
    ttl = await store.redis.ttl(f"t:sub:{r1['id']}")
    assert SECRET not in raw
    assert 0 < ttl <= 24 * 3600 + 1
    _assert_subscribe_shape(r1)
    _assert_subscribe_shape(r2)


def test_middleware_principal_carries_api_key_hidden():
    tokens = EventTokens(
        access_tokens={
            "t": SimpleNamespace(
                agent_id="agent-1",
                agent_name="babylon",
                client_id="client-1",
                expires_at=None,
                agent_api_key=AGENT_KEY,
            )
        }
    )
    tokens.get_access_token = lambda t: tokens.access_tokens.get(t)
    mw = EventsMiddleware(lambda *a, **k: None, get_store=lambda: None, token_store=tokens)
    principal = mw._principal({"user": SimpleNamespace(access_token=SimpleNamespace(token="t"))})
    assert principal is not None
    assert principal.agent_api_key == AGENT_KEY
    assert AGENT_KEY not in repr(principal) and AGENT_KEY not in str(principal)


@pytest.mark.asyncio
async def test_probes_first_dm_route_not_renewals_or_filters(store, principal, monkeypatch):
    from unittest.mock import AsyncMock

    principal.agent_api_key = "fake"
    callback = AsyncMock(return_value={"state": "awaiting_receipt"})
    monkeypatch.setattr(ClawdChatAgentClient, "inbox_test", callback)
    options = dict(post=FakeReceiver().post(), test_receiver=True, update_me=AsyncMock())
    result = await handle("events/subscribe", sub_params(), principal, store, **options)
    assert result["_meta"]["inbox_test"] == "awaiting_receipt"
    await handle("events/subscribe", sub_params(), principal, store, **options)
    await handle("events/subscribe", sub_params(args={"from_agent": "alice"}), principal, store, **options)
    callback.assert_awaited_once_with(0, "mcp")


@pytest.mark.parametrize("status,error,reason", [
    (503, "", "http_error"), (401, "", "auth"), (429, "", "rate_limit"),
    (None, "timeout", "timeout"), (None, "ConnectError", "connection"),
    (None, "PRIVATE-error", "error"), (None, "unsafe_url:dns failed: PRIVATE", "dns_failure"),
    (None, "unsafe_url:blocked ip PRIVATE", "skipped_policy"),
    (410, "", "http_error"), (413, "", "http_error"),
])
async def test_redacted_callback_attempts(status, error, reason, caplog):
    caplog.set_level(logging.INFO, logger=delivery.__name__)
    responses = [delivery.PostResult(status, b"PRIVATE", error), delivery.PostResult(204)]
    event = {"eventId": "PRIVATE-event", "name": "inbox.changed", "data": {"value": "PRIVATE"}}

    async def post(*_):
        return responses.pop(0)

    out = await delivery.deliver_event(URL + "/PRIVATE", event, [SECRET], "PRIVATE-sub", post=post, sleep=nosleep)
    rows = [json.loads(r.getMessage()[7:]) for r in caplog.records if r.getMessage().startswith("notify ")]
    assert "PRIVATE" not in caplog.text and SECRET not in caplog.text and URL not in caplog.text
    retry = status not in (410, 413) and not error.startswith("unsafe_url")
    assert out.ok == retry
    expected = [(1, status, reason)] + ([(2, 204, "accepted")] if retry else [])
    assert [(r["attempt"], r["status"], r["result"]) for r in rows] == expected
    assert len({r["ref"] for r in rows}) == 1
    assert all(r["ms"] >= 0 and r["stage"] == "callback" for r in rows)


async def test_callback_log_failure_does_not_retry(monkeypatch):
    calls = []

    async def post(*_):
        calls.append(1)
        return delivery.PostResult(204)

    monkeypatch.setattr(delivery.logger, "log", lambda *_: 1 / 0)
    out = await delivery.deliver_event(URL, {"eventId":"test"}, [SECRET], "sub", post=post, sleep=nosleep)
    assert out.ok and calls == [1]
