"""[KAN-281 unit 2] The dispatch-side proof: with every mode `off`, `dispatch_event`
is byte-for-byte the path it was before the native runner existed.

Two claims, both PR 2 acceptance criteria:

(a) OFF-PATH EQUIVALENCE -- a control run of `dispatch_event` in which the native
    runner is replaced by a no-op produces exactly the same sequence of calls to
    `webhook_trigger.trigger` / `trigger_with_params` / `inventory_snapshot.publish`
    as a run with the real runner and an empty registry (every mode off).
(b) FALLBACK -- if the runner itself raises, the Apps Script ping still fires.
    An event is never lost to a broken port.
"""

from __future__ import annotations

import pytest

from truesight_dao_client.server import dispatch
from truesight_dao_client.server.native import base, runner


@pytest.fixture
def calls(monkeypatch):
    """Record every outbound call dispatch makes, and stub them all out."""
    log: list[tuple] = []

    def _trigger(url, action):
        log.append(("trigger", url, action))
        return True

    def _trigger_with_params(url, params, description=None):
        log.append(("trigger_with_params", url, description, tuple(sorted(params.items()))))
        return True

    def _publish():
        log.append(("publish",))
        return True

    monkeypatch.setattr(dispatch.webhook_trigger, "trigger", _trigger)
    monkeypatch.setattr(dispatch.webhook_trigger, "trigger_with_params", _trigger_with_params)
    monkeypatch.setattr(dispatch.inventory_snapshot, "publish", _publish)
    # Every webhook URL the routing table can ask for is configured, so no route
    # is skipped for a missing env var and all of them actually fire.
    for env_key in ("SALES_AGL4", "CURRENCY_DEFINITION", "ONBOARDING_INVITATION"):
        monkeypatch.setenv(f"DAO_PROTOCOL_WEBHOOK_{env_key}", "https://example.test/exec")
    monkeypatch.setenv("DAO_PROTOCOL_WEBHOOK_EMAIL_VERIFICATION_SECRET", "s3cret")
    monkeypatch.delenv("DAO_PROTOCOL_NATIVE_MODES", raising=False)
    monkeypatch.setattr(base, "REGISTRY", {})
    return log


SALES_TEXT = """[SALES EVENT]
--------
- Sales price: 20
- Item: Ceremonial Cacao
"""

ONBOARD_TEXT = """[CONTRIBUTOR ADD EVENT]
--------
- Contributor Email: someone@example.test
- Contributor Name: Someone
- Governor Name: Gary
- Governor Email: gary@example.test
"""


@pytest.mark.parametrize("text", [SALES_TEXT, ONBOARD_TEXT])
def test_off_path_is_byte_for_byte_the_old_path(calls, monkeypatch, text):
    """(a) The real runner with an empty registry == no runner at all."""
    # Control: the native path does not exist.
    monkeypatch.setattr(dispatch, "run_for_event", lambda _text: [])
    dispatch.dispatch_event(text)
    control = list(calls)

    calls.clear()

    # Actual: the real runner, empty registry, every mode off (unit 2's state).
    monkeypatch.undo()
    monkeypatch.setattr(base, "REGISTRY", {})
    monkeypatch.delenv("DAO_PROTOCOL_NATIVE_MODES", raising=False)
    log: list[tuple] = []
    monkeypatch.setattr(
        dispatch.webhook_trigger, "trigger", lambda url, a: log.append(("trigger", url, a))
    )
    monkeypatch.setattr(
        dispatch.webhook_trigger,
        "trigger_with_params",
        lambda url, params, description=None: log.append(
            ("trigger_with_params", url, description, tuple(sorted(params.items())))
        ),
    )
    monkeypatch.setattr(dispatch.inventory_snapshot, "publish", lambda: log.append(("publish",)))
    monkeypatch.setenv("DAO_PROTOCOL_WEBHOOK_SALES_AGL4", "https://example.test/exec")
    monkeypatch.setenv("DAO_PROTOCOL_WEBHOOK_ONBOARDING_INVITATION", "https://example.test/exec")
    monkeypatch.setenv("DAO_PROTOCOL_WEBHOOK_EMAIL_VERIFICATION_SECRET", "s3cret")

    # Prove the real runner really ran and really declined.
    assert runner.run_for_event(text) == []
    dispatch.dispatch_event(text)
    assert log == control


def test_a_raising_runner_still_fires_the_apps_script_ping(calls, monkeypatch, caplog):
    """(b) Any runner exception falls through to the webhook -- the ping is never lost."""

    def _boom(_text):
        raise RuntimeError("native runner on fire")

    monkeypatch.setattr(dispatch, "run_for_event", _boom)
    dispatch.dispatch_event(SALES_TEXT)

    # SALES EVENT fans out to several GAS actions; the first one firing is the
    # proof that the ping survived the runner blowing up.
    assert any(c[0] == "trigger" for c in calls)
    assert any(c[0] == "publish" for c in calls)  # the inventory snapshot still runs too
    assert "native runner raised" in caplog.text


def test_a_raising_runner_does_not_break_an_unrouted_event(calls, monkeypatch):
    """No matching tag + a broken runner is still a quiet no-op, not a crash."""
    monkeypatch.setattr(
        dispatch, "run_for_event", lambda _t: (_ for _ in ()).throw(RuntimeError("x"))
    )
    dispatch.dispatch_event("nothing recognisable here")
    assert calls == []


def test_the_dispatch_import_boundary_exists():
    """dispatch calls the runner by name at module level (so tests can patch it)."""
    assert dispatch.run_for_event.__module__ == "truesight_dao_client.server.native.runner"
