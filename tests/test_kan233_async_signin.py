"""KAN-233 — email sign-in must not block on Google Apps Script.

The route hands FastAPI BackgroundTasks to email_registration, so the
verification response returns as soon as consume_verification() activates the
row, and the register response returns as soon as the pending row is appended.
Both GAS round-trips (refresh_dao_members_cache: up to 3x60s;
sendEmailVerification: GET 20s + POST 20s) move off the request thread.
"""

from __future__ import annotations

from truesight_dao_client.server import email_registration as er


class _BG:
    """Minimal stand-in for fastapi.BackgroundTasks."""

    def __init__(self) -> None:
        self.tasks: list = []

    def add_task(self, fn, *args, **kwargs) -> None:
        self.tasks.append((fn, args, kwargs))

    def run(self) -> None:
        for fn, args, kwargs in self.tasks:
            fn(*args, **kwargs)


VERIFICATION_TEXT = (
    "[EMAIL VERIFICATION EVENT]\n"
    "- Email: buyer@example.com\n"
    "- Verification Key: abc123\n"
)


def _patch_verify(monkeypatch, outcome="activated"):
    monkeypatch.setattr(
        er,
        "_extract_field",
        lambda t, label: {
            "Email": "buyer@example.com",
            "Verification Key": "abc123",
        }.get(label),
    )
    monkeypatch.setattr(er, "_pubkey_for_sheet", lambda vr, text: "PUBKEY")
    monkeypatch.setattr(er.cds, "normalize_verification_key", lambda k: k)
    monkeypatch.setattr(
        er.cds, "consume_verification", lambda pk, vk, email: {"outcome": outcome}
    )


def test_verify_activation_queues_cache_refresh_and_does_not_call_gas(monkeypatch):
    _patch_verify(monkeypatch)
    called = []
    monkeypatch.setattr(
        er,
        "_trigger_dao_members_cache_refresh",
        lambda: called.append(1) or {"ok": True},
    )

    bg = _BG()
    out = er.handle_after_successful_verify(VERIFICATION_TEXT, {"success": True}, bg)

    assert out["ok"] is True
    assert out["activated"] is True
    assert out["cache_refresh"] == "queued"
    assert called == [], "GAS cache refresh must NOT run on the request thread"
    assert len(bg.tasks) == 1

    bg.run()
    assert called == [1], "queued task must still perform the refresh"


def test_verify_activation_without_background_keeps_synchronous_behaviour(monkeypatch):
    _patch_verify(monkeypatch)
    monkeypatch.setattr(er, "_trigger_dao_members_cache_refresh", lambda: {"ok": True})

    out = er.handle_after_successful_verify(VERIFICATION_TEXT, {"success": True})

    assert out["cache_refresh"] is True


def test_cache_refresh_failure_never_fails_activation(monkeypatch):
    _patch_verify(monkeypatch)
    monkeypatch.setattr(
        er, "_trigger_dao_members_cache_refresh", lambda: {"ok": False, "error": "boom"}
    )

    out = er.handle_after_successful_verify(VERIFICATION_TEXT, {"success": True}, _BG())

    assert out["ok"] is True and out["activated"] is True


def test_verify_background_task_survives_gas_exception(monkeypatch):
    _patch_verify(monkeypatch)

    def boom():
        raise RuntimeError("GAS exploded")

    monkeypatch.setattr(er, "_trigger_dao_members_cache_refresh", boom)
    bg = _BG()
    out = er.handle_after_successful_verify(VERIFICATION_TEXT, {"success": True}, bg)

    assert out["ok"] is True
    bg.run()  # must swallow the exception, not crash the worker


REGISTER_TEXT = "[EMAIL REGISTERED EVENT]\n- Email: buyer@example.com\n"


def _patch_register(monkeypatch, existing=None):
    monkeypatch.setattr(
        er,
        "_extract_field",
        lambda t, label: {
            "Email": "buyer@example.com",
        }.get(label),
    )
    monkeypatch.setattr(er, "_pubkey_for_sheet", lambda vr, text: "PUBKEY")
    monkeypatch.setattr(er, "_generation_source_url", lambda text: None)
    monkeypatch.setattr(er.cds, "find_by_public_key", lambda pk: existing)
    monkeypatch.setattr(er.cds, "append_pending_row", lambda e, p, v: True)


def test_register_queues_verification_email_and_returns_fast(monkeypatch):
    _patch_register(monkeypatch)
    sent = []
    monkeypatch.setattr(
        er,
        "_trigger_verification_email",
        lambda e, v, u: sent.append(e) or {"ok": True},
    )

    bg = _BG()
    out = er.handle_after_successful_verify(REGISTER_TEXT, {"success": True}, bg)

    assert out["ok"] is True
    assert out["verification_email_queued"] is True
    assert sent == [], "GAS email must NOT be sent on the request thread"
    assert len(bg.tasks) == 1


def test_register_email_failure_does_not_500(monkeypatch):
    _patch_register(monkeypatch)
    monkeypatch.setattr(
        er,
        "_trigger_verification_email",
        lambda e, v, u: {"ok": False, "error": "GAS down"},
    )

    bg = _BG()
    out = er.handle_after_successful_verify(REGISTER_TEXT, {"success": True}, bg)
    assert out["ok"] is True

    bg.run()  # logs loudly, does not raise


def test_resend_cooldown_still_blocks(monkeypatch):
    """KAN-51 must not regress: an in-cooldown resend sends nothing, queues nothing."""
    _patch_register(
        monkeypatch,
        existing={
            "status": "VERIFYING",
            "row": 7,
            "vk": "existing-vk",
            "email": "buyer@example.com",
        },
    )
    # The sheet stores "%Y-%m-%d %H:%M:%S" (see _parse_timestamp); a fresh stamp
    # is inside the 60s window so the resend must be suppressed.
    from datetime import datetime, timezone

    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    monkeypatch.setattr(er.cds, "get_email_last_sent", lambda row: stamp)

    bg = _BG()
    out = er.handle_after_successful_verify(REGISTER_TEXT, {"success": True}, bg)

    assert out["cooldown"] is True
    assert out["resent"] is False
    assert bg.tasks == []


def test_active_key_skips_without_email(monkeypatch):
    _patch_register(
        monkeypatch,
        existing={
            "status": "ACTIVE",
            "row": 3,
            "vk": "v",
            "email": "buyer@example.com",
        },
    )
    bg = _BG()
    out = er.handle_after_successful_verify(REGISTER_TEXT, {"success": True}, bg)

    assert out["skipped"] is True
    assert bg.tasks == []


def test_not_applicable_for_other_events():
    assert er.handle_after_successful_verify("[SALES EVENT]", {"success": True}) == {
        "applicable": False
    }


def test_unsigned_submission_is_ignored():
    assert er.handle_after_successful_verify(VERIFICATION_TEXT, {"success": False}) == {
        "applicable": False
    }
