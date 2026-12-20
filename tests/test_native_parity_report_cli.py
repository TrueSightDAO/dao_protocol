"""[KAN-281 PR 3] scripts/native_parity_report.py exit codes.

0 clean / 1 not clean / 2 the log could not be read. The exit code IS the gate,
so it is asserted directly rather than by reading the printed text.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from truesight_dao_client.server.native import parity

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "native_parity_report.py"


@pytest.fixture(scope="module")
def cli():
    spec = importlib.util.spec_from_file_location("native_parity_report", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _entry(**over):
    entry = {
        "ts": "2026-12-01T10:00:00+00:00",
        "flow": "sales",
        "mode": "shadow",
        "status": "shadowed",
        "dedupe_key": "hk-1",
        "text_masked": "x",
        "plan": {"appends": [["a", 1]]},
        "error": None,
    }
    entry.update(over)
    return entry


def _log(path, entries):
    path.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
    return str(path)


def test_a_missing_log_exits_2_and_names_the_path(cli, tmp_path, capsys):
    rc = cli.main(["--flow", "sales", "--log", str(tmp_path / "nope.jsonl")])
    assert rc == 2
    assert "no shadow log at" in capsys.readouterr().err


def test_a_non_iso_since_exits_2(cli, tmp_path, capsys):
    log = _log(tmp_path / "s.jsonl", [_entry()])
    rc = cli.main(["--flow", "sales", "--log", log, "--since", "yesterday"])
    assert rc == 2
    assert "ISO date or datetime" in capsys.readouterr().err


def test_a_clean_report_exits_0(cli, tmp_path, capsys, monkeypatch):
    monkeypatch.setitem(parity.READERS, "sales", lambda e: e["plan"])
    log = _log(tmp_path / "s.jsonl", [_entry()])
    try:
        rc = cli.main(["--flow", "sales", "--log", log])
    finally:
        parity.READERS.pop("sales", None)
    assert rc == 0
    assert "GATE B EVIDENCE: CLEAN" in capsys.readouterr().out


def test_a_mismatch_exits_1(cli, tmp_path, capsys, monkeypatch):
    monkeypatch.setitem(parity.READERS, "sales", lambda e: {"appends": [["a", 2]]})
    log = _log(tmp_path / "s.jsonl", [_entry()])
    try:
        rc = cli.main(["--flow", "sales", "--log", log])
    finally:
        parity.READERS.pop("sales", None)
    assert rc == 1
    out = capsys.readouterr().out
    assert "DIFF" in out
    assert "GATE B EVIDENCE: NOT CLEAN" in out


def test_a_flow_with_no_reader_exits_1(cli, tmp_path, capsys):
    """Not clean -- no evidence. The script must not hand a gate a false green."""
    log = _log(tmp_path / "s.jsonl", [_entry()])
    rc = cli.main(["--flow", "sales", "--log", log])
    assert rc == 1
    assert "unparifiable: 1" in capsys.readouterr().out


def test_the_log_path_defaults_to_the_host_path(cli, tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_SHADOW_LOG", str(tmp_path / "absent.jsonl"))
    rc = cli.main(["--flow", "sales"])
    assert rc == 2


def test_since_is_passed_through(cli, tmp_path, capsys, monkeypatch):
    monkeypatch.setitem(parity.READERS, "sales", lambda e: e["plan"])
    log = _log(
        tmp_path / "s.jsonl",
        [
            _entry(ts="2026-11-01T00:00:00+00:00", dedupe_key="old"),
            _entry(ts="2026-12-01T00:00:00+00:00", dedupe_key="new"),
        ],
    )
    try:
        rc = cli.main(["--flow", "sales", "--log", log, "--since", "2026-12-01"])
    finally:
        parity.READERS.pop("sales", None)
    assert rc == 0
    out = capsys.readouterr().out
    assert "shadowed events: 1" in out
    assert "old" not in out


def test_an_empty_log_exits_1_not_0(cli, tmp_path, capsys, monkeypatch):
    """Zero evidence is not a green light: an empty log must not exit 0."""
    monkeypatch.setitem(parity.READERS, "sales", lambda e: e["plan"])
    log = _log(tmp_path / "s.jsonl", [])
    try:
        rc = cli.main(["--flow", "sales", "--log", log])
    finally:
        parity.READERS.pop("sales", None)
    assert rc == 1
    out = capsys.readouterr().out
    assert "shadowed events: 0" in out
    assert "GATE B EVIDENCE: NOT CLEAN (only 0 matched, need at least 1)" in out


def test_min_events_flag_is_passed_to_compare(cli, tmp_path, capsys, monkeypatch):
    monkeypatch.setitem(parity.READERS, "sales", lambda e: e["plan"])
    log = _log(tmp_path / "s.jsonl", [_entry()])
    try:
        ok = cli.main(["--flow", "sales", "--log", log, "--min-events", "1"])
        capsys.readouterr()
        short = cli.main(["--flow", "sales", "--log", log, "--min-events", "3"])
    finally:
        parity.READERS.pop("sales", None)
    assert ok == 0
    assert short == 1
    out = capsys.readouterr().out
    assert "matched needed for clean: 3" in out
    assert "only 1 matched, need at least 3" in out


def test_a_mismatch_detail_never_carries_the_raw_reader_value(cli, tmp_path, capsys, monkeypatch):
    monkeypatch.setitem(parity.READERS, "sales", lambda e: {"appends": [["alice@x.com", 9]]})
    log = _log(tmp_path / "s.jsonl", [_entry(plan={"appends": [["alice@x.com", 1]]})])
    try:
        rc = cli.main(["--flow", "sales", "--log", log])
    finally:
        parity.READERS.pop("sales", None)
    out = capsys.readouterr().out
    assert rc == 1
    assert "alice@x.com" not in out
