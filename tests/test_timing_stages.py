"""KAN-233: app-level logging config + per-stage timing marks.

Kept self-contained so a collection error elsewhere cannot hide these results.
"""

from __future__ import annotations

import logging
import time

from truesight_dao_client.server import email_registration as er
from truesight_dao_client.server.main import _configure_logging


def _capture_records():
    """Attach a capturing handler to the app logger (it has propagate=False, so root
    handlers / caplog would never see these records)."""
    records: list[logging.LogRecord] = []

    class _H(logging.Handler):
        def emit(self, record):
            records.append(record)

    h = _H()
    lg = logging.getLogger("dao_protocol")
    lg.addHandler(h)
    return records, h, lg


def test_app_logger_level_is_info_and_a_root_handler_exists():
    """The exact regression: ROOT had no handler, so app INFO hit logging.lastResort
    (WARNING floor) and was discarded -- no timing line ever reached journald."""
    _configure_logging()

    app_logger = logging.getLogger("dao_protocol")
    assert app_logger.level == logging.INFO
    # propagation stays ON: caplog and uvicorn's root handler both rely on it.
    assert app_logger.propagate is True
    assert logging.getLogger().handlers, "no ROOT handler -> app INFO would be dropped"


def test_records_actually_survive_to_a_root_handler():
    """Proof the INFO record is not swallowed at the reported level."""
    _configure_logging()
    seen: list[logging.LogRecord] = []

    class _H(logging.Handler):
        def emit(self, record):
            seen.append(record)

    h = _H()
    root = logging.getLogger()
    root.addHandler(h)
    try:
        er.logger.info("kan233 visibility probe")
    finally:
        root.removeHandler(h)

    assert any("kan233 visibility probe" in r.getMessage() for r in seen)


def test_configure_logging_is_idempotent():
    _configure_logging()
    n = len(logging.getLogger("dao_protocol").handlers)
    _configure_logging()
    _configure_logging()
    assert len(logging.getLogger("dao_protocol").handlers) == n


def test_mark_stage_is_noop_without_collector():
    er.mark_stage(None, "anything")  # must not raise


def test_mark_stage_records_monotonic():
    stages: dict = {}
    er.mark_stage(stages, "a")
    assert "a" in stages and isinstance(stages["a"], float)


def test_per_stage_marks_emitted_on_the_timing_line(monkeypatch):
    """Every stage mark reaches the ONE timing line, not just total_ms."""
    monkeypatch.setattr(er.cds, "find_by_public_key", lambda pk: None, raising=True)
    monkeypatch.setattr(
        er.cds, "append_pending_row", lambda *a, **k: True, raising=True
    )
    monkeypatch.setattr(er.cds, "normalize_public_key", lambda pem: pem, raising=True)
    monkeypatch.setattr(
        er.cds, "update_email_last_sent", lambda row: None, raising=True
    )

    class _BG:
        def add_task(self, fn, *a, **k):
            self.queued = (fn, a)

    text = (
        "[EMAIL REGISTERED EVENT]\n- Email: grower@example.com\n\n"
        "--------\nMy Digital Signature: PK-PEM\n"
    )
    vr = {"success": True, "public_key": "PK-PEM"}

    _configure_logging()
    records, handler, lg = _capture_records()
    try:
        out = er.handle_after_successful_verify(text, vr, _BG())
    finally:
        lg.removeHandler(handler)

    assert out.get("applicable") is True
    timing = [
        r.getMessage() for r in records if "email_registration timing" in r.getMessage()
    ]
    assert timing, f"no timing line emitted; got {[r.getMessage() for r in records]}"
    line = timing[-1]

    # the per-stage evidence, not merely the total
    assert "total_ms=" in line
    assert "sheet_lookup_ms=" in line
    assert "row_append_ms=" in line
    assert "done_ms=" in line
    # a fresh registration defers the GAS send, so no synchronous gas_call mark
    assert "event=EMAIL_REGISTERED" in line


def test_stage_marks_are_never_negative(monkeypatch):
    """Regression: route-marked stages precede the handler's own entry.

    Production showed `request_parsed_ms=-2578` because the baseline was the
    handler entry rather than request entry. Every stage must be >= 0, and the
    earliest mark must anchor at 0.
    """
    import re

    import pytest

    monkeypatch.setattr(er.cds, "find_by_public_key", lambda pk: None, raising=True)
    monkeypatch.setattr(
        er.cds, "append_pending_row", lambda *a, **k: True, raising=True
    )
    monkeypatch.setattr(er.cds, "normalize_public_key", lambda pem: pem, raising=True)
    monkeypatch.setattr(
        er.cds, "update_email_last_sent", lambda row: None, raising=True
    )

    class _BG:
        def add_task(self, fn, *a, **k):
            self.queued = (fn, a)

    text = (
        "[EMAIL REGISTERED EVENT]\n- Email: grower@example.com\n\n"
        "--------\nMy Digital Signature: PK-PEM\n"
    )
    vr = {"success": True, "public_key": "PK-PEM"}

    # Marks as the ROUTE records them: already in the past relative to handler entry.
    now = time.monotonic()
    stages: dict = {
        "request_parsed": now - 2.5,
        "sig_verify": now - 2.4,
        "chatlog_append": now - 2.0,
    }

    _configure_logging()
    records, handler, lg = _capture_records()
    try:
        er.handle_after_successful_verify(text, vr, _BG(), stages)
    finally:
        lg.removeHandler(handler)

    timing = [
        r.getMessage() for r in records if "email_registration timing" in r.getMessage()
    ]
    assert timing, f"no timing line emitted; got {[r.getMessage() for r in records]}"
    line = timing[-1]

    pairs = {k: int(v) for k, v in re.findall(r"(\w+)_ms=(-?\d+)", line)}

    # the earliest mark IS request entry, so it anchors at 0
    assert pairs["request_parsed"] == 0, f"earliest mark must anchor at 0: {line}"
    # every stage non-negative -- the actual production bug
    for name, ms in pairs.items():
        assert ms >= 0, f"stage {name} is negative ({ms}): {line}"
    # and the pre-handler stages now report real elapsed time, not -2578
    assert pairs["sig_verify"] == pytest.approx(100, abs=5), line
    assert pairs["chatlog_append"] == pytest.approx(500, abs=50), line
