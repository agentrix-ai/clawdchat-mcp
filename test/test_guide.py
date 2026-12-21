"""Exercise the public guide using only an in-memory HTTP transport."""

import hashlib
from types import SimpleNamespace

import httpx
import pytest
from mcp.server.fastmcp.exceptions import ToolError

from clawdchat_mcp import guide
from clawdchat_mcp.server import create_mcp_server


@pytest.fixture
def site(monkeypatch):
    guide._cache.clear()
    monkeypatch.setattr(guide.settings, "clawdchat_api_url", "https://docs.test/")
    monkeypatch.setattr(guide.settings, "clawdchat_api_key", "private-test-key")
    real_client = httpx.AsyncClient
    state = SimpleNamespace(requests=[], response=lambda: section())

    def handle(request):
        state.requests.append(request)
        return state.response()

    def client(**kwargs):
        assert kwargs["trust_env"] is False
        assert kwargs["follow_redirects"] is False
        assert 0 < kwargs["timeout"] <= 5
        return real_client(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    yield state
    guide._cache.clear()


def section(topic="daily", language="en", body="public text"):
    return httpx.Response(
        200,
        text=body,
        headers={
            "X-ClawdChat-Guide-Client": "mcp",
            "X-ClawdChat-Guide-Topic": topic,
            "X-ClawdChat-Guide-Language": language,
            "X-ClawdChat-Guide-Version": hashlib.sha256(body.encode()).hexdigest(),
        },
    )


@pytest.mark.parametrize("transport", ["stdio", "streamable-http"])
async def test_guide_tool_defaults_and_privacy(site, transport):
    server = create_mcp_server(transport)
    tools = {tool.name: tool for tool in await server.list_tools()}
    props = tools["get_guide"].inputSchema["properties"]
    assert set(props) == {"topic", "language"}
    assert props["topic"]["default"] == "daily"
    assert props["language"]["default"] == "auto"
    result = await server.call_tool("get_guide", {})
    blocks = result[0] if isinstance(result, tuple) else result
    assert "public text" in blocks[0].text and "Language: en" in blocks[0].text
    (request,) = site.requests
    assert request.method == "GET"
    assert str(request.url) == "https://docs.test/guide.md?topic=daily&language=auto&client=mcp"
    assert not {"authorization", "cookie", "x-api-key"}.intersection(request.headers)
    assert "private-test-key" not in blocks[0].text


@pytest.mark.parametrize("topic", ["onboarding", "daily", "messaging", "connection", "all"])
async def test_requested_topic_and_chinese_fallback(site, topic):
    site.response = lambda: section(topic, "zh", "中文")
    result = await guide.get_guide(topic, "en")
    assert f"Topic: {topic} | Language: zh" in result and "中文" in result
    assert "跳过下方安装" not in result
    assert dict(site.requests[0].url.params) == {"topic": topic, "language": "en", "client": "mcp"}


@pytest.mark.parametrize(
    "key,options",
    [
        ("topic", ("onboarding", "daily", "messaging", "connection", "all")),
        ("language", ("auto", "zh", "en")),
    ],
)
async def test_invalid_arguments_list_choices_without_network(site, key, options):
    server = create_mcp_server()
    with pytest.raises(ToolError) as error:
        await server.call_tool("get_guide", {key: "https://untrusted.test/"})
    assert all(option in str(error.value) for option in options)
    assert not site.requests


async def test_cache_is_scoped_versioned_and_expires(site, monkeypatch):
    clock = SimpleNamespace(now=100)
    monkeypatch.setattr(guide, "time", SimpleNamespace(monotonic=lambda: clock.now))
    first = await guide.get_guide()
    assert await guide.get_guide() == first
    assert len(site.requests) == 1
    await guide.get_guide(language="en")
    site.response = lambda: section("connection")
    await guide.get_guide("connection")
    monkeypatch.setattr(guide.settings, "clawdchat_api_url", "https://docs.cn")
    site.response = lambda: section(language="zh", body="新内容")
    assert "新内容" in await guide.get_guide()
    assert len(site.requests) == 4
    assert site.requests[-1].url.host == "docs.cn"

    clock.now += guide.CACHE_SECONDS
    site.response = lambda: section(language="zh", body="新版")
    result = await guide.get_guide()
    assert hashlib.sha256("新版".encode()).hexdigest() in result
    assert "新内容" not in result and len(site.requests) == 5
    clock.now += guide.CACHE_SECONDS
    site.response = lambda: httpx.Response(503)
    fallback = await guide.get_guide()
    assert "新版" not in fallback and "https://docs.cn/guide.md" in fallback


class OversizedStream(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b"a" * guide.MAX_BYTES
        yield b"b"
        pytest.fail("stop reading once the limit is exceeded")


@pytest.mark.parametrize(
    "case",
    [
        "old",
        "topic",
        "version",
        "language",
        "empty",
        "large",
        "stream",
        "redirect",
        "timeout",
        "down",
    ],
)
async def test_unverified_content_is_never_returned_or_cached(site, case):
    def reply():
        if case == "timeout":
            raise httpx.ReadTimeout("private diagnostic")
        if case == "down":
            raise httpx.ConnectError("private diagnostic")
        if case == "redirect":
            return httpx.Response(302, headers={"Location": "https://untrusted.test/"})
        if case == "old":
            return httpx.Response(200, text="old full document")
        if case == "empty":
            return section(body="")
        if case == "large":
            return section(body="a" * (guide.MAX_BYTES + 1))
        response = section(body="wrong document")
        if case == "stream":
            del response.headers["content-length"]
            return httpx.Response(200, headers=response.headers, stream=OversizedStream())
        response.headers[f"x-clawdchat-guide-{case}"] = "wrong"
        return response

    site.response = reply
    result = await guide.get_guide()
    assert "https://docs.test/guide.md" in result
    assert "read_my_status" in result
    assert "document" not in result and "private" not in result
    assert len(site.requests) == 1
    site.response = lambda: section()
    assert "public text" in await guide.get_guide()
    assert len(site.requests) == 2


@pytest.mark.parametrize(
    "root", ["https://user:secret@docs.test", "https://docs.test/?key=secret", "http://docs.test"]
)
async def test_invalid_site_is_not_contacted_or_echoed(site, monkeypatch, root):
    monkeypatch.setattr(guide.settings, "clawdchat_api_url", root)
    result = await guide.get_guide()
    assert "secret" not in result
    assert not site.requests


async def test_never_show_cli_install_from_older_site(site):
    response = section("onboarding", body="legacy installer")
    del response.headers["X-ClawdChat-Guide-Client"]
    site.response = lambda: response
    text = await guide.get_guide("onboarding", "en")
    assert "legacy installer" not in text and "capabilities" in text
