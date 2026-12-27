"""MCP adapter for the optional shared consumer. Never expose raw leases."""

import hashlib
import json
import re

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from .storage import store

ROOT = "/api/v1/agents/me/inbox"
ALLOWED = {
    "lease_enable": {"version", "consent"},
    "lease_disable": {"version", "consent"},
    "lease_next": {"limit", "scheduled"},
    "lease_done": {"receipt", "event_ids", "release"},
    "lease_renew": {"receipt"},
}


class Options(BaseModel):
    model_config = ConfigDict(extra="forbid")
    limit: StrictInt = Field(default=20, ge=1, le=20)
    scheduled: StrictBool = False
    receipt: str | None = Field(default=None, max_length=1024)
    event_ids: list[str] | None = Field(default=None, min_length=1, max_length=20)
    release: StrictBool = False
    version: str | None = Field(default=None, min_length=1, max_length=36)
    consent: StrictBool = False


def _actor(api):
    return hashlib.sha256((api.base_url + "\x00" + api.api_key).encode()).hexdigest()


def _seal(api, lease):
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", lease):
        raise ValueError("Unexpected lease")
    data = json.dumps(["inbox-lease-v1", _actor(api), lease]).encode()
    return store._fernet.encrypt(data).decode()


def _open(api, receipt):
    if not receipt:
        raise ValueError("Missing receipt")
    tag, actor, lease = json.loads(store._fernet.decrypt(receipt.encode(), ttl=120))
    if tag != "inbox-lease-v1" or actor != _actor(api):
        raise ValueError("Invalid receipt")
    return lease


async def status(api):
    result = await api._request("GET", ROOT + "/consumer")
    if result.get("protocol") != "inbox-lease-v1":
        return {"available": False}
    return {k: result[k] for k in ("available", "enabled", "version", "max_items",
                                   "protocol", "lease_seconds") if k in result}


async def execute(api, action, options):
    """Only send the authenticated action requested. No retry via legacy check."""
    args = options or Options()
    if args.model_fields_set - ALLOWED[action]:
        raise ValueError("Unexpected lease fields")
    op = action.removeprefix("lease_")
    if op in {"enable", "disable"}:
        if not args.version or not args.consent:
            raise ValueError("Owner approval and current version required")
        data = {"version": args.version, "enabled": op == "enable", "consent": True}
        result = await api._request("POST", ROOT + "/consumer", json=data)
        return {"enabled": result["enabled"]}
    if op == "next":
        data = {"limit": args.limit, "scheduled": args.scheduled}
        result = await api._request("POST", ROOT + "/next", json=data)
        if result.get("busy") is True:
            return {"busy": True, "retry_after": result["retry_after"]}
        if result.get("empty") is True:
            return {"empty": True, "items": []}
        return {
            "receipt": _seal(api, result["lease"]),
            "lease_seconds": result["lease_seconds"],
            "items": result["items"],
            "more": result["more"],
        }
    lease = _open(api, args.receipt)
    if op == "renew":
        result = await api._request("POST", ROOT + "/renew", json={"lease": lease})
        if result.get("renewed") is not True:
            raise ValueError("Not renewed")
        return {"renewed": True, "receipt": _seal(api, lease),
                "lease_seconds": result["lease_seconds"]}
    if (not args.event_ids or not all(args.event_ids)
            or len(set(args.event_ids)) != len(args.event_ids)):
        raise ValueError("Expected unique event IDs")
    result = await api._request("POST", ROOT + "/done", json={
        "lease": lease, "event_ids": args.event_ids, "release": args.release,
    })
    if result.get("replayed") is True and result.get("acknowledged") is True:
        return {"acknowledged": True, "replayed": True}
    return {k: result[k] for k in ("acknowledged", "released", "remaining")}
