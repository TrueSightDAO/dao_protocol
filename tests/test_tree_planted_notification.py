"""The owner + guardian "your tree has been planted" emails (tree link)."""

from __future__ import annotations

import pytest

from truesight_dao_client.server.services import tree_planted_notification as tm

P = tm.Planting(
    qr_code="2025_X 1",
    planting_date="20260908",
    latitude="-3.38",
    longitude="-51.85",
    photo_url="https://img/t.jpg",
)


class Settings:
    def __init__(self, token="", sender="TrueSight DAO <admin+edgar@truesight.me>"):
        self.gmail_token_json = token
        self.gmail_timeout_s = 5
        self.tree_notification_from = sender


@pytest.fixture
def sent(monkeypatch, tmp_path):
    token = tmp_path / "t.json"
    token.write_text("{}")
    box: dict = {"msgs": [], "settings": Settings(str(token))}
    monkeypatch.setattr(tm, "get_settings", lambda: box["settings"])
    monkeypatch.setattr(
        tm.order_notification, "_gmail_send", lambda msg, path, t: box["msgs"].append(msg)
    )
    return box


def test_record_url_escapes_the_id():
    assert tm.record_url("a b/c") == "https://truesight.me/qr/?id=a%20b%2Fc"


def test_owner_message_matches_the_apps_script_shape():
    subject, body = tm.owner_message(P)
    assert subject == "Your Sunmint tree (2025_X 1) has been planted"
    assert "QR code 2025_X 1) has been planted" in body
    assert "Planting date: 20260908" in body and "Location: -3.38, -51.85" in body
    assert "Photo: https://img/t.jpg" in body
    assert "https://truesight.me/qr/?id=2025_X%201" in body
    assert "Amazon and the Atlantic Forest" in body


def test_messages_omit_missing_details():
    bare = tm.Planting(qr_code="Q")
    _, body = tm.owner_message(bare)
    assert "Planting date: N/A" in body and "Location" not in body and "Photo" not in body
    _, gbody = tm.guardian_message(bare, "  ")
    assert gbody.startswith("Hello,")


def test_guardian_message_greets_by_name():
    subject, body = tm.guardian_message(P, " Kit Guardian ")
    assert subject == "You are now the guardian of a tree planted in Brazil"
    assert body.startswith("Dear Kit Guardian,")
    assert "tree guardian (QR code 2025_X 1)" in body
    assert "Certificate of Tree Guardianship" in body


def test_notify_sends_owner_and_guardian_separately(sent):
    out = tm.notify(P, " owner@example.com ", "kit@example.com", "Kit")
    assert out == {"owner": "sent", "guardian": "sent"}
    to = [m["To"] for m in sent["msgs"]]
    assert to == ["owner@example.com", "kit@example.com"]
    for m in sent["msgs"]:  # neither email names the other person's address
        other = "kit@example.com" if m["To"] == "owner@example.com" else "owner@example.com"
        assert other not in m.as_string()
        assert m["From"] == "TrueSight DAO <admin+edgar@truesight.me>"


def test_notify_guardian_only(sent):
    assert tm.notify(P, "", "kit@example.com", "Kit") == {"owner": "none", "guardian": "sent"}
    assert sent["msgs"][0]["Subject"].startswith("You are now the guardian")


def test_notify_same_inbox_sends_once(sent):
    out = tm.notify(P, "Same@example.com", "same@example.com", "Kit")
    assert out == {"owner": "sent", "guardian": "sent"} and len(sent["msgs"]) == 1


def test_notify_nobody(sent):
    assert tm.notify(P, "", "", "") == {"owner": "none", "guardian": "none"}
    assert sent["msgs"] == []


def test_blank_sender_falls_back_to_default(sent):
    sent["settings"].tree_notification_from = " "
    tm.notify(P, "owner@example.com", "", "")
    assert sent["msgs"][0]["From"] == tm.DEFAULT_FROM


def test_missing_token_skips(monkeypatch):
    monkeypatch.setattr(tm, "get_settings", lambda: Settings(""))
    assert tm.notify(P, "owner@example.com", "", "") == {"owner": "error", "guardian": "none"}
    monkeypatch.setattr(tm, "get_settings", lambda: Settings("/nonexistent/token.json"))
    assert tm._send("owner@example.com", "s", "b") is False


def test_send_failure_is_reported_not_raised(sent, monkeypatch):
    def boom(msg, path, t):
        raise RuntimeError("gmail down")

    monkeypatch.setattr(tm.order_notification, "_gmail_send", boom)
    assert tm.notify(P, "owner@example.com", "kit@example.com", "K") == {
        "owner": "error",
        "guardian": "error",
    }
