"""KAN-312: stale native claims are handed back to Apps Script; live ones never are."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from truesight_dao_client.server.native import base, sweeper
from truesight_dao_client.server.native import qr_code_update as qr
from truesight_dao_client.server.native import tree_planting as tp
from truesight_dao_client.server.native import tree_planting_link as tpl

NOW = datetime(2026, 12, 22, 6, 0, 0, tzinfo=timezone.utc)
OLD = "Edgar_20261222043207_009"  # 1h28m before NOW -- the 2026-12-22 SEGV claim
NEW = "Edgar_20261222055000_010"  # 10 min before NOW


@pytest.fixture
def only(monkeypatch):
    """Replace the registry with the given specs for one test."""

    def _set(*specs):
        monkeypatch.setattr(sweeper, "REGISTRY", {s.name: s for s in specs})

    return _set


def _spec(name, open_ids, released, **kw):
    return base.FlowSpec(
        name=name,
        event_tags=("[X]",),
        spreadsheet_id="s",
        open_claims=(lambda: list(open_ids)) if open_ids is not None else None,
        release=lambda meta: released.append((name, meta.update_id)),
        **kw,
    )


def test_claimed_at_parses_edgar_ids_only():
    assert sweeper.claimed_at(OLD) == datetime(2026, 12, 22, 4, 32, 7, tzinfo=timezone.utc)
    assert sweeper.claimed_at(" " + OLD + " ") is not None
    assert sweeper.claimed_at("123456789") is None
    assert sweeper.claimed_at("") is None
    assert sweeper.claimed_at(None) is None  # type: ignore[arg-type]
    assert sweeper.claimed_at("Edgar_20261399999999_1") is None  # not a real time


def test_only_old_claims_with_no_pending_job_are_released(monkeypatch, only):
    released = []
    only(_spec("f", [OLD, NEW, "999", OLD.replace("009", "011")], released))
    pending = {OLD.replace("009", "011")}
    monkeypatch.setattr(sweeper, "job_pending", lambda uid: uid in pending)
    results = sweeper.sweep(now=NOW)
    assert released == [("f", OLD)]
    assert results == [
        ("f", OLD, sweeper.RELEASED),
        ("f", NEW, sweeper.FRESH),
        ("f", "999", sweeper.UNDATED),
        ("f", OLD.replace("009", "011"), sweeper.PENDING),
    ]


def test_dry_run_releases_nothing(monkeypatch, only):
    released = []
    only(_spec("f", [OLD], released))
    monkeypatch.setattr(sweeper, "job_pending", lambda uid: False)
    assert sweeper.sweep(now=NOW, dry_run=True) == [("f", OLD, sweeper.RELEASED)]
    assert released == []


def test_flows_without_open_claims_or_release_are_skipped(monkeypatch, only):
    released = []
    no_list = _spec("a", None, released)
    no_release = base.FlowSpec(
        name="b", event_tags=("[X]",), spreadsheet_id="s", open_claims=lambda: [OLD]
    )
    only(no_list, no_release)
    assert sweeper.sweep(now=NOW) == []


def test_errors_are_reported_per_claim_and_per_flow(monkeypatch, only):
    def bad_list():
        raise RuntimeError("sheets down")

    def bad_release(meta):
        raise RuntimeError("write failed")

    lister = base.FlowSpec(
        name="a", event_tags=("[X]",), spreadsheet_id="s", open_claims=bad_list, release=print
    )
    releaser = base.FlowSpec(
        name="b",
        event_tags=("[X]",),
        spreadsheet_id="s",
        open_claims=lambda: [OLD],
        release=bad_release,
    )
    only(lister, releaser)
    monkeypatch.setattr(sweeper, "job_pending", lambda uid: False)
    assert sweeper.sweep(now=NOW) == [("a", "", sweeper.ERROR), ("b", OLD, sweeper.ERROR)]


def test_sweep_defaults_to_now(monkeypatch, only):
    only(_spec("f", [NEW], []))
    # NEW is minted on 2026-12-22, long before the real "now": with no `now` it is stale.
    monkeypatch.setattr(sweeper, "job_pending", lambda uid: True)
    assert sweeper.sweep() == [("f", NEW, sweeper.PENDING)]


# --- job_pending ------------------------------------------------------------------


def test_job_pending_is_false_with_the_queue_off(monkeypatch):
    from truesight_dao_client.server.jobs import queue

    monkeypatch.delenv(queue.MODE_ENV, raising=False)
    assert sweeper.job_pending(OLD) is False


def test_job_pending_reads_the_queue(monkeypatch):
    fakeredis = pytest.importorskip("fakeredis")
    rq = pytest.importorskip("rq")
    from truesight_dao_client.server.jobs import queue

    conn = fakeredis.FakeStrictRedis()
    monkeypatch.setattr(queue, "connection", lambda: conn)
    monkeypatch.setenv(queue.MODE_ENV, "on")
    assert sweeper.job_pending(OLD) is False  # no such job
    q = rq.Queue(queue.NATIVE_QUEUE, connection=conn)
    q.enqueue_call(print, job_id=f"dispatch-{OLD}")
    assert sweeper.job_pending(OLD) is True  # queued
    rq.SimpleWorker([q], connection=conn).work(burst=True)
    assert sweeper.job_pending(OLD) is False  # finished


# --- main ------------------------------------------------------------------------


def test_main_prints_a_summary_and_fails_on_errors(monkeypatch, capsys):
    monkeypatch.setattr(
        sweeper,
        "sweep",
        lambda max_age_s, dry_run: [
            ("f", OLD, sweeper.RELEASED),
            ("f", NEW, sweeper.FRESH),
        ],
    )
    assert sweeper.main(["--dry-run"]) == 0
    out = capsys.readouterr().out
    assert f"f\t{OLD}\treleased" in out and NEW not in out
    assert "open=2 released=1 errors=0 dry_run=True" in out
    monkeypatch.setattr(sweeper, "sweep", lambda max_age_s, dry_run: [("f", "", sweeper.ERROR)])
    assert sweeper.main(["--max-age-minutes", "5"]) == 1


# --- each live flow lists only its still-CLAIMED rows ---------------------------------


def test_qr_code_update_open_claims(monkeypatch):
    rows = [
        ["", OLD, "QR1", "", "", "", "t", qr.CLAIMED_BY],
        ["", NEW, "QR2", "", "", "", "t", qr.PROCESSED_BY],
        ["", "", "QR3", "", "", "", "t", qr.RELEASED_BY],
        ["", "", "QR4", "", "", "", "t", qr.CLAIMED_BY],  # no update id: skipped
        ["short"],
    ]
    monkeypatch.setattr(qr.sheets, "get_values", lambda sid, rng: rows)
    assert qr.open_claims() == [OLD]
    monkeypatch.setattr(qr.sheets, "get_values", lambda sid, rng: None)
    assert qr.open_claims() == []
    assert qr.SPEC.open_claims is qr.open_claims


def test_tree_planting_link_open_claims(monkeypatch):
    rows = [
        [12, OLD, "QR1", "m", "", "", "t", tpl.CLAIMED_BY],
        [13, NEW, "QR2", "m", "", "", "t", tpl.RELEASED_BY],
    ]
    monkeypatch.setattr(tpl.sheets, "get_values", lambda sid, rng: rows)
    assert tpl.open_claims() == [OLD]
    monkeypatch.setattr(tpl.sheets, "get_values", lambda sid, rng: None)
    assert tpl.open_claims() == []
    assert tpl.SPEC.open_claims is tpl.open_claims


def test_tree_planting_open_claims(monkeypatch):
    def row(uid, status):
        r = [""] * 23
        r[tp.COL_UPDATE_ID] = uid
        r[tp.COL_STATUS] = status
        return r

    rows = [
        ["header"],
        row(OLD, tp.CLAIMED_BY),
        row(NEW, "NEW"),
        row("", tp.CLAIMED_BY),
        row(NEW.replace("010", "012"), tp.RELEASED_BY),
    ]
    monkeypatch.setattr(tp, "_rows", lambda sid, tab: rows)
    assert tp.open_claims() == [OLD]
    assert tp.SPEC.open_claims is tp.open_claims
