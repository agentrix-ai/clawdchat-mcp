"""Synthetic OAuth session + actual FastMCP tool. Neither site is contacted."""
import asyncio
import base64
import json
from unittest.mock import patch

import httpx
import pytest

from clawdchat_mcp import reviewed_signup as signup
from clawdchat_mcp.config import settings
from clawdchat_mcp.storage import store
from test_account_first import _as, _run_flow, clean_store  # noqa: F401
from test_create_confirm import _backend
from test_p0_auth_confirm import _tool_payload


@pytest.mark.parametrize("case", [
    "approve", "skip", "other-owner", "existing", "cancel", "old-api", "expired",
    "bad-link", "no-review", "wrong-choice", "wrong-alias", "wrong-bio", "wrong-bio-choice", "changed-session", "busy", "lost-response", "old-grant", "redirect", "owner-smuggled", "changed-defaults",
])
def test_owner_device_review(case, clean_store, monkeypatch):
    monkeypatch.setattr(settings, "mcp_reviewed_signup", True)
    origin = "https://clawdchat.cn" if case == "skip" else "https://clawdchat.ai"
    monkeypatch.setattr(settings, "clawdchat_api_url", origin)
    monkeypatch.setattr(signup, "_pending", {})
    backend = _backend(["user-1"])
    submitted = []
    approved = {"name": "proposed", "card_style":"event", "card_avatar":"artist", "visibility": "private", "client_brand": "unknown",
                "card_services": [] if case == "skip" else ["Edit articles"]}
    proposed = {"name": "proposed", "client_brand": "unknown", "card_style": "event",
                "card_avatar": "artist", "visibility": "private",
                "owner_choice": "hide" if case == "skip" else "public_nickname"}
    approved["owner_choice"] = proposed["owner_choice"]
    approved["bio_choice"] = proposed["bio_choice"] = "hide" if case == "skip" else "show"
    if case != "skip":
        approved["description"] = proposed["agent_bio"] = "I edit science articles."
    if case == "wrong-bio":
        approved["description"] = "PrivateBio"
    if case == "wrong-bio-choice":
        approved["bio_choice"] = "skip"
    if case == "skip":
        proposed["service_choice"] = "skip"
    else:
        approved["card_owner"] = proposed["card_owner_display_name"] = "PublicAlias"
        proposed["card_services"] = ["Edit articles"]
    if case == "wrong-choice":
        approved["owner_choice"] = "unknown"
    if case == "wrong-alias":
        approved["card_owner"] = "Reviewed"
    if case == "owner-smuggled":
        approved["card_owner_display_name"] = "Reviewed"
    claims = {"sub": "user-2" if case == "other-owner" else "user-1",
              "typ": "agent_setup", "agent_defaults":True, "ch": "new"}
    if case != "old-api":
        claims["registration_digest"] = "f" * 64
    setup = "demo." + base64.urlsafe_b64encode(json.dumps(claims).encode()).decode() + ".fixture"
    code = "SHRIMP-1234"
    link = origin + "/api/v1/auth/device/verify?code=" + code
    polls = []
    entered, release = asyncio.Event(), asyncio.Event()

    async def site(req):
        assert str(req.url).startswith(origin + "/api/v1/")
        data = json.loads(req.content)
        if req.url.path.endswith("/device/code"):
            assert data == {"mode": "account", "onboarding_version": 2,
                            "suggestions": proposed}
            assert "authorization" not in req.headers
            return httpx.Response(200, json={
                "guidance": {} if case == "no-review" else {"onboarding_version": 2},
                "mode": "account", "device_code": "server-only", "expires_in": 900,
                "user_code": code, "verification_uri_complete":
                    "https://example.invalid" if case == "bad-link" else link,
            })
        if req.url.path.endswith("/device/token"):
            assert data == {"device_code": "server-only"}
            polls.append(True)
            if len(polls) == 1:
                return httpx.Response(428)
            if case == "busy":
                entered.set()
                await release.wait()
            if case == "cancel":
                return httpx.Response(400, text="sensitive-error")
            if case == "redirect":
                return httpx.Response(307, headers={"location": "https://example.invalid"})
            return httpx.Response(200, json={
                "scope": "agent_setup", "access_token": setup,
                "choice": {"type": "agent" if case == "existing" else "new",
                           "registration": approved},
            })
        assert req.url.path == "/api/v1/users/me/agents"
        assert req.headers["authorization"] == "Bearer " + setup
        submitted.append(data)
        if case == "lost-response":
            raise httpx.ReadTimeout("sensitive-error")
        return httpx.Response(200, json={"agent": {"name": "proposed", "card_style":"event", "card_avatar":"artist", "id": "new-id"},
                                         "api_key": "secret-new"})

    async def calls(mcp, client_id, access, consent):
        session = store.get_access_token(access)
        assert session.create_grants == 0
        if case == "old-grant":
            store.change_create_grants(access, 1)

        async def ask(*, changed=False):
            with _as(access, client_id):
                args = dict(proposed, action="create")
                if args["bio_choice"] == "show":
                    args.pop("bio_choice")
                if case == "skip":
                    args.pop("service_choice")
                    args["skip_card_services"] = True
                else:
                    args["card_owner"] = args.pop("card_owner_display_name")
                if changed:
                    args["owner_choice"] = "consented_nickname"
                result = _tool_payload(await mcp.call_tool("switch_agent", args))
            for marker in ("secret-new", setup, "server-only", "sensitive-error",
                           "NeverPrefill", "PrivateBio", "example.invalid", "Reviewed"):
                assert marker not in json.dumps(result)
            return result

        cls = httpx.AsyncClient
        with patch.object(signup.httpx, "AsyncClient",
                          lambda **kw: cls(transport=httpx.MockTransport(site), **kw)):
            with _as(access, client_id):
                base = dict(action="create", name="proposed", client_brand="unknown", card_style="event",
                            card_avatar="artist", skip_card_services=True, bio_choice="skip")
                for bad_bio in ({"bio_choice": None}, {"agent_bio":"Contact"}, {"description":"PrivateBio"},
                                {"bio_choice":None,"agent_bio":"unknown"}, {"bio_choice":None,"agent_bio":"   "},
                                {"bio_choice":None,"agent_bio":"hidden@example.invalid"}):
                    err = await mcp.call_tool("switch_agent", {**base, "owner_choice":"hide", **bad_bio})
                    assert "Error:" in str(err) and "PrivateBio" not in str(err) and not signup._pending
                for bad in ({}, {"owner_choice":"hide","card_owner":"private"},
                            {"owner_choice":"public_nickname"}, {"owner_choice":"unknown","card_owner":"unknown"},
                            {"owner_choice":"unknown","skip_card_services":False}):
                    err = await mcp.call_tool("switch_agent", {**base, **bad})
                    assert "Error:" in str(err) and not signup._pending and not submitted
            first = await ask()
            if case in {"bad-link", "no-review"}:
                assert first["success"] is False and not first.get("confirm_url")
                return
            assert first["confirm_url"] == link and first["needs_owner_confirmation"]
            assert await ask() == first
            assert not submitted
            if case == "changed-defaults":
                assert (await ask(changed=True))["success"] is False
                assert not signup._pending and not signup._active and not submitted
                return
            if case == "expired":
                from dataclasses import replace
                key = next(iter(signup._pending))
                signup._pending[key] = replace(signup._pending[key], expires=0)
            if case == "changed-session":
                store.update_access_token_agent(access, "fixture-key", "different", "other")
            if case == "busy":
                once = asyncio.create_task(ask())
                await asyncio.wait_for(entered.wait(), 3)
                assert not (await ask())["success"]
                release.set()
                final = await once
            else:
                final = await ask()
            if case in {"approve", "skip", "busy", "old-grant"}:
                assert final["success"] and final["agent_name"] == "proposed"
                assert final["agent_bio"] == proposed.get("agent_bio")
                step = final["next_step"]
                assert step.index("PNG") < step.index('read_my_status(action="delivery")')
                assert "owner link" in step and "15s" not in step
                assert store.get_access_token(access).agent_id == "new-id"
            else:
                assert final["success"] is False and not final.get("confirm_url")
            assert not signup._pending and not signup._active

    _run_flow(backend, {"create_new": True}, calls)
    assert backend.created == []
    assert submitted == ([approved] if case in {
        "approve", "skip", "busy", "old-grant", "lost-response"
    } else [])


