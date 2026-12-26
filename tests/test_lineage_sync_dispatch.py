"""Edgar asks lineage-assets to rebuild qrs/ after events that change a QR row."""

from __future__ import annotations

import pytest

from truesight_dao_client.server import dispatch
from truesight_dao_client.server.jobs import lineage_sync


class _Resp:
    def __init__(self, code):
        self.status_code = code


@pytest.fixture
def no_webhooks(monkeypatch):
    for key in list(__import__("os").environ):
        if key.startswith("DAO_PROTOCOL_WEBHOOK_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(dispatch.webhook_trigger, "trigger", lambda *a, **k: True)
    monkeypatch.setattr(dispatch.inventory_snapshot, "publish", lambda: True)
    monkeypatch.setattr(dispatch, "run_for_event", lambda *a, **k: [])


@pytest.mark.parametrize(
    "tag", ["[SALES EVENT]", "[QR CODE UPDATE EVENT]", "[BATCH QR CODE REQUEST]"]
)
def test_qr_events_request_sync(monkeypatch, no_webhooks, tag):
    calls = []
    monkeypatch.setattr(lineage_sync, "request_sync", lambda: calls.append(1) or True)
    dispatch.dispatch_event(f"{tag}\n- Item: 2024_20261226_1\n--------\n")
    assert calls == [1]


def test_sync_runs_after_the_webhooks(monkeypatch, no_webhooks):
    order = []
    monkeypatch.setenv("DAO_PROTOCOL_WEBHOOK_SALES_PROCESSING", "https://example.test/exec")
    monkeypatch.setattr(dispatch.webhook_trigger, "trigger", lambda url, action: order.append(action))
    monkeypatch.setattr(lineage_sync, "request_sync", lambda: order.append("sync"))
    dispatch.dispatch_event("[SALES EVENT]\n- Item: X\n--------\n")
    assert order[-1] == "sync" and "parseTelegramChatLogs" in order


def test_other_events_do_not_request_sync(monkeypatch, no_webhooks):
    calls = []
    monkeypatch.setattr(lineage_sync, "request_sync", lambda: calls.append(1))
    dispatch.dispatch_event("[INVENTORY MOVEMENT]\n- Item: X\n--------\n")
    assert calls == []


def test_request_sync_posts_repository_dispatch(monkeypatch):
    seen = {}
    monkeypatch.delenv(lineage_sync.MODE_ENV, raising=False)
    monkeypatch.setattr(
        lineage_sync, "get_settings", lambda: type("S", (), {"github_pat": "tok"})()
    )

    def post(url, headers, json, timeout):
        seen.update(url=url, auth=headers["Authorization"], body=json)
        return _Resp(204)

    monkeypatch.setattr(lineage_sync.requests, "post", post)
    assert lineage_sync.request_sync() is True
    assert seen["url"].endswith("/repos/TrueSightDAO/lineage-assets/dispatches")
    assert seen["body"] == {"event_type": "sync-lineage-assets"}
    assert seen["auth"] == "Bearer tok"


def test_request_sync_off_switch(monkeypatch):
    monkeypatch.setenv(lineage_sync.MODE_ENV, "off")
    monkeypatch.setattr(
        lineage_sync.requests, "post", lambda *a, **k: pytest.fail("must not post when off")
    )
    assert lineage_sync.request_sync() is False


def test_request_sync_never_raises(monkeypatch):
    monkeypatch.delenv(lineage_sync.MODE_ENV, raising=False)
    monkeypatch.setattr(
        lineage_sync, "get_settings", lambda: type("S", (), {"github_pat": "tok"})()
    )

    def boom(*a, **k):
        raise lineage_sync.requests.ConnectionError("down")

    monkeypatch.setattr(lineage_sync.requests, "post", boom)
    assert lineage_sync.request_sync() is False
    monkeypatch.setattr(lineage_sync.requests, "post", lambda *a, **k: _Resp(403))
    assert lineage_sync.request_sync() is False
    monkeypatch.setattr(
        lineage_sync, "get_settings", lambda: type("S", (), {"github_pat": ""})()
    )
    assert lineage_sync.request_sync() is False
