"""Offline bridge contract tests. The fake site only activates on a valid, timely ACK."""

import asyncio
import base64
import json
import secrets
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import fakeredis
import pytest
from cryptography.fernet import Fernet

from conftest import EventTokens

from clawdchat_mcp.api_client import ClawdChatAgentClient, ClawdChatAPIError
from clawdchat_mcp.config import Settings, settings
from clawdchat_mcp.events import delivery, registry, signing, verified
from clawdchat_mcp.events.consumer import process_entry
from clawdchat_mcp.events.handlers import Principal, RpcError, handle
from clawdchat_mcp.events.store import SubscriptionStore
from clawdchat_mcp.events.verified_consumer import process_verified, run_verified

CHAT, DM, POST = registry.CHAT_EVENT, registry.DM_EVENT, registry.INTERACTION_EVENT
URL = "https://callback.example.org/chat"
SECRET = "whsec_" + base64.b64encode(b"s" * 32).decode()
SUBSCRIBE = "events/subscribe"
UNSUBSCRIBE = "events/unsubscribe"


def params(name=CHAT, **fields):
    return {"name": name, "delivery": {"mode": "webhook", "url": URL, "secret": SECRET}, **fields}


def iso(seconds):
    return datetime.fromtimestamp(time.time() + seconds, timezone.utc).isoformat()


class Site:
    def __init__(self, store):
        self.store = store
        self.uid = str(uuid4())
        self.agent = Principal(self.uid, "agent", "oauth", "agent-key")
        self.tokens = EventTokens(
            access_tokens={"t": SimpleNamespace(**vars(self.agent), expires_at=None)}
        )
        self.key = verified.fence(self.uid)
        self.state = {"method": "manual", "version": "0", "options": {"enabled": True, "mcp": True}}
        self.calls = []
        self.callbacks = []
        self.acks = 0
        self.gen = str(uuid4())
        self.code = secrets.token_urlsafe(24)

    async def request(self, method, path, **kw):
        self.calls.append((method, path))
        if method == "GET":
            assert path == "/api/v1/agents/me/connection"
            return {"agent_id": self.uid, "connection": self.state}
        assert (method, path) == ("POST", "/api/v1/agents/me/connection/ack")
        assert kw == {"json": {"version": self.state["version"], "code": self.code}}
        redis = self.store.redis
        assert not await redis.exists(self.key + ":sending")
        self.acks += 1
        for sub in await self.store.for_agent(self.uid):
            await self.store.delete(sub.id, self.uid)
        await redis.set(self.key, self.gen)
        self.state.update(method="mcp", pending=None, version=str(uuid4()))
        return self.state

    async def post(self, url, body, headers):
        assert url == URL
        assert signing.verify(
            SECRET,
            headers["webhook-id"],
            int(headers["webhook-timestamp"]),
            body,
            headers["webhook-signature"],
        )
        payload = json.loads(body)
        self.callbacks.append(payload)
        if payload.get("type") == "verification":
            return delivery.PostResult(
                200, json.dumps({"challenge": payload["challenge"]}).encode()
            )
        return delivery.PostResult(200)

    async def stage(self, name=CHAT, extra=None):
        result = await handle(
            SUBSCRIBE,
            params(name, stage=True, additionalEvents=extra or []),
            self.agent,
            self.store,
            post=self.post,
        )
        self.ticket = result["_meta"]["ticket"]
        self.sid = result["id"]
        self.stage_key = self.store.prefix + "staged:" + self.ticket
        self.callbacks.clear()
        return result

    def entry(self, source=DM, **data):
        return dict(
            agent_id=self.uid,
            ticket=self.ticket,
            receiver_id=self.sid,
            generation=self.gen,
            data=json.dumps(dict(event=source, agent_id=self.uid, **data)),
        )

    def probe(self):
        version = str(uuid4())
        self.state.update(
            version=version,
            pending={"method": "mcp", "state": "awaiting_ack", "expires_at": iso(90)},
        )
        return self.entry("connection.test", code=self.code, version=version)

    async def consume(self, entry, post=None, sleep=None):
        return await process_verified(
            entry, self.store, self.tokens, post=post or self.post, sleep=sleep
        )

    async def activate(self, name=CHAT, extra=None):
        await self.stage(name, extra)
        assert await self.consume(self.probe()) == "acknowledged"
        assert self.acks == 1
        self.callbacks.clear()