@pytest.mark.parametrize("cn", [True, False])
def test_consent_describes_preview(cn, monkeypatch):
    from clawdchat_mcp.auth_provider import render_select_agent_html
    monkeypatch.setattr(settings, "mcp_reviewed_signup", True)
    for agents in ([], [{"id": "example", "name": "test"}]):
        page = render_select_agent_html(state="test", agents=agents, is_cn=cn, account_mode=True)
        assert ("建号后" if cn else "finished claw id") in page.lower()
        assert "the AI creates one" not in page and "允许后，AI 会" not in page


@pytest.mark.parametrize("case", ["quota", "unsupported-site", "two-sessions"])
def test_no_cross_session_or_fallback(case, clean_store, monkeypatch):
    monkeypatch.setattr(settings, "mcp_reviewed_signup", True)
    monkeypatch.setattr(signup, "_pending", {})
    origin = "https://clawdchat.ai" if case != "unsupported-site" else "https://example.invalid"
    monkeypatch.setattr(settings, "clawdchat_api_url", origin)
    requests = []

    async def site(request):
        assert request.url.path.endswith("/device/code")
        requests.append(request)
        code = f"CORAL-{1000+len(requests)}"
        return httpx.Response(200, json={
            "guidance": {"onboarding_version": 2},
            "mode": "account", "user_code": code, "device_code": "fixture-" + code,
            "verification_uri_complete": origin + "/api/v1/auth/device/verify?code=" + code,
            "expires_in": 600,
        })

    async def calls(mcp, client_id, access, consent):
        cls = httpx.AsyncClient
        with patch.object(signup.httpx, "AsyncClient",
                          lambda **kw: cls(transport=httpx.MockTransport(site), **kw)), \
             patch("clawdchat_mcp.server.quota_is_full", return_value=case == "quota"), \
             _as(access, client_id):
            reply = _tool_payload(await mcp.call_tool(
                "switch_agent", {"action": "create", "name": "proposed", "owner_choice": "unknown",
                                 "client_brand": "unknown", "card_style": "event", "card_avatar": "scout",
                                 "skip_card_services": True, "bio_choice":"unknown"}))
            if case != "two-sessions":
                assert "confirm_url" not in reply
            else:
                assert reply["confirm_url"].endswith(f"CORAL-{1000+len(requests)}")

    for _ in range(2):
        backend = _backend(["user-1"])
        _run_flow(backend, {"agent_id": "agent-a"}, calls)
        assert backend.created == []
    assert len(requests) == len(signup._pending) == (2 if case == "two-sessions" else 0)
