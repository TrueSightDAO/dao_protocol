"""[KAN-281 PR 3] The parity diff: did a shadowed plan match what Apps Script wrote?

Three verdicts, and the asymmetry matters: ``unparifiable`` is NOT parity. A flow
with no reader (every flow until KAN-282) has produced no evidence, so its report
is not clean -- ``clean`` requires zero mismatches AND zero unparifiable rows.
"""

from __future__ import annotations

import json

import pytest

from truesight_dao_client.server.native import parity


def _entry(**over):
    base = {
        "ts": "2026-12-01T10:00:00+00:00",
        "flow": "sales",
        "mode": "shadow",
        "status": "shadowed",
        "dedupe_key": "hk-1",
        "text_masked": "***@example.com",
        "plan": {"appends": [["a", 1]]},
        "error": None,
    }
    base.update(over)
    return base


def _write(path, entries):
    path.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")


# --- loading the log ------------------------------------------------------


def test_load_entries_reads_every_line(tmp_path):
    path = tmp_path / "s.jsonl"
    _write(path, [_entry(dedupe_key="a"), _entry(dedupe_key="b")])
    assert [e["dedupe_key"] for e in parity.load_entries(path)] == ["a", "b"]


def test_load_entries_skips_blank_and_malformed_lines(tmp_path):
    """A truncated line from a half-written append is not a fatal read."""
    path = tmp_path / "s.jsonl"
    path.write_text(
        json.dumps(_entry(dedupe_key="a"))
        + "\n\n{not json\n"
        + json.dumps(_entry(dedupe_key="b"))
        + "\n",
        encoding="utf-8",
    )
    assert [e["dedupe_key"] for e in parity.load_entries(path)] == ["a", "b"]


def test_load_entries_filters_by_flow(tmp_path):
    path = tmp_path / "s.jsonl"
    _write(path, [_entry(flow="sales", dedupe_key="a"), _entry(flow="payments", dedupe_key="b")])
    assert [e["dedupe_key"] for e in parity.load_entries(path, flow="sales")] == ["a"]


def test_load_entries_filters_by_since_as_an_iso_prefix(tmp_path):
    path = tmp_path / "s.jsonl"
    _write(
        path,
        [
            _entry(ts="2026-11-30T10:00:00+00:00", dedupe_key="old"),
            _entry(ts="2026-12-01T10:00:00+00:00", dedupe_key="new"),
        ],
    )
    assert [e["dedupe_key"] for e in parity.load_entries(path, since="2026-12-01")] == ["new"]


def test_load_entries_filter_on_something_other_than_ts_sorts_lexically(tmp_path):
    """``since`` is a string prefix compare -- documented, and it is why ISO is required."""
    path = tmp_path / "s.jsonl"
    _write(path, [_entry(ts="2026-12-01T00:00:00+00:00", dedupe_key="a")])
    assert parity.load_entries(path, since="2026-12-02") == []


# --- the diff -------------------------------------------------------------


def test_diff_is_empty_for_equal_nested_values():
    assert parity._diff({"a": {"b": [1, 2]}}, {"a": {"b": [1, 2]}}) == []


def test_diff_names_the_field_that_disagrees():
    diffs = parity._diff({"appends": [["a", 1]]}, {"appends": [["a", 2]]})
    assert diffs == ["appends: expected [['a', 1]], got [['a', 2]]"]


def test_diff_walks_nested_dicts_and_reports_a_missing_key():
    lines = parity._diff({"row": {"qty": 2, "unit": "USD"}}, {"row": {"qty": 2}})
    assert lines == ["row.unit: expected 'USD', got None"]


def test_diff_reports_a_key_only_on_the_actual_side():
    lines = parity._diff({"row": {"qty": 2}}, {"row": {"qty": 2, "extra": "x"}})
    assert lines == ["row.extra: expected None, got 'x'"]


def test_diff_handles_a_dict_against_a_scalar():
    assert parity._diff({"a": 1}, "nope") == ["expected {'a': 1}, got 'nope'"]


# --- the three verdicts ---------------------------------------------------


def test_a_matching_reader_is_a_match():
    report = parity.compare("sales", [_entry()], {"sales": lambda e: e["plan"]})
    assert [r.verdict for r in report.rows] == [parity.MATCH]
    assert report.clean is True
    assert report.match_rate == 1.0


def test_a_disagreeing_reader_is_a_mismatch_carrying_the_diff():
    report = parity.compare("sales", [_entry()], {"sales": lambda e: {"appends": [["a", 999]]}})
    assert [r.verdict for r in report.rows] == [parity.MISMATCH]
    assert "appends: expected" in report.rows[0].detail
    assert report.clean is False
    assert report.match_rate == 0.0


def test_a_flow_with_no_reader_is_unparifiable_not_a_match():
    """No reader yet = no evidence. It must not be scored as parity."""
    report = parity.compare("sales", [_entry()], {})
    assert [r.verdict for r in report.rows] == [parity.UNPARIFIABLE]
    assert "no reader registered" in report.rows[0].detail
    assert report.unparifiable == 1
    assert report.clean is False
    # Nothing was comparable, so the rate is the neutral 1.0 -- the clean flag is
    # what says "do not ship on this".
    assert report.match_rate == 1.0