@pytest.fixture
async def site(monkeypatch):
    monkeypatch.setattr(settings, "mcp_events_enabled", True)
    monkeypatch.setattr(settings, "mcp_events_verified_enabled", True)
    monkeypatch.setattr(settings, "mcp_events_instance", "site-" + uuid4().hex)
    monkeypatch.setattr(settings, "mcp_events_secret_key", Fernet.generate_key().decode())
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    store = SubscriptionStore(redis)
    target = Site(store)
    await redis.set(store.prefix + "verified:ready", "worker", ex=60)

    async def request(client, *args, **kwargs):
        assert client.api_key == target.agent.agent_api_key
        return await target.request(*args, **kwargs)

    monkeypatch.setattr(ClawdChatAgentClient, "_request", request)
    yield target
    await redis.aclose()


async def test_off_never_treat_stage_as_legacy(site, monkeypatch):
    assert not Settings(_env_file=None).mcp_events_verified_enabled
    monkeypatch.setattr(settings, "mcp_events_verified_enabled", False)
    with pytest.raises(RpcError):
        await site.stage()
    assert not site.calls and not site.callbacks


async def test_stage_preserves_legacy_and_no_ack_on_callback_failure(site):
    update = AsyncMock()
    original = await handle(
        SUBSCRIBE, params(DM), site.agent, site.store, post=site.post, update_me=update
    )
    update.reset_mock()
    result = await handle(
        SUBSCRIBE,
        params(stage=True, additionalEvents=[POST]),
        site.agent,
        site.store,
        post=site.post,
        update_me=update,
    )
    update.assert_not_awaited()
    meta = result["_meta"]
    assert meta["staged"] and meta["instance"] == settings.mcp_events_instance
    assert set(meta["events"]) == {DM, "group.mention", POST}
    assert not meta["cleared_legacy_webhook"] and not meta["cleared_subscriptions"]
    raw = await site.store.redis.get(site.store.prefix + "staged:" + meta["ticket"])
    assert all(value not in raw for value in (URL, SECRET, site.agent.agent_api_key))
    assert not await site.store.get(result["id"])
    assert [s.id for s in await site.store.for_agent(site.uid)] == [original["id"]]
    site.ticket = meta["ticket"]
    site.sid = result["id"]
    assert (
        await site.consume(site.probe(), AsyncMock(return_value=delivery.PostResult(200, b"{}")))
        == "paused"
    )
    assert site.acks == 0 and not await site.store.redis.exists(site.key)
    assert await process_entry(
        {"type": DM, "recipient_id": site.uid, "message_id": "old"},
        site.store,
        site.tokens,
        post=site.post,
    ) == ["delivered"]


@pytest.mark.parametrize(
    "field",
    [
        "agent_id",
        "receiver_id",
        "ticket",
        "generation",
        "payload_agent",
        "version",
        "code",
        "expired",
        "revoked",
        "timeout",
        "expired_stage",
        "no_ready",
    ],
)
async def test_bad_or_expired_probe_never_acknowledges(site, field):
    await site.stage()
    entry = site.probe()
    data = json.loads(entry["data"])
    if field in ("agent_id", "receiver_id", "ticket", "generation"):
        entry[field] = "wrong"
    elif field == "payload_agent":
        data["agent_id"] = "other"
    elif field == "version":
        data["version"] = "old"
    elif field == "code":
        data["code"] = ""
    elif field == "expired":
        site.state["pending"]["expires_at"] = iso(-1)
    elif field == "expired_stage":
        await site.store.redis.pexpire(site.stage_key, 0)
    elif field == "no_ready":
        await site.store.redis.delete(site.store.prefix + "verified:ready")
    elif field == "revoked":
        site.tokens.access_tokens.clear()
    entry["data"] = json.dumps(data)
    post = AsyncMock(side_effect=TimeoutError) if field == "timeout" else site.post
    assert await site.consume(entry, post) != "acknowledged"
    assert not site.callbacks and site.acks == 0
    assert all(verb == "GET" for verb, _ in site.calls)


