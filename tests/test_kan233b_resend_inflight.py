"""KAN-233 / U1b — a row may have only ONE resend in flight at a time.

`Email Last Sent` (column I) is stamped only AFTER the GAS mailer confirms ok, so a failed
send does not consume the user's 60s retry window (KAN-51). The side effect is a race: between
"cooldown passed" and "stamp written", the row still looks resendable. Two fast clicks on
"check again" — or two concurrent requests — both pass the cooldown check and queue two
emails, silently doubling the cooldown's allowed rate.

These tests hold the send open on a real thread barrier rather than asserting on timing, so
the race window is deterministic instead of hoped-for.
"""

from __future__ import annotations

import threading

import pytest

from truesight_dao_client.server import email_registration as er

REGISTER_TEXT = "[EMAIL REGISTERED EVENT]\n- Email: buyer@example.com\n"

VERIFYING_ROW = {
    "status": "VERIFYING",
    "row": 7,
    "vk": "existing-vk",
    "email": "buyer@example.com",
}


class _BG:
    """Minimal stand-in for fastapi.BackgroundTasks."""

    def __init__(self) -> None:
        self.tasks: list = []

    def add_task(self, fn, *args, **kwargs) -> None:
        self.tasks.append((fn, args, kwargs))

    def run(self) -> None:
        for fn, args, kwargs in self.tasks:
            fn(*args, **kwargs)


@pytest.fixture(autouse=True)
def _clean_slots():
    """No in-flight slot may leak between tests."""
    er._RESEND_INFLIGHT.clear()
    yield
    er._RESEND_INFLIGHT.clear()


def _patch_resendable(monkeypatch, last_sent=None):
    """A VERIFYING row whose cooldown has expired, so a resend is allowed."""
    monkeypatch.setattr(
        er,
        "_extract_field",
        lambda t, label: {"Email": "buyer@example.com"}.get(label),
    )
    monkeypatch.setattr(er, "_pubkey_for_sheet", lambda vr, text: "PUBKEY")
    monkeypatch.setattr(er, "_generation_source_url", lambda text: None)
    monkeypatch.setattr(er.cds, "find_by_public_key", lambda pk: dict(VERIFYING_ROW))
    monkeypatch.setattr(er.cds, "get_email_last_sent", lambda row: last_sent)
    monkeypatch.setattr(er.cds, "update_email_last_sent", lambda row: None)


def test_two_concurrent_resends_send_exactly_one_email(monkeypatch):
    """THE regression test: two racing resends must produce exactly ONE GAS send."""
    _patch_resendable(monkeypatch)

    sends: list = []
    send_entered = threading.Event()
    release_send = threading.Event()

    def _slow_send(email, vk, return_url):
        sends.append(email)
        send_entered.set()
        # Hold the send open until the second request has had its chance to race.
        release_send.wait(timeout=5)
        return {"ok": True}

    monkeypatch.setattr(er, "_trigger_verification_email", _slow_send)

    bg_first = _BG()
    out_first = er.handle_after_successful_verify(
        REGISTER_TEXT, {"success": True}, bg_first
    )
    assert out_first["resent"] is True
    assert out_first["verification_email_queued"] is True
    assert len(bg_first.tasks) == 1

    # First send is now genuinely in flight on another thread.
    worker = threading.Thread(target=bg_first.run, daemon=True)
    worker.start()
    assert send_entered.wait(timeout=5), "first send never started"

    # Second click arrives while the first send is still in flight.
    bg_second = _BG()
    out_second = er.handle_after_successful_verify(
        REGISTER_TEXT, {"success": True}, bg_second
    )

    assert out_second["resent"] is False, (
        "second resend must be refused while one is in flight"
    )
    assert out_second["cooldown"] is True
    assert out_second.get("verification_email_queued") is not True
    assert bg_second.tasks == [], "second resend must queue nothing"
    assert out_second["retry_after_s"] == er._RESEND_COOLDOWN_SECONDS

    release_send.set()
    worker.join(timeout=5)
    assert not worker.is_alive()

    assert sends == ["buyer@example.com"], (
        f"exactly one GAS send expected, got {len(sends)}"
    )


