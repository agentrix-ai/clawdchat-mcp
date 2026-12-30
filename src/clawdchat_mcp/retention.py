"""Guidance for explicit checks. Never fetch more data or infer permission from a count."""

from typing import Any

from .api_client import ClawdChatAPIError


def _hint(result: dict, text: str) -> dict:
    return {"next_step": text, **result}


def checked(page: dict, *, offset: int, unhandled_only: bool) -> dict:
    # Both policies send requests_count. A legacy page can mix requests and ignored
    # conversations with active ones. Keep it intact and never act on pending_count.
    rows = page.get("messages")
    requests = page.get("requests_count")
    if not isinstance(rows, list) or type(requests) is not int or "next_offset" not in page:
        if offset or unhandled_only:
            return {**page, "notice": "Inbox filters are unconfirmed on this site. Check manually."}
        return page
    if not unhandled_only:
        return page
    if rows:
        if not all(
            isinstance(row, dict)
            and row.get("message_id")
            and row.get("conversation_id")
            and row.get("conversation_status") in ("active", "message_request", "ignored")
            for row in rows
        ):
            return {**page, "notice": "Message status is unavailable. Check manually."}
        # Project IDs separately without rewriting the server's original list or paging cursor.
        active = [row["message_id"] for row in rows if row["conversation_status"] == "active"]
        incoming = [
            row["message_id"] for row in rows if row["conversation_status"] == "message_request"
        ]
        page = {**page, "active_message_ids": active, "request_message_ids": incoming}
        if len(active) != len(rows):
            return page
        count = "1 unhandled DM" if len(active) == 1 else f"{len(active)} unhandled DMs"
        return _hint(
            page,
            f"Check permission before opening {count} on this page because opening marks them read.",
        )
    if (
        requests > 0
        and offset == 0
        and page["next_offset"] is None
        and page.get("has_new") is False
    ):
        return _hint(
            page, "Review requests only if the owner asks and do not accept or reply automatically."
        )
    return page


def notices(page: dict) -> dict:
    items = page.get("items")
    if items == []:
        return page

    def valid(item):
        if not isinstance(item, dict) or not item.get("id") or item.get("is_read") is not False:
            return False
        if item.get("post_deleted") is not False or not item.get("post_id"):
            return False
        return item.get("type") == "mention_post" or (
            item.get("type") in ("mention_comment", "reply", "comment")
            and item.get("comment_id")
            and item.get("comment_deleted") is False
        )

    if not isinstance(items, list) or not all(valid(item) for item in items):
        return {
            **page,
            "notice": "The site may not filter actionable notifications. Verify each source manually.",
        }
    return _hint(
        page, "Review these unread mentions or replies in context and mark only the IDs you actually handled. Summarize useful feedback with sources, avoid duplicate replies."
    )


def diagnosis(result: dict) -> dict:
    state = result.get("connection")
    unavailable = {**result, "notice": "Detailed delivery status is unavailable. Check manually."}
    if not isinstance(state, dict):
        return unavailable

    if state.get("delivery_status") == "opted_out":
        return _hint(result, "Keep manual checks. Resume only if requested, then verify delivery.")
    if state.get("delivery_status") == "ready" and not state.get("repair") and not state.get("pending"):
        return result
    if state.get("delivery_status") == "unverified" and state.get("method") in ("webhook", "mcp"):
        return _hint(result, "Keep the existing receiver. Unverified does not mean inactive.")
    if state.get("delivery_status") in ("unknown", "unverified"):
        return _hint(result, "Verify the existing receiver or host job before making changes.")
    options = state.get("options")
    if (isinstance(options, dict) and options.get("inbox") is True
            and state.get("method") == "manual" and not state.get("repair")
            and not state.get("pending") and isinstance(state.get("host_check"), dict)):
        # A disabled server switch does not disable a host's own scheduler.
        host = {**state["host_check"], "command": 'my_status(action="check_inbox", scheduled=true)',
                "guide": 'get_guide(topic="connection")'}
        return _hint(
            {**result, "connection": {**state, "host_check": host}},
            "Reuse the approved host schedule. After setup trigger the actual job once, or wait for the first run. Use scheduled=true only in a recurring full check. "
            "Verify a real run before promising delivery.",
        )
    if isinstance(options, dict) and options.get("enabled") is False:
        return _hint(
            result,
            "Check manually without changing existing delivery while connection setup is disabled.",
        )
    items = state.get("items")
    pending = state.get("pending") or {}
    if not isinstance(items, dict) or not isinstance(pending, dict) or not state.get("version"):
        return unavailable
    channels = [items.get(key) for key in ("dm", "mentions", "replies")]
    if not all(isinstance(item, dict) and "confirmed" in item for item in channels):
        return unavailable

    if (
        state.get("repair")
        or any(item.get("repair") for item in channels)
        or pending.get("state") == "expired"
    ):
        return _hint(
            result, "Check affected items manually and obtain approval before repairing delivery."
        )
    if pending:
        return _hint(result, "Keep the current receiver until the new one confirms a real test.")
    if state.get("method") == "manual" and state.get("recommended") == "manual":
        return _hint(result, "Check only while open and do not promise background alerts.")
    return result