def test_an_entry_without_a_dedupe_key_is_unparifiable():
    report = parity.compare("sales", [_entry(dedupe_key=None)], {"sales": lambda e: e["plan"]})
    assert [r.verdict for r in report.rows] == [parity.UNPARIFIABLE]
    assert "no dedupe_key" in report.rows[0].detail


def test_a_masked_dedupe_key_is_unparifiable_never_joined():
    """A key that carries PII was masked in the log -- so it cannot be joined.

    The alternative (un-masking it, or joining on a mask) would either leak the
    key or silently call unrelated rows a match. Neither is acceptable: say so.
    """
    calls = []

    def reader(entry):
        calls.append(entry)
        return entry["plan"]

    entry = _entry(dedupe_key="***@truesight.me", plan={"rows": [{"qty": 1}]})
    report = parity.compare("sales", [entry], readers={"sales": reader})
    assert [r.verdict for r in report.rows] == [parity.UNPARIFIABLE]
    assert "dedupe_key was masked" in report.rows[0].detail
    assert calls == [], "the reader must not be called on a masked key"
    assert report.clean is False


def test_a_reader_that_finds_nothing_is_unparifiable():
    """Apps Script wrote nothing for the key -- absent, not equal."""
    report = parity.compare("sales", [_entry()], {"sales": lambda e: None})
    assert [r.verdict for r in report.rows] == [parity.UNPARIFIABLE]
    assert "wrote nothing" in report.rows[0].detail
    assert report.clean is False


def test_non_shadowed_entries_are_skipped_not_scored():
    """A duplicate or a failed run produced no plan to compare."""
    entries = [
        _entry(status="duplicate", dedupe_key="a"),
        _entry(status="failed", dedupe_key="b"),
        _entry(status="shadowed", dedupe_key="c"),
    ]
    report = parity.compare("sales", entries, {"sales": lambda e: e["plan"]})
    assert len(report.rows) == 1
    assert report.rows[0].dedupe_key == "c"


def test_expired_entries_are_skipped_not_scored():
    """A plain ``skipped`` status entry carries no plan either."""
    report = parity.compare("sales", [_entry(status="skipped")], {"sales": lambda e: e["plan"]})
    assert report.rows == []


# --- the report -----------------------------------------------------------


def test_match_rate_is_matched_over_comparable():
    entries = [_entry(dedupe_key=str(i)) for i in range(4)]
    report = parity.compare(
        "sales",
        entries,
        {"sales": lambda e: e["plan"] if e["dedupe_key"] != "3" else {"appends": []}},
    )
    assert (report.matched, report.mismatched) == (3, 1)
    assert report.match_rate == 0.75


def test_match_rate_of_an_empty_report_is_the_neutral_one():
    report = parity.compare("sales", [], {"sales": lambda e: e["plan"]})
    assert report.match_rate == 1.0


def test_clean_requires_no_unparifiable_alongside_no_mismatch():
    entries = [_entry(dedupe_key="a"), _entry(dedupe_key="b", dedupe_key2=None)]
    report = parity.compare(
        "sales",
        [entries[0], _entry(dedupe_key=None)],
        {"sales": lambda e: e["plan"]},
    )
    assert report.mismatched == 0
    assert report.unparifiable == 1
    assert report.clean is False


def test_a_row_is_ok_iff_it_matched():
    assert parity.ParityRow(ts="t", dedupe_key="k", verdict=parity.MATCH).ok is True
    assert parity.ParityRow(ts="t", dedupe_key="k", verdict=parity.MISMATCH).ok is False
    assert parity.ParityRow(ts="t", dedupe_key="k", verdict=parity.UNPARIFIABLE).ok is False


# --- rendering ------------------------------------------------------------


def test_render_shows_the_rate_the_marks_and_the_verdict():
    report = parity.compare(
        "sales",
        [_entry(dedupe_key="a"), _entry(dedupe_key="b"), _entry(dedupe_key=None)],
        {"sales": lambda e: e["plan"] if e["dedupe_key"] != "b" else {"appends": []}},
    )
    text = parity.render(report)
    assert "flow: sales" in text
    assert "shadowed events: 3" in text
    assert "match rate: 50.0% (1/2 comparable)" in text
    assert "unparifiable: 1" in text
    assert "OK   2026-12-01T10:00:00+00:00 a" in text
    assert "DIFF 2026-12-01T10:00:00+00:00 b -- " in text
    assert "SKIP 2026-12-01T10:00:00+00:00 -" in text
    assert "GATE B EVIDENCE: NOT CLEAN" in text
    assert "GATE B EVIDENCE: NOT CLEAN (1 mismatch(es); 1 unparifiable)" in text


def test_render_of_a_clean_report_says_clean():
    report = parity.compare("sales", [_entry()], {"sales": lambda e: e["plan"]})
    text = parity.render(report)
    assert "unparifiable:" not in text
    assert text.endswith("GATE B EVIDENCE: CLEAN")


