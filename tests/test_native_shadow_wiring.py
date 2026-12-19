"""[KAN-281 PR 3] The runner writes a shadow entry carrying the plan it computed.

Only ``shadow`` records. ``on`` must write nothing (it appends for real), and
``off`` is not even reached. This is the join between what the native flow
*would* write and what Apps Script *did* write -- see :mod:`parity`.
"""

from __future__ import annotations

import json

import pytest

from truesight_dao_client.server.native import base, runner
from tests.native_fakes import make_spec


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(base, "REGISTRY", {})
    monkeypatch.setattr(runner, "flows_for_tags", lambda text: base.flows_for_tags(text))
    monkeypatch.delenv("DAO_PROTOCOL_NATIVE_MODES", raising=False)
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_LOCK_DIR", str(tmp_path / "locks"))
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_SHADOW_LOG", str(tmp_path / "native_shadow.jsonl"))
    yield tmp_path


def _lines(tmp_path):
    path = tmp_path / "native_shadow.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _register(monkeypatch, spec):
    base.REGISTRY[spec.name] = spec
    monkeypatch.setenv(f"DAO_PROTOCOL_NATIVE_{spec.name.upper()}", "shadow")


def test_shadow_records_the_plan_the_handler_returned(monkeypatch, _isolated):
    spec = make_spec(handler=lambda ctx: {"appends": [["row", 1]]}, dedupe_key=lambda text: "hk-7")
    _register(monkeypatch, spec)

    results = runner.run_for_event("[SALES EVENT] a sale")

    assert [r.status for r in results] == [runner.SHADOWED]
    entries = _lines(_isolated)
    assert len(entries) == 1
    assert entries[0]["flow"] == "sales"
    assert entries[0]["mode"] == "shadow"
    assert entries[0]["status"] == runner.SHADOWED
    assert entries[0]["plan"] == {"appends": [["row", 1]]}
    assert entries[0]["dedupe_key"] == "hk-7"
    assert entries[0]["error"] is None


def test_shadow_masks_pii_in_the_recorded_text(monkeypatch, _isolated):
    spec = make_spec(handler=lambda ctx: {}, dedupe_key=lambda text: "k")
    _register(monkeypatch, spec)

    runner.run_for_event("[SALES EVENT] paid by someone@example.com PIX 123.456.789-09")

    entry = _lines(_isolated)[0]
    assert "someone@example.com" not in entry["text_masked"]
    assert "123.456.789-09" not in entry["text_masked"]
    assert "***@example.com" in entry["text_masked"]


def test_a_flow_without_a_dedupe_key_still_records_with_a_null_key(monkeypatch, _isolated):
    """That is an ``unparifiable`` row in the report -- not a lost entry."""
    spec = make_spec(handler=lambda ctx: {"appends": []}, dedupe_key=None)
    _register(monkeypatch, spec)

    runner.run_for_event("[SALES EVENT] x")

    entries = _lines(_isolated)
    assert len(entries) == 1
    assert entries[0]["dedupe_key"] is None


def test_on_mode_records_nothing(monkeypatch, _isolated):
    """``on`` appends for real -- the shadow log is shadow-only evidence."""
    spec = make_spec(handler=lambda ctx: {"appends": [["a", 1]]}, dedupe_key=lambda text: "k")
    base.REGISTRY[spec.name] = spec
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_SALES", "on")

    results = runner.run_for_event("[SALES EVENT] x")

    assert [r.status for r in results] == [runner.SUCCEEDED]
    assert _lines(_isolated) == []


def test_off_mode_records_nothing(monkeypatch, _isolated):
    spec = make_spec(handler=lambda ctx: {"appends": []}, dedupe_key=lambda text: "k")
    base.REGISTRY[spec.name] = spec  # no env -> off

    results = runner.run_for_event("[SALES EVENT] x")

    assert [r.status for r in results] == [runner.SKIPPED]
    assert _lines(_isolated) == []


def test_a_duplicate_records_no_shadow_entry(monkeypatch, _isolated):
    """Nothing was computed, so there is no plan to compare."""
    spec = make_spec(handler=lambda ctx: {"appends": []}, seen=lambda text: True)
    _register(monkeypatch, spec)

    results = runner.run_for_event("[SALES EVENT] x")

    assert [r.status for r in results] == [runner.DUPLICATE]
    assert _lines(_isolated) == []


def test_a_raising_handler_records_no_plan_but_the_run_is_failed(monkeypatch, _isolated):
    def boom(ctx):
        raise ValueError("handler blew up")

    spec = make_spec(handler=boom, dedupe_key=lambda text: "k")
    _register(monkeypatch, spec)

    results = runner.run_for_event("[SALES EVENT] x")

    assert [r.status for r in results] == [runner.FAILED]
    assert isinstance(results[0].error, ValueError)
    assert _lines(_isolated) == []


def test_an_unwritable_shadow_log_never_fails_the_run(monkeypatch, tmp_path, _isolated):
    """A blocked log path is a warning; the event is not lost."""
    blocker = tmp_path / "blocked"
    blocker.write_text("a file, not a dir", encoding="utf-8")
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_SHADOW_LOG", str(blocker / "nested" / "s.jsonl"))
    spec = make_spec(handler=lambda ctx: {"appends": []}, dedupe_key=lambda text: "k")
    _register(monkeypatch, spec)

    results = runner.run_for_event("[SALES EVENT] x")

    assert [r.status for r in results] == [runner.SHADOWED]
    assert results[0].ok is True


def test_the_shadow_entry_carries_a_utc_timestamp(monkeypatch, _isolated):
    spec = make_spec(handler=lambda ctx: {}, dedupe_key=lambda text: "k")
    _register(monkeypatch, spec)

    runner.run_for_event("[SALES EVENT] x")

    assert _lines(_isolated)[0]["ts"].endswith("+00:00")