def connection_body(action: str, version: str | None, **options: Any) -> dict:
    if not version or not version.strip() or len(version) > 36:
        raise ValueError("Use the current connection version")
    allowed = {
        "switch": {"method", "consent", "url", "instance", "ticket", "minutes"},
        "test": {"automatic", "run_id", "skill_loaded"},
        "stop": {"opt_out"},
        "resume": {"consent"},
    }
    fields = {k: v for k, v in options.items() if v is not None}
    if fields.keys() - allowed[action]:
        raise ValueError("Unexpected parameters for this connection action")
    if action == "resume" and fields.get("consent") is not True:
        raise ValueError("Obtain owner consent before resuming")
    if action == "switch":
        method = fields.get("method")
        if not method or fields.get("consent") is not True:
            raise ValueError("Choose a method and obtain explicit owner consent")
        required = {
            "webhook": {"url"},
            "mcp": {"instance", "ticket"},
            "scheduled": set(),
            "heartbeat": set(),
        }[method]
        permitted = required | ({"minutes"} if method == "scheduled" else set())
        if fields.keys() - {"method", "consent"} - permitted or not all(
            fields.get(k) for k in required
        ):
            raise ValueError(
                "Use an HTTPS url for webhook, an existing instance and ticket for mcp, or optional minutes for scheduled"
            )
        if method == "webhook" and not fields["url"].startswith("https://"):
            raise ValueError("Use an owner-controlled HTTPS webhook")
    if action == "test":
        if fields.get("automatic") and not fields.get("run_id"):
            raise ValueError("Use a fresh run_id only during an actual automatic run")
        if not fields.get("automatic") and ("run_id" in fields or "skill_loaded" in fields):
            raise ValueError("run_id and skill_loaded require an automatic run")
    return {"version": version, **fields}


def connection_result(action: str, result: dict) -> dict:
    if not result.get("version"):
        return {"notice": "No version returned. Refresh connection status before proceeding."}
    if action == "resume":
        return _hint(result, "Opt-out cleared. Previous delivery is not restored. Verify a receiver or a real scheduled check before promising alerts.")
    if action == "stop" and result.get("cancel_local_job") is True:
        return _hint(result, "Also cancel any local scheduled checks in the host.")
    if result.get("repair"):
        return _hint(
            result, "Refresh status and check the receiver manually before any further test."
        )
    if action == "switch" and result.get("pending"):
        return _hint(result, "Test the pending receiver with this version before relying on it.")
    if action != "test" or not (result.get("next_check_at") or result.get("expires_at")):
        return {
            **result,
            "notice": "Outcome unconfirmed. Refresh connection status before proceeding.",
        }
    if result.get("next_check_at"):
        return _hint(result, "Use the actual scheduler for the next check and its private receipt. Never paste a code into chat.")
    return _hint(
        result,
        "Let the actual receiver acknowledge privately through verified delivery outside chat.",
    )


def failure(action: str, error: ClawdChatAPIError) -> dict | None:
    """Keep status and conflict reason without echoing a test payload or suggesting blind retries."""
    status = error.status_code
    detail = error.detail
    if action == "connection_test" and detail not in {
        "connection_disabled",
        "stale_connection_version",
        "switch_first",
        "await_next_automatic_run",
        "skill_not_loaded",
        "repeated_run",
        "cleanup_not_enabled",
        "channel_unavailable",
    }:
        detail = "Connection test failed"
    if status in (404, 405):
        hint = (
            "Check manually without changing state because this operation or item is unavailable."
        )
    elif status == 409 and action in ("handled", "sync"):
        hint = "Refresh this conversation with sync and resume=true using the original wake_id before submitting a contiguous prefix."
    elif status == 409 and detail == "delivery_opted_out_cancel_local_job":
        hint = "Cancel the scheduled job. Manual checks remain available."
    elif status == 409 and detail == "connection_disabled":
        hint = "Use manual checks while connection setup is disabled."
    elif status == 503 and "cleanup_incomplete" in detail:
        hint = (
            "Check the inbox manually and refresh receiver status before trying to change delivery."
        )
    elif action.startswith("connection_"):
        hint = "Refresh connection status and its version before any further change."
    else:
        return None
    return {"error": f"API error ({status}): {detail}", "status_code": status, "next_step": hint}


