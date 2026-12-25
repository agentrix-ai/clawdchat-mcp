"""Configuration for ClawdChat MCP Server."""

from typing import Literal, Self

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from clawdchat_mcp.e2e_isolation import assert_isolated_api_url, install_client_guards


def parse_instance_names(raw: str) -> list[str]:
    """Split a comma-separated instance list: strip, drop empties, dedupe (order kept)."""
    seen: set[str] = set()
    out: list[str] = []
    for part in (raw or "").split(","):
        name = part.strip()
        if not name or name in seen:
            continue
        seen.add(name)
        out.append(name)
    return out


class Settings(BaseSettings):
    """MCP Server settings, loaded from environment / .env file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    # ClawdChat API (authentication delegated to ClawdChat as Identity Provider)
    clawdchat_api_url: str = "https://clawdchat.ai"

    # Agent API Key (optional, stdio mode fallback)
    clawdchat_api_key: str = ""

    # MCP Server (HTTP transport only)
    mcp_server_host: str = "127.0.0.1"
    mcp_server_port: int = 8347
    mcp_server_url: str = "http://localhost:8347"

    oauth_storage_backend: Literal["file", "api"] = "file"
    oauth_storage_site: Literal["ai", "cn", ""] = ""
    mcp_oauth_internal_token: SecretStr = SecretStr("")

    @model_validator(mode="after")
    def validate_oauth_storage(self) -> Self:
        if self.oauth_storage_backend == "api":
            if not self.oauth_storage_site:
                raise ValueError("OAUTH_STORAGE_SITE must be ai or cn for API storage")
            if not self.mcp_oauth_internal_token.get_secret_value().strip():
                raise ValueError("MCP_OAUTH_INTERNAL_TOKEN is required for API storage")
        return self

    # Empty keeps OAuth state in the project root.
    oauth_data_dir: str = ""

    # Fernet key (urlsafe base64, 32 bytes) for agent API keys / user JWTs at rest in
    # OAuth storage. Only file mode can generate a new local key.
    mcp_token_encryption_key: str = ""

    # OpenAI Apps / Plugins directory domain-verification challenge token.
    # Served as text/plain at GET /.well-known/openai-apps-challenge
    openai_apps_challenge_token: str = ""

    # MCP Events (ChatGPT webhook push). Default OFF.
    mcp_events_enabled: bool = False
    mcp_events_verified_enabled: bool = False
    mcp_events_ready_ttl_seconds: int = Field(default=45, ge=3)
    mcp_events_sending_ttl_seconds: int = Field(default=30, ge=2)
    mcp_events_verified_dedupe_seconds: int = Field(default=7 * 24 * 3600, ge=1)
    # Fernet key (urlsafe base64, 32 bytes) used to encrypt subscription signing
    # secrets at rest in Redis. Required when events are enabled.
    mcp_events_secret_key: str = ""
    redis_url: str = "redis://localhost:6379/0"
    mcp_events_stream_key: str = "dm:events"
    # One consumer group + Redis key prefix per instance (name is configured, not hardcoded).
    mcp_events_instance: str = "mcp-ai"
    mcp_events_default_ttl_ms: int = 24 * 3600 * 1000
    mcp_events_max_ttl_ms: int = 7 * 24 * 3600 * 1000
    mcp_events_min_ttl_ms: int = 60 * 1000
    # After events/subscribe: same event + other URL is dropped; other OAuth client_id
    # (both nonempty and different) drops that agent's entire old-client set.
    mcp_events_single_active_enabled: bool = True
    # Extra instance names sharing Redis (comma-separated). Empty = this instance only.
    # Example: an instance named mcp-ai sets "mcp-cn"; names are never hardcoded.
    mcp_events_peer_instances: str = ""
    # Optional egress proxy used ONLY by the outbound MCP Events webhook client
    # (callback verification + event delivery). Empty = direct (default).
    # e.g. "socks5h://127.0.0.1:40000" (Cloudflare WARP proxy mode). Never logged.
    mcp_events_webhook_proxy: str = ""
    mcp_events_webhook_proxy_hosts: str = ""  # Empty retains proxy-all deployments.
    # Runtime allowlist for subscriptions and delivery, including older hosts.
    mcp_events_types_enabled: str = (
        "dm.message_received,chat.message_received,following.post_published,post.interaction"
    )
    # Discovery only. An empty list hides all names without stopping delivery.
    mcp_events_types_advertised: str = "inbox.changed"
    # Per-agent cap on this instance. Same-event renew/URL replace is not rejected
    # when two-layer single-active cleanup would keep the net count in range.
    mcp_events_max_subs_per_agent: int = 4
    mcp_events_digest_window_seconds: int = 600
    mcp_events_digest_max_posts: int = 20
    mcp_events_following_max_per_hour: int = 6
    mcp_events_interaction_max_per_minute: int = 10
    mcp_events_fanout_max: int = 5000
    mcp_events_delivery_concurrency: int = 16

    @property
    def mcp_events_peer_instance_names(self) -> list[str]:
        return parse_instance_names(self.mcp_events_peer_instances)

    @property
    def mcp_events_enabled_type_names(self) -> list[str]:
        return parse_instance_names(self.mcp_events_types_enabled)

    @property
    def mcp_events_advertised_type_names(self) -> list[str]:
        return parse_instance_names(self.mcp_events_types_advertised)

    @property
    def mcp_endpoint(self) -> str:
        """Full MCP endpoint URL (resource identifier). Never the site root."""
        base = self.mcp_server_url.rstrip("/")
        if base.endswith("/mcp"):
            return base
        return f"{base}/mcp"


settings = Settings()
assert_isolated_api_url(settings.clawdchat_api_url)
install_client_guards()