async def test_expired_during_callback_and_probe_secrecy(site, caplog):
    result = await site.stage()

    async def expire(*args):
        site.state["pending"]["expires_at"] = iso(-1)
        return await site.post(*args)

    assert await site.consume(site.probe(), expire) == "paused"
    assert site.acks == 0
    assert await site.consume(site.probe()) == "acknowledged"
    assert [p["type"] for p in site.callbacks] == ["verification", "verification"]
    assert site.code not in str(site.callbacks) + str(result) + caplog.text
    assert not await site.store.redis.exists(settings.mcp_events_stream_key)


@pytest.mark.parametrize(
    "name,source,expected",
    [
        (CHAT, DM, CHAT),
        (CHAT, "group.mention", CHAT),
        (DM, DM, DM),
        (DM, "group.mention", None),
        (POST, POST, POST),
    ],
)
async def test_mapping_and_dedupe(site, name, source, expected):
    await site.activate(name)
    entry = site.entry(
        source, event_id="evt_1", message_id="message", group_id="g", kind="reply", post_id="post"
    )
    if expected is None:
        assert await site.consume(entry) == "filtered"
        return
    assert await site.consume(entry) == "delivered"
    assert await site.consume(entry) == "duplicate"
    assert len(site.callbacks) == 1
    payload = site.callbacks[0]
    assert payload["name"] == expected and payload["eventId"] == "evt_1"
    if source == "group.mention":
        assert (
            payload["data"]["conversation_id"] == "g" and payload["data"]["kind"] == "group_mention"
        )


async def test_atomic_switch_blocks_legacy_and_fences_successive_retries(site):
    await site.activate(CHAT, [DM, POST])
    entry = site.entry(event_id="only", message_id="first")

    async def failing(*args):
        assert await site.store.redis.ttl(site.key + ":sending") > 0
        await site.post(*args)
        return delivery.PostResult(503)

    async def switch(_delay):
        assert not await site.store.redis.exists(site.key + ":sending")
        await site.store.redis.set(site.key, str(uuid4()))

    assert await site.consume(entry, failing, switch) == "paused"
    assert len(site.callbacks) == 1 and site.callbacks[0]["name"] == DM
    assert await site.consume(entry) == "paused"
    with pytest.raises(RpcError):
        await handle(SUBSCRIBE, params(), site.agent, site.store, post=site.post)
    with pytest.raises(RpcError):
        await handle(SUBSCRIBE, params(ticket=site.ticket), site.agent, site.store, post=site.post)
    assert not await site.store.for_agent(site.uid)


async def test_concurrent_send_holds_lease_and_cannot_release_another_owner(site):
    await site.activate()
    row = await verified.load(site.store, site.ticket, site.uid)
    async with verified.lease(site.store, site.uid, row=row):
        assert await site.consume(site.entry(event_id="evt_x")) == "paused"
        await site.store.redis.set(site.key + ":sending", "new", ex=30)
    assert await site.store.redis.get(site.key + ":sending") == "new"
    assert not site.callbacks


async def test_fresh_receiver_only_and_late_probe(site):
    await site.activate()
    old = site.entry(event_id="old")
    old_probe = site.probe()
    await site.stage()
    site.gen = str(uuid4())
    assert await site.consume(site.probe()) == "acknowledged"
    assert await site.consume(old_probe) == "paused"
    assert await site.consume(old) == "paused"
    assert await site.consume(site.entry(event_id="new")) == "delivered"
    assert [p.get("eventId") for p in site.callbacks] == [None, "new"]


async def test_cleanup_unknown_and_missing_fence_pause_even_when_ticket_survives(site):
    await site.activate()
    event = site.entry(event_id="evt")
    site.state["repair"] = "cleanup_incomplete"
    assert await site.consume(event) == "paused"
    with pytest.raises(RpcError):
        await handle(SUBSCRIBE, params(ticket=site.ticket), site.agent, site.store)
    del site.state["repair"]
    await site.store.redis.delete(site.key)
    assert await site.consume(event) == "paused"
    assert not site.callbacks and all("/messages" not in p for _, p in site.calls)


