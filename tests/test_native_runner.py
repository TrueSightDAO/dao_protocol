"""[KAN-281 unit 2] The native runner: mode resolution, and every outcome arm.

With every mode `off` the runner must decline to do anything; when a flow is
armed, a failure must be reported and swallowed so the Apps Script ping still
fires (see test_native_dispatch_off.py for the dispatch-side proof).
"""

from __future__ import annotations

import sys
import types

import pytest

from truesight_dao_client.server.native import base, runner
from tests.native_fakes import RecordingHandler, RecordingProbe, make_spec


@pytest.fixture(autouse=True)
def _clean_registry(monkeypatch, tmp_path):
    """No flow is registered by default, and no test may leak one.

    The shadow log is pointed at ``tmp_path`` so a ``shadow`` run never reaches
    for ``/var/log/dao_protocol`` -- a host path the test box cannot write.
    """
    monkeypatch.setattr(base, "REGISTRY", {})
    monkeypatch.setattr(runner, "flows_for_tags", lambda text: base.flows_for_tags(text))
    monkeypatch.delenv("DAO_PROTOCOL_NATIVE_MODES", raising=False)
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_LOCK_DIR", "/tmp/kan281_native_locks")
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_SHADOW_LOG", str(tmp_path / "native_shadow.jsonl"))
    yield


# --- the default: nothing is armed ----------------------------------------


def test_registry_is_empty_in_unit_2():
    """Unit 2 registers no flows -- that is what makes every mode off safe."""
    assert base.REGISTRY == {}


def test_empty_registry_runs_nothing():
    assert runner.run_for_event("[SALES EVENT] anything") == []


def test_blank_text_is_tolerated():
    assert runner.run_for_event(None) == []  # type: ignore[arg-type]


# --- resolve_mode ---------------------------------------------------------


def test_mode_defaults_to_off(monkeypatch):
    assert runner.resolve_mode("sales") == "off"


def test_per_flow_env_key(monkeypatch):
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_SALES", "on")
    assert runner.resolve_mode("sales") == "on"


def test_bulk_modes_map(monkeypatch):
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_MODES", "sales=shadow, inventory=on")
    assert runner.resolve_mode("sales") == "shadow"
    assert runner.resolve_mode("inventory") == "on"


def test_per_flow_key_beats_the_bulk_map(monkeypatch):
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_MODES", "sales=on")
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_SALES", "shadow")
    assert runner.resolve_mode("sales") == "shadow"


def test_bulk_map_ignores_malformed_chunks(monkeypatch):
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_MODES", "garbage,,=on,sales=,  ,sales=shadow")
    assert runner._bulk_modes() == {"sales": "shadow"}


def test_unknown_mode_fails_closed(monkeypatch, caplog):
    """A typo must never arm a flow -- anything unrecognised is off."""
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_SALES", "enabled")
    assert runner.resolve_mode("sales") == "off"
    assert "ignoring unknown mode" in caplog.text


# --- register / flows_for_tags -------------------------------------------


def test_register_then_route_by_tag():
    spec = base.register(make_spec("sales", handler=RecordingHandler()))
    assert base.flows_for_tags("[SALES EVENT] x") == [spec]
    assert base.flows_for_tags("[PAYOUT EVENT] x") == []


def test_register_rejects_a_duplicate_name(monkeypatch):
    spec = make_spec("sales")
    monkeypatch.setitem(base.REGISTRY, "sales", spec)
    with pytest.raises(ValueError, match="already registered"):
        base.register(spec)


# --- run_for_event outcomes ----------------------------------------------


def test_off_flow_is_skipped_and_its_handler_never_called():
    handler = RecordingHandler()
    base.register(make_spec("sales", handler=handler))
    results = runner.run_for_event("[SALES EVENT] x")
    assert [(r.flow, r.mode, r.status) for r in results] == [("sales", "off", "skipped")]
    assert handler.calls == []


def test_shadow_mode_dry_runs_the_handler(monkeypatch):
    handler = RecordingHandler()
    base.register(make_spec("sales", handler=handler))
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_SALES", "shadow")
    results = runner.run_for_event("[SALES EVENT] x")
    assert results[0].status == "shadowed"
    assert handler.calls[0].dry_run is True