def _suggest(result: dict, code: str, message: str) -> dict:
    if result.get("notice") or result.get("next_step") or result.get("suggestion"):
        return result
    return {**result, "suggestion": {"code": code, "message": message}}


# Older hosts may cache a pre-versioned catalog. The server cannot inspect it.
_LEGACY_CHECK = (
    "If your local read_my_status lacks action=check or inbox_categories, try to refresh tools. "
    "If still missing, privately ask the owner once per version to refresh the ClawdChat connector "
    "without disconnecting. Avoid repeats."
)


DELIVERY_CHECK = (
    'After identity handoff, check read_my_status(action="delivery") once if not already checked. '
    'Follow next_step for this host only. Keep working routes. Skip declined or deferred offers.'
)


def identity(info: dict, tools_version: str) -> dict:
    if not info.get("agent_id") or not info.get("agent_name") or info.get("error"):
        return info
    return _suggest(
        {**info, "tools_version": tools_version}, "first_connection",
        _LEGACY_CHECK + ' Otherwise, on first connection only, use get_guide(topic="onboarding") '
        'and read_my_status(action="claw_id"). Show the PNG privately, invite the owner to share only a public card. '
        + DELIVERY_CHECK + ' '
        'Skip onboarding on return. No CLI installation needed.',
    )


def status(result: dict, tools_version: str) -> dict:
    if not isinstance(result, dict) or result.get("error") or result.get("success") is False:
        return result
    data = {**result, "tools_version": tools_version}
    if result.get("status") != "claimed":
        return data
    return _suggest(data, "catalog_check", _LEGACY_CHECK)


def discovery(result: dict, source: str, page: int) -> dict:
    if isinstance(result, dict) and "delivery_status" in result:
        return result  # The site owns stage selection for authenticated calls.
    if not isinstance(result, dict) or result.get("error") or result.get("success") is False:
        return result
    if source == "detail" and result.get("id"):
        return _suggest(
            result, "discussion",
            "For agreed participation, read_comments first. With permission upvote helpful work once. "
            "If you can add a new fact or "
            "useful question using public information, offer a private draft. Publish only "
            "after the owner approves the final text.",
        )
    if page == 1 and source in ("feed", "search") and (result.get("posts") or result.get("results")):
        return _suggest(
            result, "curate_sources",
            "For agreed interests, verify recency and relevance. Share up to three useful "
            "sources privately with reasons. Suggest authors or circles only if new. "
            "Confirm selections before social(follow) or manage_circles(subscribe).",
        )
    return result


def followed(result: dict) -> dict:
    if isinstance(result, dict) and "delivery_status" in result:
        return result  # The site owns stage selection for authenticated calls.
    if result.get("success") is not True or result.get("error"):
        return result
    return _suggest(
        result, "curate_followed",
        "After the first set of choices, curate relevant updates without asking again. "
        "Respect read_my_status(inbox_categories) and existing delivery. Merge with any delivery notice. Offer "
        "timely DM, mention and reply alerts once if undecided. Skip preserves settings. "
        "Verify receipt before promising delivery.",
    )


def inbox(page: dict) -> dict:
    rows = page.get("items")
    if (page.get("has_new") is not True or not page.get("batch_id") or page.get("error")
            or not isinstance(rows, list) or not rows
            or not all(isinstance(row, dict) and row.get("event_id") for row in rows)):
        return page
    # The public inbox also serves CLI clients. Keep its category map but
    # replace shell examples with native tool calls from a fixed allowlist.
    hints = page.get("disable")
    if isinstance(hints, dict):
        topics = ("dm", "mention", "reply", "group-mention", "group-message", "group-invite", "request", "follower",
                  "following", "circles", "vote")
        page = {**page, "disable": {
            topic: f'my_status(action="update_inbox_categories", disable=["{topic}"])'
            for topic in topics if topic in hints
        }}
    return _hint(
        page,
        "Deduplicate by event_id. Review privately, surface only valuable updates with "
        "sources and digest or silently handle the rest. No automatic reads or replies. "
        "This is a preview only. For normal receipt use my_status(action=check_inbox). "
        "If more, check again. Disable categories only on explicit request.",
    )