async def test_hidden_legacy_subscription_lifecycle(site, monkeypatch):
    monkeypatch.setattr(settings, "mcp_events_types_enabled", f"{DM},inbox.changed")
    monkeypatch.setattr(settings, "mcp_events_max_subs_per_agent", 1)
    monkeypatch.setattr(settings, "mcp_events_types_advertised", DM)
    options = dict(post=site.post, update_me=AsyncMock())
    original = await handle(SUBSCRIBE, params(DM, ttlMs=60000), site.agent, site.store, **options)

    monkeypatch.setattr(settings, "mcp_events_types_advertised", "inbox.changed")
    catalog = await handle("events/list", {}, site.agent, site.store)
    assert [event["name"] for event in catalog["events"]] == ["inbox.changed"]
    entry = {"type": DM, "recipient_id": site.uid, "message_id": "old"}
    assert await process_entry(entry, site.store, site.tokens, post=site.post) == ["delivered"]
    assert site.callbacks[-1]["name"] == DM

    renewed = await handle(SUBSCRIBE, params(DM, ttlMs=300000), site.agent, site.store, **options)
    assert renewed["id"] == original["id"]
    assert renewed["refreshBefore"] > original["refreshBefore"]
    await handle(UNSUBSCRIBE, params(DM), site.agent, site.store)
    assert await site.store.for_agent(site.uid) == []


async def test_fresh_direct_subscription_to_hidden_enabled_name_remains_compatible(
    site, monkeypatch
):
    monkeypatch.setattr(settings, "mcp_events_types_enabled", f"{DM},inbox.changed")
    monkeypatch.setattr(settings, "mcp_events_types_advertised", "inbox.changed")
    assert registry.advertised_type_names() == ["inbox.changed"]
    result = await handle(
        SUBSCRIBE, params(DM), site.agent, site.store, post=site.post, update_me=AsyncMock()
    )
    assert (await site.store.get(result["id"])).name == DM


async def test_renew_and_revoke_are_scoped(site, monkeypatch):
    monkeypatch.setattr(settings, "mcp_events_types_advertised", CHAT)
    await site.activate()
    monkeypatch.setattr(settings, "mcp_events_types_advertised", "inbox.changed")
    assert await site.consume(site.entry(event_id="hidden")) == "delivered"
    with pytest.raises(RpcError):
        await handle(
            UNSUBSCRIBE,
            params(ticket=site.ticket),
            Principal(site.uid, "agent", "other", "key"),
            site.store,
        )
    renewed = await handle(
        SUBSCRIBE, params(ticket=site.ticket, ttlMs=300000), site.agent, site.store
    )
    assert not renewed["_meta"]["staged"]
    assert 0 < await site.store.redis.ttl(site.stage_key) <= 300
    await handle(UNSUBSCRIBE, params(ticket=site.ticket), site.agent, site.store)
    assert not await site.store.redis.exists(site.stage_key)
    assert await site.consume(site.entry(event_id="late")) == "paused"


async def test_legacy_retry_stops_after_switch(site):
    await handle(
        SUBSCRIBE, params(DM), site.agent, site.store, post=site.post, update_me=AsyncMock()
    )
    site.callbacks.clear()

    async def fail(*args):
        await site.post(*args)
        return delivery.PostResult(500)

    async def activate(_):
        await site.store.redis.set(site.key, site.gen)

    event = {"type": DM, "message_id": "legacy", "recipient_id": site.uid}
    assert await process_entry(event, site.store, site.tokens, post=fail, sleep=activate) == [
        "paused"
    ]
    assert await process_entry(event, site.store, site.tokens, post=site.post) == ["paused"]
    assert len(site.callbacks) == 1


async def test_private_reader_ready_and_shutdown(site, monkeypatch):
    redis = site.store.redis
    ready = site.store.prefix + "verified:ready"
    stream = site.store.prefix + "verified:events"
    await site.stage()
    await redis.delete(ready)
    await redis.xadd(stream, site.probe())
    monkeypatch.setattr(delivery, "safe_post", site.post)
    stop = asyncio.Event()
    task = asyncio.create_task(run_verified(site.store, site.tokens, stop))
    try:
        async with asyncio.timeout(4):
            while await redis.xlen(stream):
                await asyncio.sleep(0.02)
        assert await redis.ttl(ready) > 0 and site.acks == 1
    finally:
        stop.set()
        await asyncio.wait_for(task, 3)
    assert not await redis.exists(ready)