def test_on_mode_appends_for_real(monkeypatch):
    handler = RecordingHandler()
    base.register(make_spec("sales", handler=handler))
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_SALES", "on")
    results = runner.run_for_event("[SALES EVENT] x")
    assert results[0].status == "succeeded"
    assert handler.calls[0].dry_run is False
    assert results[0].ok is True


def test_handler_without_an_implementation_fails_rather_than_looking_ok(monkeypatch):
    base.register(make_spec("sales", handler=None))
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_SALES", "on")
    results = runner.run_for_event("[SALES EVENT] x")
    assert results[0].status == "failed"
    assert isinstance(results[0].error, RuntimeError)
    assert results[0].ok is False


def test_dedupe_probe_short_circuits_before_the_lock(monkeypatch):
    handler = RecordingHandler()
    probe = RecordingProbe(True)
    base.register(make_spec("sales", handler=handler, seen=probe))
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_SALES", "on")
    results = runner.run_for_event("[SALES EVENT] x")
    assert results[0].status == "duplicate"
    assert handler.calls == []
    assert probe.calls == 1


def test_dedupe_probe_is_rechecked_inside_the_lock(monkeypatch):
    """Outside-lock miss, inside-lock hit: another worker appended meanwhile."""
    handler = RecordingHandler()
    probe = RecordingProbe(False, True)
    base.register(make_spec("sales", handler=handler, seen=probe))
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_SALES", "on")
    results = runner.run_for_event("[SALES EVENT] x")
    assert results[0].status == "duplicate"
    assert probe.calls == 2
    assert handler.calls == []


def test_a_raising_handler_is_contained(monkeypatch):
    handler = RecordingHandler(exc=ValueError("boom"))
    base.register(make_spec("sales", handler=handler))
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_SALES", "on")
    results = runner.run_for_event("[SALES EVENT] x")
    assert results[0].status == "failed"
    assert isinstance(results[0].error, ValueError)


def test_a_registry_error_is_contained(monkeypatch):
    def _boom(text):
        raise RuntimeError("registry on fire")

    monkeypatch.setattr(runner, "flows_for_tags", _boom)
    assert runner.run_for_event("[SALES EVENT] x") == []


def test_a_failing_flow_does_not_stop_a_later_one(monkeypatch):
    base.register(make_spec("bad", handler=RecordingHandler(exc=ValueError("boom"))))
    good = RecordingHandler()
    base.register(make_spec("good", handler=good))
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_MODES", "bad=on,good=on")
    results = runner.run_for_event("[SALES EVENT] x")
    assert [(r.flow, r.status) for r in results] == [("bad", "failed"), ("good", "succeeded")]
    assert len(good.calls) == 1


# --- Bugsnag reporting ----------------------------------------------------


def test_report_is_a_no_op_without_a_key(monkeypatch, caplog):
    runner._report(ValueError("boom"), "sales")
    assert "falling back to the Apps Script ping" in caplog.text


def test_report_notifies_bugsnag_when_a_key_is_set(monkeypatch):
    sent: list[object] = []
    fake = types.ModuleType("bugsnag")
    fake.notify = sent.append  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "bugsnag", fake)

    settings = types.SimpleNamespace(bugsnag_api_key="key-123")
    monkeypatch.setattr(runner, "get_settings", lambda: settings)

    exc = ValueError("boom")
    runner._report(exc, "sales")
    assert sent == [exc]


# --- locks: the two arms the coverage gate flagged -------------------------


def test_lock_dir_falls_back_to_a_tmp_subdir(monkeypatch):
    """No DAO_PROTOCOL_NATIVE_LOCK_DIR -> a tmp subdir, not a crash at import."""
    from truesight_dao_client.server.native import locks

    monkeypatch.delenv("DAO_PROTOCOL_NATIVE_LOCK_DIR", raising=False)
    assert locks.lock_dir().name == "dao_protocol_native"


def test_a_contended_lock_can_fail_fast_instead_of_blocking(tmp_path):
    """blocking=False raises BlockingIOError when another holder has the lock."""
    import fcntl

    from truesight_dao_client.server.native import locks

    held = open(tmp_path / "sheet-1.lock", "a+")
    try:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            with locks.spreadsheet_lock("sheet-1", blocking=False, directory=tmp_path):
                pass  # pragma: no cover - the lock is never acquired
    finally:
        fcntl.flock(held.fileno(), fcntl.LOCK_UN)
        held.close()
