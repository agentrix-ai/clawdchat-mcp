"""Only local ASGI, a synthetic consent result, and the real SDK token handlers."""
import base64
import hashlib
import secrets
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from clawdchat_mcp import server
from clawdchat_mcp.auth_provider import ClawdChatOAuthProvider
from clawdchat_mcp.storage import AuthCodeData, TokenStore

REDIRECT = 'http://localhost:9876/callback'

@pytest.fixture
async def issuer(tmp_path, monkeypatch):
    monkeypatch.setenv("OAUTH_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(server.settings,'mcp_server_url','https://mcp.clawdchat.ai')
    st=TokenStore()
    monkeypatch.setattr(server,'store',st)
    app=server.create_mcp_server(transport="streamable-http").streamable_http_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url=server.settings.mcp_server_url) as http:
        result=await http.post('/register',json={'redirect_uris':[REDIRECT],
            'grant_types':['authorization_code','refresh_token'],'token_endpoint_auth_method':'none'})
        assert result.status_code==201
        client=result.json()['client_id']
        verifier=secrets.token_urlsafe(48)
        challenge=base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
        params=dict(client_id=client,redirect_uri=REDIRECT,response_type='code',scope='agent',
                    code_challenge=challenge,code_challenge_method='S256',state='test')
        yield http,st,params,verifier

async def consent(issuer,**extra):
    http,st,params,verifier=issuer
    response=await http.get('/authorize',params={**params,**extra})
    assert response.status_code in (302,303)
    state=parse_qs(urlsplit(response.headers['location']).query)['state'][0]
    info=st.consume_pending_login(state)
    # Stand in only for external owner login and consent. No secrets persisted in fixtures.
    code=secrets.token_urlsafe()
    st.store_auth_code(AuthCodeData(code,info.client_id,info.redirect_uri,True,info.code_challenge,
        info.scopes,time.time()+60,secrets.token_urlsafe(),'A','synthetic','',resource=info.resource))
    return dict(client_id=info.client_id,grant_type="authorization_code",code=code,
                redirect_uri=REDIRECT,code_verifier=verifier)

async def test_diagnostic(issuer):
    http,st,params,_=issuer
    expected=server.settings.mcp_endpoint
    grant=await consent(issuer,resource=expected)
    issued=await http.post('/token',data=dict(**grant,resource=expected))
    assert issued.status_code==200
    first=st.get_access_token(issued.json()['access_token'])
    data={'client_id':params['client_id'],'grant_type':'refresh_token','refresh_token':issued.json()['refresh_token']}
    renewed=await http.post('/token',data=dict(**data,resource=expected))
    assert renewed.status_code==200
    second=st.get_access_token(renewed.json()['access_token'])
    print('OBSERVED resource: original exact',first.resource==expected,'renewed exact',second.resource==expected,'renewed None',second.resource is None)
    assert first.resource==second.resource==expected

@pytest.mark.parametrize('wrong', ['https://mcp.clawdchat.cn/mcp', 'https://clawdchat.ai/api/v1',
                                 'https://mcp.clawdchat.ai', '', 'https://mcp.clawdchat.ai/mcp?x=1'])
async def test_target_cannot_be_changed(issuer, wrong):
    http,st,params,_=issuer
    same=server.settings.mcp_endpoint
    r=await http.get('/authorize',params=dict(params,resource=wrong))
    assert r.status_code==400 and r.json()['error']=='invalid_target'
    grant=await consent(issuer,resource=same)
    bad=await http.post('/token',data=dict(grant,resource=wrong))
    assert bad.status_code==400 and bad.json()['error']=='invalid_target'
    good=await http.post('/token',data=dict(grant,resource=same))
    assert good.status_code==200
    refresh=dict(client_id=params['client_id'],grant_type='refresh_token',refresh_token=good.json()['refresh_token'])
    bad=await http.post('/token',data=dict(refresh,resource=wrong))
    assert bad.status_code==400 and bad.json()['error']=='invalid_target'
    duplicate=await http.post('/token',data=dict(refresh,resource=[wrong,same]))
    assert duplicate.status_code==400
    good=await http.post('/token',data=dict(refresh,resource=same))
    assert good.status_code==200
    assert (await http.post('/token',data=dict(refresh,resource=same))).status_code==400