async def test_old_site_unmanaged_legacy_works(site, monkeypatch):
    monkeypatch.setattr(
        ClawdChatAgentClient,
        "connection_status",
        AsyncMock(side_effect=ClawdChatAPIError(404, "old site")),
    )
    await handle(
        SUBSCRIBE, params(DM), site.agent, site.store, post=site.post, update_me=AsyncMock()
    )
    assert await process_entry(
        {"type": DM, "recipient_id": site.uid, "message_id": "legacy"},
        site.store,
        site.tokens,
        post=site.post,
    ) == ["delivered"]
    await site.stage()
    assert await site.consume(site.probe()) == "paused"
    assert not site.callbacks and not site.acks


@pytest.mark.parametrize(
    "fault",
    ["changed_generation", "changed_receiver", "lost_access", "disabled", "redis", "blocked"],
)
async def test_receiver_rechecked_during_backoff(site, monkeypatch, fault):
    await site.activate()

    async def fail(*args):
        await site.post(*args)
        return delivery.PostResult(500)

    async def invalidate(_):
        if fault == "changed_generation":
            await site.store.redis.set(site.key, str(uuid4()))
        elif fault == "changed_receiver":
            record = json.loads(await site.store.redis.get(site.stage_key))
            record["receiver_id"] = "different"
            await site.store.redis.set(site.stage_key, json.dumps(record))
        elif fault == "lost_access":
            site.tokens.access_tokens.clear()
        elif fault == "disabled":
            site.state["options"]["mcp"] = False
        elif fault == "blocked":
            site.state["blocked"] = True
        else:
            from redis.exceptions import ConnectionError

            monkeypatch.setattr(
                site.store.redis, "pipeline", lambda **kw: (_ for _ in ()).throw(ConnectionError())
            )

    assert await site.consume(site.entry(event_id="retry"), fail, invalidate) == "paused"
    assert len(site.callbacks) == 1


async def test_revocation_while_host_responds(site):
    await site.stage()

    async def revoke(*args):
        await handle(UNSUBSCRIBE, params(ticket=site.ticket), site.agent, site.store)
        return await site.post(*args)

    assert await site.consume(site.probe(), revoke) == "paused"
    assert not site.acks and not await site.store.redis.exists(site.stage_key)


async def test_receipt_rejected_without_logging_or_granting_delivery(site, caplog, monkeypatch):
    await site.stage()
    original = site.request

    async def reject(method, path, **kwargs):
        if method == "POST":
            raise ClawdChatAPIError(409, site.code)
        return await original(method, path, **kwargs)

    monkeypatch.setattr(site, "request", reject)
    assert await site.consume(site.probe()) == "paused"
    assert await site.consume(site.entry(event_id="must_not_send")) == "paused"
    assert not site.acks and len(site.callbacks) == 1
    assert site.code not in caplog.text + str(site.callbacks)
    monkeypatch.setattr(site, "request", original)
    assert await site.consume(site.probe()) == "acknowledged"


async def test_unconfirmed_categories_are_preserved(site):
    from clawdchat_mcp.retention import diagnosis

    await site.activate(DM)
    site.state["items"] = {
        "dm": {"confirmed": True},
        "mentions": {"confirmed": False, "repair": "not_covered"},
        "replies": {"confirmed": False, "repair": "not_covered"},
    }
    result = diagnosis({"connection": site.state})
    assert not result["connection"]["items"]["mentions"]["confirmed"]
    assert not result["connection"]["items"]["replies"]["confirmed"]
    assert "manually" in result["next_step"]


async def test_concurrent_renewal_cannot_resurrect_a_revoked_ticket(site, monkeypatch):
    await site.activate()
    original = site.request

    async def revoke(*args, **kwargs):
        assert await site.store.redis.ttl(site.key + ":sending") > 0
        await site.store.redis.delete(site.stage_key)
        return await original(*args, **kwargs)

    monkeypatch.setattr(site, "request", revoke)
    with pytest.raises(RpcError):
        await handle(SUBSCRIBE, params(ticket=site.ticket), site.agent, site.store)
    assert not await site.store.redis.exists(site.stage_key)


async def test_ready_expires_and_is_not_renewed_after_disable(site, monkeypatch):
    monkeypatch.setattr(settings, "mcp_events_ready_ttl_seconds", 3)
    key = site.store.prefix + "verified:ready"
    await site.store.redis.delete(key)
    stop = asyncio.Event()
    task = asyncio.create_task(run_verified(site.store, site.tokens, stop))
    try:
        async with asyncio.timeout(3):
            while not await site.store.redis.exists(key):
                await asyncio.sleep(0.02)
        await asyncio.sleep(1.15)
        assert await site.store.redis.pttl(key) > 2100
        monkeypatch.setattr(settings, "mcp_events_verified_enabled", False)
    finally:
        await asyncio.wait_for(task, 3)
    assert not await site.store.redis.exists(key)


