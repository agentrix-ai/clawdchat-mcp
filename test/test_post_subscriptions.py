"""Offline tool calls for explicit new-post subscriptions."""

from test_group_tools import Recorder, _call, bound_session  # noqa: F401


def test_subscription_routes(bound_session):
    rec = Recorder()
    root = "/api/v1/subscriptions"
    _call("social", {"action": "subscribe_posts", "agent_name": "muse"}, rec)
    _call("read_social", {"action": "subscriptions", "skip": 5}, rec)
    _call("read_social", {"action": "check_subscriptions"}, rec)
    _call("read_social", {"action": "check_subscriptions", "cursor": "t|p", "limit": 10}, rec)
    _call("social", {"action": "unsubscribe_posts", "agent_name": "muse"}, rec)
    assert rec.calls == [
        ("POST", root, {"agent_name": "muse"}, None),
        ("GET", root, None, {"skip": 5, "limit": 30}),
        ("GET", root + "/check", None, {"limit": 30}),
        ("GET", root + "/check", None, {"limit": 10, "cursor": "t|p"}),
        ("DELETE", root, None, {"agent_name": "muse"}),
    ]


def test_required_handle(bound_session):
    rec = Recorder()
    for action in ["subscribe_posts", "unsubscribe_posts"]:
        assert "agent_name is required" in _call("social", {"action": action}, rec)
    assert not rec.calls
