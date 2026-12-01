"""Unit tests for the read-only contribution review queue reporter (§5 policy)."""

from __future__ import annotations

import json

import pytest

from truesight_dao_client.modules import review_queue_report as rqr


def _row(**kw):
    base = {
        "scoring_hash_key": "KEY1",
        "scored_chatlogs_row": 7001,
        "contributor_name": "Gary Teh",
        "found_in_contributors": "TRUE",
        "provisioned": 10.0,
        "contribution_description": "[CONTRIBUTION EVENT]\n- Type: USD\n- Amount: 10",
        "contribution_type": "1TDG For every 1 USD",
        "project_name": "telegram_chatlog",
    }
    base.update(kw)
    base.setdefault("tdgs_provisioned", base.pop("provisioned", 0))
    return base


ROSTER = {"Gary Teh", "Sophia Truesight", "Kirsten Ritschel"}


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("Gary Teh", "Gary Teh"),
        ("Gary Teh <garyjob@gmail.com>", "Gary Teh"),
        ("  Sophia   Truesight  ", "Sophia Truesight"),
        ("", ""),
        (None, ""),
    ],
)
def test_normalize_name(raw, expected):
    assert rqr.normalize_name(raw) == expected


def test_resolved_positive_row_is_approved_at_grok_amount():
    decision = rqr.decide(_row(), ROSTER)
    assert decision["decision"] == rqr.APPROVE
    assert decision["tdgs"] == 10.0  # copied, never re-scored
    assert decision["contributor"] == "Gary Teh"


def test_zero_provisioned_is_skipped():
    decision = rqr.decide(_row(provisioned=0), ROSTER)
    assert decision["decision"] == rqr.SKIP
    assert decision["tdgs"] == 0.0


def test_obvious_test_marker_is_rejected_with_reason():
    decision = rqr.decide(_row(contribution_description="[TEST] hello"), ROSTER)
    assert decision["decision"] == rqr.REJECT
    assert decision["reason"]


def test_unresolved_row_with_unique_roster_match_is_approved():
    decision = rqr.decide(
        _row(
            contributor_name="Gary Teh <garyjob@gmail.com>",
            found_in_contributors="RESOLVE FAILED",
        ),
        ROSTER,
    )
    assert decision["decision"] == rqr.APPROVE
    assert decision["contributor"] == "Gary Teh"


def test_unresolved_row_without_confident_match_is_skipped_and_flagged():
    decision = rqr.decide(
        _row(contributor_name="Some Rando", found_in_contributors="FALSE"), ROSTER
    )
    assert decision["decision"] == rqr.SKIP
    assert decision["reason"].startswith("NEEDS HUMAN")
    assert decision["contributor"] is None  # never guess


def test_anomalous_amount_is_flagged_not_adjusted():
    decision = rqr.decide(_row(provisioned=10000.0), ROSTER, contributor_median=10.0)
    assert decision["decision"] == rqr.SKIP
    assert "flagged" in decision["reason"]
    assert decision["tdgs"] == 0.0


def test_amount_within_anomaly_factor_still_approved():
    decision = rqr.decide(_row(provisioned=80.0), ROSTER, contributor_median=10.0)
    assert decision["decision"] == rqr.APPROVE


def test_build_roster_uses_only_resolved_rows():
    rows = [
        _row(contributor_name="Gary Teh"),
        _row(contributor_name="Mystery Person", found_in_contributors="FALSE"),
    ]
    assert rqr.build_roster(rows) == {"Gary Teh"}


def test_build_decisions_applies_per_contributor_median():
    rows = [_row(scoring_hash_key=f"K{i}", provisioned=10.0) for i in range(5)] + [
        _row(scoring_hash_key="BIG", provisioned=5000.0)
    ]
    decisions = {d["scoring_hash_key"]: d for d in rqr.build_decisions(rows)}
    assert decisions["K0"]["decision"] == rqr.APPROVE
    assert decisions["BIG"]["decision"] == rqr.SKIP


def test_summarize_does_not_double_count_skips():
    rows = [_row(scoring_hash_key="A"), _row(scoring_hash_key="B", provisioned=0)]
    summary = rqr.summarize(rqr.build_decisions(rows))
    assert summary["total_rows"] == 2
    assert summary["approve_count"] == 1
    assert summary["skip_count"] == 1
    assert summary["tdgs_to_issue"] == 10.0
    assert summary["tdgs_provisioned_total"] == 10.0


def test_fetch_review_queue_pages_until_has_more_false(monkeypatch):
    pages = [
        {"items": [{"scoring_hash_key": "A"}], "has_more": True, "next_filename": "n1"},
        {
            "items": [{"scoring_hash_key": "B"}],
            "has_more": False,
            "next_filename": None,
        },
    ]
    calls = []

    class _Resp:
        def __init__(self, payload):
            self._payload = json.dumps(payload).encode()

        def read(self):
            return self._payload

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(url, timeout=60.0):
        calls.append(url)
        return _Resp(pages[len(calls) - 1])

    monkeypatch.setattr(rqr.urllib.request, "urlopen", fake_urlopen)
    items = rqr.fetch_review_queue("https://edgar.example")
    assert [i["scoring_hash_key"] for i in items] == ["A", "B"]
    assert "after_filename=n1" in calls[1]


def test_main_is_read_only_and_writes_report(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(
        rqr,
        "fetch_review_queue",
        lambda base_url: [_row(), _row(scoring_hash_key="Z", provisioned=0)],
    )
    csv_path = tmp_path / "report.csv"
    json_path = tmp_path / "report.json"
    assert rqr.main(["--csv", str(csv_path), "--json-out", str(json_path)]) == 0

    summary = json.loads(capsys.readouterr().out)
    assert summary["approve_count"] == 1
    assert "decision" in csv_path.read_text().splitlines()[0]
    assert json.loads(json_path.read_text())["summary"]["total_rows"] == 2