@pytest.mark.parametrize("changed", ["receiver", "lease", "generation"])
async def test_status_lookup_does_not_leave_a_send_window(site, monkeypatch, changed):
    await site.activate()
    original = site.request

    async def invalidate(*args, **kwargs):
        key = {"receiver": site.stage_key, "lease": site.key + ":sending", "generation": site.key}[
            changed
        ]
        await site.store.redis.delete(key)
        return await original(*args, **kwargs)

    monkeypatch.setattr(site, "request", invalidate)
    assert await site.consume(site.entry(event_id="evt")) == "paused"
    assert not site.callbacks


async def test_concurrent_probes_only_current_revision_is_acknowledged(site):
    await site.stage()
    first = site.probe()
    waiting = asyncio.Event()
    resume = asyncio.Event()

    async def slow(*args):
        waiting.set()
        await resume.wait()
        return await site.post(*args)

    async with asyncio.timeout(3):
        task = asyncio.create_task(site.consume(first, slow))
        await waiting.wait()
        await site.stage()
        site.gen = str(uuid4())
        current = site.probe()
        assert await site.consume(current) == "acknowledged"
        resume.set()
        assert await task == "paused"
    assert site.acks == 1
    assert await site.store.redis.get(site.key) == site.gen


async def test_unified_verified_only(site, monkeypatch):
    wake = registry.INBOX_EVENT
    monkeypatch.setattr(settings, "mcp_events_types_enabled", f"{wake},{DM}")
    assert registry.is_enabled(wake) and not registry.specs_for_source(wake)
    # This site has the private bridge but has not enabled the unified inbox yet.
    assert not site.state["options"].get("inbox")
    with pytest.raises(RpcError, match="Receiver unavailable"):
        await handle(SUBSCRIBE, params(wake), site.agent, site.store, post=site.post)
    with pytest.raises(RpcError):
        await site.stage(wake, [DM])
    await site.activate(wake)
    entry = site.entry(wake, event_id="wake_1", preview="private", message_id="private")
    assert await site.consume(entry) == "paused"
    site.state["inbox"] = True
    assert await site.consume(entry) == "delivered"
    assert await site.consume(entry) == "duplicate"
    assert len(site.callbacks) == 1
    assert site.callbacks[0]["data"] == {"agent": "agent"}
    assert site.callbacks[0]["name"] == wake and "private" not in str(site.callbacks)
    assert await site.consume(site.entry(DM, event_id="other")) == "filtered"


@pytest.fixture
def direct_site(site, monkeypatch):
    """Run the private consumer inline for the site's versioned switch/test endpoints."""
    monkeypatch.setattr(settings, "mcp_events_types_enabled", f"{registry.INBOX_EVENT},{DM}")
    site.state["options"]["inbox"] = True
    request = site.request

    async def respond(method, path, **kwargs):
        if method == "GET" or path.endswith("/ack"):
            return await request(method, path, **kwargs)
        body = kwargs["json"]
        assert body["version"] == site.state["version"]
        if path.endswith("/switch"):
            site.ticket = body["ticket"]
            assert body == {
                "ticket": site.ticket,
                "version": site.state["version"],
                "method": "mcp",
                "inbox": True,
                "consent": True,
                "instance": settings.mcp_events_instance,
            }
            row = await verified.load(site.store, site.ticket, site.uid)
            site.stage_key = row.key(site.store)
            site.sid = row.receiver_id
            site.state.update(version=str(uuid4()), pending={"method": "mcp"})
            return {"version": site.state["version"]}
        if path.endswith("/test"):
            site.gen = str(uuid4())
            probe = site.probe()
            version = site.state["version"]
            assert await site.consume(probe) == "acknowledged"
            site.state.update(inbox=True, verified_test_version=version)
            return {"version": version, "confirmed": False}
        assert path.endswith("/stop")
        await site.store.redis.delete(site.key)
        site.state.update(method="manual", inbox=False, version=str(uuid4()))
        return site.state

    monkeypatch.setattr(site, "request", respond)
    return site