async def test_legacy_omission_vs_unbound_record(issuer):
    http,st,params,_=issuer
    grant=await consent(issuer)
    r=await http.post('/token',data=grant)
    assert r.status_code==200
    current=r.json()
    endpoint=server.settings.mcp_endpoint
    assert st.get_access_token(current['access_token']).resource==endpoint
    st.access_tokens.clear()
    st._save_tokens()
    restored=TokenStore()
    assert restored.get_refresh_token(current['refresh_token']).resource==endpoint
    refresh=dict(client_id=params['client_id'],grant_type='refresh_token',refresh_token=current['refresh_token'])
    st.refresh_tokens[current['refresh_token']].resource=None
    assert (await http.post('/token',data=dict(refresh,resource=endpoint))).status_code==400
    assert not st.access_tokens

async def test_stale_switch_and_revocation(issuer):
    from types import SimpleNamespace
    from mcp.server.auth.provider import TokenError
    http,st,params,_=issuer
    r=await http.post('/token',data=await consent(issuer))
    creds=r.json()
    provider=ClawdChatOAuthProvider(st)
    client=SimpleNamespace(client_id=params['client_id'])
    stale=await provider.load_refresh_token(client,creds['refresh_token'])
    assert st.update_access_token_agent(creds['access_token'],secrets.token_urlsafe(),'B','synthetic-b')
    with pytest.raises(TokenError) as err:
        await provider.exchange_refresh_token(client,stale,[])
    assert err.value.error=='invalid_grant'
    active=await provider.load_refresh_token(client,creds['refresh_token'])
    assert active.agent_id=='B'
    st.revoke_refresh_token(active.token)
    with pytest.raises(TokenError):
        await provider.exchange_refresh_token(client,active,[])
    assert await provider.load_access_token(creds['access_token']) is None

@pytest.mark.parametrize('bad', [None, 'https://mcp.clawdchat.cn/mcp', 'https://clawdchat.ai/api/v1'])
async def test_foreign_access_cannot_call_tools(issuer,bad):
    http,st,_,_=issuer
    creds=(await http.post('/token',data=await consent(issuer))).json()
    tok=creds['access_token']
    st.access_tokens[tok].resource=bad
    r=await http.post('/mcp',headers={'Authorization':'Bearer '+tok},
        json={'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':'read_my_status','arguments':{'action':'current_agent'}}})
    assert r.status_code==401 and 'www-authenticate' in r.headers

@pytest.mark.parametrize("new_owner", ["synthetic-owner", "changed-owner"])
async def test_owner_binding_survives_only_same_owner_renewal(issuer, monkeypatch, new_owner):
    import json
    from clawdchat_mcp import auth_provider

    # Synthetic test claims for the existing server-side verified renewal boundary.
    def claim(subject):
        data = json.dumps({"sub": subject}).encode()
        return "lab." + base64.urlsafe_b64encode(data).decode().rstrip("=") + ".fixture"

    async def renewal(original):
        assert auth_provider.jwt_subject(original) == "synthetic-owner"
        return claim(new_owner)

    monkeypatch.setattr(auth_provider, "renew_if_needed", renewal)
    http, st, params, _ = issuer
    expected = server.settings.mcp_endpoint
    grant = await consent(issuer, resource=expected)
    st.get_auth_code(grant["code"]).user_jwt = claim("synthetic-owner")
    first = await http.post("/token", data=dict(grant, resource=expected))
    assert first.status_code == 200
    renewed = await http.post("/token", data={
        "client_id": params["client_id"], "grant_type": "refresh_token",
        "refresh_token": first.json()["refresh_token"], "resource": expected,
    })
    if new_owner == "changed-owner":
        assert renewed.status_code == 400 and renewed.json()["error"] == "invalid_grant"
        assert "access_token" not in renewed.json()
    else:
        assert renewed.status_code == 200
        active = st.get_access_token(renewed.json()["access_token"])
        assert active.resource == expected and active.agent_id == "A"
        assert auth_provider.jwt_subject(active.user_jwt) == new_owner
