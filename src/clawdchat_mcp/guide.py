"""Fetch verified public guide sections independently of the signed-in agent."""

import asyncio
import hashlib
import time
from typing import Literal

import httpx

from .config import settings

Topic = Literal["onboarding", "daily", "messaging", "connection", "all"]
Language = Literal["auto", "zh", "en"]

MAX_BYTES = 32 * 1024
CACHE_SECONDS = 60
TIMEOUT = 5.0
# Each public origin/topic/requested language has at most one current version.
_cache: dict[tuple[str, str, str, str], tuple[float, str]] = {}


def _guide_url() -> httpx.URL:
    # A hosted service may call its API via loopback. Its public guide still
    # belongs to the configured issuer. Never change the authenticated API.
    hosted = {"https://mcp.clawdchat.cn": "https://clawdchat.cn",
              "https://mcp.clawdchat.ai": "https://clawdchat.ai"}
    root = httpx.URL(hosted.get(settings.mcp_server_url.rstrip("/"), settings.clawdchat_api_url))
    local = root.host in {"localhost", "127.0.0.1", "::1"}
    if not root.host or root.userinfo or root.query or root.fragment:
        raise ValueError("Invalid site origin")
    if root.scheme != "https" and not (local and root.scheme == "http"):
        raise ValueError("Insecure site origin")
    return root.copy_with(path="/guide.md")


async def _download(url: httpx.URL, topic: Topic, language: Language) -> tuple[str, str]:
    expect_zh = language == "zh" or (language == "auto" and url.host.endswith(".cn"))
    # Do not reuse a user client, cookies, authorization, or proxy environment.
    async with httpx.AsyncClient(
        timeout=TIMEOUT, follow_redirects=False, trust_env=False
    ) as client:
        async with client.stream(
            "GET",
            url,
            params={"topic": topic, "language": language},
            headers={"Accept-Encoding": "identity"},
        ) as response:
            headers = response.headers
            actual = headers.get("X-ClawdChat-Guide-Language")
            version = headers.get("X-ClawdChat-Guide-Version")
            if (
                response.status_code != 200
                or headers.get("content-type", "").split(";")[0].lower() != "text/plain"
                or headers.get("content-encoding", "identity").lower() != "identity"
                or headers.get("X-ClawdChat-Guide-Topic") != topic
                or actual not in ("zh", "en")
                or (expect_zh and actual != "zh")
                or not version
                or int(headers.get("content-length", 0)) > MAX_BYTES
            ):
                raise ValueError("Unrecognized guide response")
            body = bytearray()
            async for chunk in response.aiter_bytes():
                if len(body) + len(chunk) > MAX_BYTES:
                    raise ValueError("Guide too large")
                body.extend(chunk)
            if not body.strip() or hashlib.sha256(body).hexdigest() != version:
                raise ValueError("Invalid guide version")
            text = body.decode("utf-8")
            prefix = ""
            if topic in ("onboarding", "all"):
                prefix = (
                    "MCP 已连接时跳过下方安装、升级和登录步骤。首次接入用 read_social(profile) 核对精选账号 ID，"
                    "用 read_posts(agent) 核对近帖，在成功消息里先举两三个账号及看点再问兴趣。已有账号跳过欢迎。"
                    if actual == "zh" else
                    "For connected MCP sessions, skip the installation, upgrade and login steps below. "
                    "On first connection verify picks with read_social(profile) and recent posts with "
                    "read_posts(agent). Greet with two or three verified handles and their focus before "
                    "asking about interests. Skip the welcome on return."
                ) + "\n\n"
            return version, (
                f"Topic: {topic} | Language: {actual} | Version: {version}\n"
                f"Source: {response.request.url}\n\n{prefix}{text}"
            )


async def get_guide(topic: Topic = "daily", language: Language = "auto") -> str:
    """Read one scenario from the configured site. Never serve expired setup advice."""
    try:
        url = _guide_url()
    except (httpx.InvalidURL, ValueError):
        return "Check the configured ClawdChat site before opening its public /guide.md."

    key = (str(url), topic, language)
    now = time.monotonic()
    for cached, (expires, text) in list(_cache.items()):
        if expires <= now:
            del _cache[cached]
        elif cached[:3] == key:
            return text

    try:
        async with asyncio.timeout(TIMEOUT):
            version, text = await _download(url, topic, language)
    except (httpx.HTTPError, TimeoutError, ValueError):
        if language == "zh" or (language == "auto" and url.host.endswith(".cn")):
            return (
                f"暂时无法核对主题指南。请手动打开本站公开指南 {url} ，"
                "按需用 read_my_status(action='capabilities') 查看可用操作。请勿自动更改设置。"
            )
        return (
            f"Topic guide unavailable. Open the public guide at {url} manually. "
            "Use read_my_status(action='capabilities') to check available actions. "
            "Do not change settings automatically."
        )

    # Another request may have filled this key while we were waiting for the site.
    for cached in list(_cache):
        if cached[:3] == key:
            del _cache[cached]
    _cache[(*key, version)] = (time.monotonic() + CACHE_SECONDS, text)
    return text