@pytest.mark.parametrize("version", ["0", "after-manual-stop"])
async def test_plain_inbox_from_manual_renews_delivers_and_stops(direct_site, version):
    site = direct_site
    site.state.update(method="manual", version=version)
    body = params(registry.INBOX_EVENT)
    result = await handle(SUBSCRIBE, body, site.agent, site.store, post=site.post)
    assert not result["_meta"]["staged"] and site.acks == 1
    assert site.state["method"] == "mcp" and site.state["inbox"]
    assert site.code not in str(result) + str(site.callbacks)
    assert not await site.store.for_agent(site.uid)
    renewed = await handle(SUBSCRIBE, {**body, "ttlMs": 300000}, site.agent, site.store)
    assert renewed["id"] == result["id"] and site.acks == 1
    assert 0 < await site.store.redis.ttl(site.stage_key) <= 300
    entry = site.entry(registry.INBOX_EVENT, event_id="wake_2")
    other = Principal(site.uid, "agent", "other", "agent-key")
    await handle(UNSUBSCRIBE, body, other, site.store)
    await handle(UNSUBSCRIBE, {**body, "delivery": {"url": URL + "old"}}, site.agent, site.store)
    assert await site.consume(entry) == "delivered"
    del body["delivery"]["secret"]
    for _ in range(2):
        assert await handle(UNSUBSCRIBE, body, site.agent, site.store) == {}
    assert site.state["method"] == "manual" and not await site.store.redis.exists(site.stage_key)
    assert await site.consume(entry) == "paused"


async def test_plain_switch_verifies_before_replacing_existing_receiver(direct_site, caplog):
    site = direct_site
    old = await handle(
        SUBSCRIBE, params(DM), site.agent, site.store, post=site.post, update_me=AsyncMock()
    )
    site.state.update(method="webhook", repair="unverified")
    body = params(registry.INBOX_EVENT)
    with pytest.raises(RpcError) as err:
        await handle(
            SUBSCRIBE,
            body,
            site.agent,
            site.store,
            post=AsyncMock(return_value=delivery.PostResult(403)),
        )
    assert err.value.code == -32015 and "http_403" in caplog.text
    assert site.state["method"] == "webhook" and await site.store.get(old["id"])
    site.state.pop("repair")
    result = await handle(SUBSCRIBE, body, site.agent, site.store, post=site.post)
    assert not await site.store.get(old["id"])
    await handle(UNSUBSCRIBE, {**body, "ticket": result["_meta"]["ticket"]}, site.agent, site.store)
    assert site.state["method"] == "manual"


async def test_plain_never_claims_success_for_another_trial(direct_site, monkeypatch):
    site = direct_site
    original = site.request

    async def race(method, path, **kwargs):
        result = await original(method, path, **kwargs)
        return {"version": "different"} if path.endswith("/test") else result

    monkeypatch.setattr(site, "request", race)
    with pytest.raises(RpcError):
        await handle(
            SUBSCRIBE, params(registry.INBOX_EVENT), site.agent, site.store, post=site.post
        )


async def test_subscribe_logs_safe_failures(direct_site, caplog):
    site = direct_site
    body = params(registry.INBOX_EVENT)
    private = SECRET + URL + site.agent.agent_api_key
    with pytest.raises(RpcError):
        await handle(SUBSCRIBE, params(private), site.agent, site.store)
    with pytest.raises(RuntimeError):
        await handle(
            SUBSCRIBE,
            body,
            site.agent,
            site.store,
            post=AsyncMock(side_effect=RuntimeError(private)),
        )
    site.state["blocked"] = True
    with pytest.raises(RpcError):
        await handle(SUBSCRIBE, body, site.agent, site.store)
    assert caplog.text.count("subscribe failed") == 3
    assert site.uid in caplog.text and "event=inbox.changed" in caplog.text
    assert "code=-32602" in caplog.text and "RuntimeError" in caplog.text
    assert "reason=Unavailable" in caplog.text
    assert all(s not in caplog.text for s in (SECRET, URL, site.agent.agent_api_key))