def test_slot_is_released_after_send_so_next_window_works(monkeypatch):
    """The guard must not leak: once the send settles, the next resend is allowed again."""
    _patch_resendable(monkeypatch)
    sends: list = []
    monkeypatch.setattr(
        er,
        "_trigger_verification_email",
        lambda e, v, u: sends.append(e) or {"ok": True},
    )

    bg1 = _BG()
    assert (
        er.handle_after_successful_verify(REGISTER_TEXT, {"success": True}, bg1)[
            "resent"
        ]
        is True
    )
    bg1.run()
    assert sends == ["buyer@example.com"]
    assert er._RESEND_INFLIGHT == set(), "slot must be released after a successful send"

    bg2 = _BG()
    assert (
        er.handle_after_successful_verify(REGISTER_TEXT, {"success": True}, bg2)[
            "resent"
        ]
        is True
    )
    bg2.run()
    assert len(sends) == 2


def test_slot_is_released_when_send_fails(monkeypatch):
    """A failed send must not wedge the row forever — KAN-51 lets the user retry immediately."""
    _patch_resendable(monkeypatch)
    monkeypatch.setattr(
        er,
        "_trigger_verification_email",
        lambda e, v, u: {"ok": False, "error": "GAS down"},
    )
    # Cooldown stamp is only written on success, so the row stays resendable.
    bg = _BG()
    assert (
        er.handle_after_successful_verify(REGISTER_TEXT, {"success": True}, bg)[
            "resent"
        ]
        is True
    )
    bg.run()
    assert er._RESEND_INFLIGHT == set(), "slot must be released after a failed send"

    bg2 = _BG()
    assert (
        er.handle_after_successful_verify(REGISTER_TEXT, {"success": True}, bg2)[
            "resent"
        ]
        is True
    )


def test_slot_is_released_when_send_raises(monkeypatch):
    """An exploding send must still release the slot (finally, not just on the happy path)."""
    _patch_resendable(monkeypatch)

    def _boom(email, vk, return_url):
        raise RuntimeError("GAS exploded")

    monkeypatch.setattr(er, "_trigger_verification_email", _boom)
    bg = _BG()
    assert (
        er.handle_after_successful_verify(REGISTER_TEXT, {"success": True}, bg)[
            "resent"
        ]
        is True
    )
    bg.run()  # logged, not raised
    assert er._RESEND_INFLIGHT == set()


def test_synchronous_resend_path_also_guarded(monkeypatch):
    """With no BackgroundTasks the send is synchronous, and the slot must still be released."""
    _patch_resendable(monkeypatch)
    sends: list = []
    monkeypatch.setattr(
        er,
        "_trigger_verification_email",
        lambda e, v, u: sends.append(e) or {"ok": True},
    )

    out = er.handle_after_successful_verify(REGISTER_TEXT, {"success": True})
    assert out["resent"] is True
    assert out["verification_email_sent"] is True
    assert sends == ["buyer@example.com"]
    assert er._RESEND_INFLIGHT == set()


def test_synchronous_resend_releases_slot_on_error(monkeypatch):
    _patch_resendable(monkeypatch)
    monkeypatch.setattr(
        er,
        "_trigger_verification_email",
        lambda e, v, u: {"ok": False, "error": "nope"},
    )
    out = er.handle_after_successful_verify(REGISTER_TEXT, {"success": True})
    assert out["ok"] is False
    assert er._RESEND_INFLIGHT == set()


def test_cooldown_still_blocks_before_the_slot_is_touched(monkeypatch):
    """KAN-51 no-regression: an in-cooldown request must not even claim the slot."""
    from datetime import datetime, timezone

    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    _patch_resendable(monkeypatch, last_sent=stamp)

    bg = _BG()
    out = er.handle_after_successful_verify(REGISTER_TEXT, {"success": True}, bg)
    assert out["cooldown"] is True
    assert out["resent"] is False
    assert bg.tasks == []
    assert er._RESEND_INFLIGHT == set(), "cooldown rejection must not claim the slot"