def test_render_of_an_empty_report_prints_no_rows():
    """An empty log renders no rows AND is NOT clean -- zero evidence is not parity."""
    report = parity.compare("sales", [], {})
    lines = parity.render(report).splitlines()
    assert lines[0] == "flow: sales"
    assert lines[1] == "shadowed events: 0"
    assert lines[-1] == "GATE B EVIDENCE: NOT CLEAN (only 0 matched, need at least 1)"


# --- --since normalisation ------------------------------------------------


def test_parse_since_accepts_a_date_and_a_datetime():
    assert parity.parse_since("2026-12-01") == "2026-12-01"
    assert parity.parse_since("2026-12-01T10:00:00") == "2026-12-01T10:00:00"


def test_parse_since_returns_none_for_an_empty_value():
    assert parity.parse_since(None) is None
    assert parity.parse_since("") is None


def test_parse_since_rejects_anything_that_is_not_iso():
    with pytest.raises(ValueError, match="ISO date or datetime"):
        parity.parse_since("yesterday")


# --- the reader registry --------------------------------------------------


def test_the_reader_registry_is_empty_until_a_flow_registers():
    """Every flow until KAN-282 -- which is why the report is unparifiable, not clean."""
    assert parity.READERS == {}


def test_a_reader_registered_for_a_flow_is_used_by_compare():
    try:
        parity.READERS["sales"] = lambda e: e["plan"]
        report = parity.compare("sales", [_entry()])
        assert [r.verdict for r in report.rows] == [parity.MATCH]
    finally:
        parity.READERS.pop("sales", None)


# --- the reader's output is masked too (PR 3 review, blocker 1) ------------


def test_a_plan_carrying_an_email_still_matches_a_raw_reader():
    """The logged plan is masked at write time, so the reader side must be masked too.

    Without this the comparison is asymmetric and every PII-carrying flow reads as
    a permanent mismatch: plan {"appends": [["***@x.com", 1]]} vs a reader that
    returns the raw sheet value ["alice@x.com", 1].
    """
    entry = _entry(dedupe_key="hk-1", plan={"appends": [["***@x.com", 1]]})
    report = parity.compare(
        "sales", [entry], {"sales": lambda e: {"appends": [["alice@x.com", 1]]}}
    )
    assert report.rows[0].verdict == parity.MATCH, report.rows[0].detail
    assert report.clean is True


def test_a_pix_key_in_the_reader_output_is_masked_the_same_way():
    entry = _entry(dedupe_key="hk-1", plan={"payout": "PIX ***09"})
    report = parity.compare("sales", [entry], {"sales": lambda e: {"payout": "PIX 123.456.789-09"}})
    assert report.rows[0].verdict == parity.MATCH


def test_the_raw_reader_value_never_reaches_detail_or_the_report():
    """A mismatch must not become the second door for PII into the report."""
    entry = _entry(dedupe_key="hk-1", plan={"appends": [["alice@x.com", 1]]})
    report = parity.compare(
        "sales", [entry], {"sales": lambda e: {"appends": [["alice@x.com", 2]]}}
    )
    row = report.rows[0]
    assert row.verdict == parity.MISMATCH
    assert "alice@x.com" not in row.detail
    assert "alice@x.com" not in json.dumps(row.__dict__)
    assert "alice@x.com" not in parity.render(report)
    assert "***@x.com" in row.detail


# --- the evidence floor: matched >= min_events (PR 3 review, blocker 2) ----


def test_an_empty_log_is_not_clean():
    """A zero-evidence run must not hand Gate B a green light."""
    report = parity.compare("sales", [], {"sales": lambda e: e["plan"]})
    assert report.matched == 0
    assert report.clean is False
    assert report.not_clean_reasons == ["only 0 matched, need at least 1"]


def test_a_log_of_only_skipped_entries_is_not_clean():
    report = parity.compare("sales", [_entry(dedupe_key=None)], {"sales": lambda e: e["plan"]})
    assert report.matched == 0
    assert report.clean is False


def test_min_events_raises_the_bar_for_clean():
    entries = [_entry(dedupe_key=str(i)) for i in range(2)]
    reader = {"sales": lambda e: e["plan"]}
    two = parity.compare("sales", entries, reader, min_events=2)
    assert two.clean is True
    three = parity.compare("sales", entries, reader, min_events=3)
    assert three.matched == 2
    assert three.clean is False
    assert three.not_clean_reasons == ["only 2 matched, need at least 3"]


def test_render_prints_the_floor_only_when_it_is_not_the_default():
    entries = [_entry(dedupe_key=str(i)) for i in range(2)]
    reader = {"sales": lambda e: e["plan"]}
    assert "matched needed for clean" not in parity.render(parity.compare("sales", entries, reader))
    text = parity.render(parity.compare("sales", entries, reader, min_events=5))
    assert "matched needed for clean: 5" in text
    assert text.endswith("GATE B EVIDENCE: NOT CLEAN (only 2 matched, need at least 5)")