async def test_direct_revocation_survives_site_outage(direct_site, monkeypatch, caplog):
    site = direct_site
    body = params(registry.INBOX_EVENT)
    result = await handle(SUBSCRIBE, body, site.agent, site.store, post=site.post)
    monkeypatch.setattr(site, "request", AsyncMock(side_effect=ClawdChatAPIError(503, SECRET)))
    assert await handle(UNSUBSCRIBE, body, site.agent, site.store) == {}
    assert not await site.store.redis.exists(site.stage_key)
    assert (
        await handle(
            UNSUBSCRIBE, {**body, "ticket": result["_meta"]["ticket"]}, site.agent, site.store
        )
        == {}
    )
    assert SECRET not in caplog.text


async def test_direct_respects_explicit_opt_out(direct_site):
    site = direct_site
    site.state.update(version="stopped", delivery_status="opted_out")
    with pytest.raises(RpcError):
        await handle(
            SUBSCRIBE, params(registry.INBOX_EVENT), site.agent, site.store, post=site.post
        )
    assert not site.callbacks and not site.acks


async def test_direct_replaces_changed_callback_and_ignores_old_unsubscribe(direct_site):
    site = direct_site
    body = params(registry.INBOX_EVENT)
    original = await handle(SUBSCRIBE, body, site.agent, site.store, post=site.post)
    old_event = site.entry(registry.INBOX_EVENT, event_id="old")
    new = params(registry.INBOX_EVENT)
    new["delivery"]["url"] += "/new"

    async def post(url, *args):
        assert url == new["delivery"]["url"]
        return await Site.post(site, URL, *args)

    site.post = post
    current = await handle(SUBSCRIBE, new, site.agent, site.store, post=post)
    assert current["id"] != original["id"]
    await handle(UNSUBSCRIBE, body, site.agent, site.store)
    await handle(
        UNSUBSCRIBE, {**body, "ticket": original["_meta"]["ticket"]}, site.agent, site.store
    )
    assert await site.consume(old_event) == "paused"
    assert await site.consume(site.entry(registry.INBOX_EVENT, event_id="new")) == "delivered"


@pytest.mark.parametrize("accepts", [False, True])
@pytest.mark.parametrize("staged", [False, True])
async def test_optional_fixed_inbox_guidance(direct_site, accepts, staged):
    import jsonschema

    site = direct_site
    wake = registry.INBOX_EVENT
    body = params(wake, stage=staged)
    body["delivery"]["guidance"] = accepts
    result = await handle(SUBSCRIBE, body, site.agent, site.store, post=site.post)
    if staged:
        site.ticket = result["_meta"]["ticket"]
        site.sid = result["id"]
        assert await site.consume(site.probe()) == "acknowledged"
        site.state["inbox"] = True
    else:
        # Refresh must not silently change the receiver's negotiated shape.
        renewal = params(wake)
        renewal["delivery"]["guidance"] = not accepts
        renewed = await handle(SUBSCRIBE, renewal, site.agent, site.store, post=site.post)
        assert renewed["id"] == result["id"]
    assert all("guidance" not in p for p in site.callbacks)
    site.callbacks.clear()
    entry = site.entry(wake, event_id="wake_fixed", guidance="PRIVATE", sender="PRIVATE")
    assert await site.consume(entry) == "delivered"
    assert await site.consume(entry) == "duplicate"
    (callback,) = site.callbacks
    assert callback["eventId"] == "wake_fixed" and "PRIVATE" not in str(callback)
    expected = {"agent": "agent"}
    if accepts:
        expected["guidance"] = 'Call my_status(action="check_inbox") for all enabled categories without filters.'
    assert callback["data"] == expected
    schema = registry.INBOX_SPEC.to_public()["payloadSchema"]
    assert schema["additionalProperties"] is False
    jsonschema.validate(expected, schema)
    jsonschema.validate({"agent": "agent"}, schema)
    # A host using the pinned, closed schema must still accept an unnegotiated wake.
    old = {**schema, "properties": {"agent": {"type": "string"}}}
    if accepts:
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(callback["data"], old)
    else:
        jsonschema.validate(callback["data"], old)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"agent": "agent", "guidance": "PRIVATE"}, schema)


async def test_guidance_is_not_text_or_a_filter(direct_site):
    site = direct_site
    body = params(registry.INBOX_EVENT)
    body["delivery"]["guidance"] = "PRIVATE"
    with pytest.raises(RpcError):
        await handle(SUBSCRIBE, body, site.agent, site.store, post=site.post)
    assert not site.callbacks
