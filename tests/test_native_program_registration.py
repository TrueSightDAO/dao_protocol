"""[KAN-318] tests for the native [PROGRAM REGISTRATION REQUEST] flow."""

from __future__ import annotations

import re

import pytest

from truesight_dao_client.server.native import program_registration as pr
from truesight_dao_client.server.native.base import (
    REGISTRY,
    IntakeMeta,
    NativeContext,
    NotApplicable,
)

UPD, MSG = "Edgar_U55", "M55"


def event(**over) -> str:
    fields = {
        "Program Slug": "lineage-x",
        "Display Name": "Lineage X",
        "Description": "Cacao lineage program",
        "Admin Subdomain": "(pending governor assignment)",
        "Currency": "n/a",
        "Price": "=1+1",
        "Origin Identity": "MIIBpk",
    }
    fields.update(over)
    body = "\n".join(f"- {k}: {v}" for k, v in fields.items() if v is not None)
    return f"\n{pr.TAG}\n{body}\n  second line of nothing\n--------\nMy Digital Signature: PK\n"


class FakeSheets:
    def __init__(self):
        self.rows = [list(pr.PR_HEADERS)]
        self.writes = []

    def get_values(self, sid, rng, *a, **k):
        assert sid == pr.TELEGRAM_SPREADSHEET_ID and rng == "'Program Registrations'!A2:S"
        return [list(r) for r in self.rows[1:]] or None

    def append_row_raw(self, sid, rng, row, *a, **k):
        assert rng == "'Program Registrations'!A:S"
        self.writes.append("append")
        self.rows.append(list(row))

    def batch_update(self, sid, data, *a, **k):
        (item,) = data
        m = re.match(r"^'Program Registrations'!A(\d+):S(\d+)$", item["range"])
        assert m and m[1] == m[2]
        self.writes.append(("update", int(m[1])))
        self.rows[int(m[1]) - 1] = list(item["values"][0])

    quoted_prefix = staticmethod(lambda tab: "'" + tab.replace("'", "''") + "'")


@pytest.fixture
def fs(monkeypatch):
    fake = FakeSheets()
    monkeypatch.setattr(pr, "sheets", fake)
    return fake


def meta(text, update_id=UPD):
    return IntakeMeta(text=text, update_id=update_id, message_id=MSG)


def ctx(text, dry_run=False, intake=True, update_id=UPD):
    return NativeContext(
        text=text,
        flow=pr.FLOW,
        mode="on",
        dry_run=dry_run,
        intake=meta(text, update_id) if intake else None,
    )


def test_helpers():
    assert pr._cell([None], 0) == "" and pr._cell([], 2) == ""
    assert pr._text("=X") == "'=X" and pr._text(1) == 1
    assert re.match(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$", pr._now())
    assert pr._clean(" N/A ") == "" and pr._clean(None) == "" and pr._clean("x") == "x"


def test_event_detection():
    assert pr.is_program_registration_event(event())
    assert not pr.is_program_registration_event(f"[CONTRIBUTION EVENT]\n- Description: {pr.TAG}")
    assert not pr.is_program_registration_event("\n \n")


def test_parse_fields_continuation_and_separator():
    f = pr.parse_fields(event(Description="first"))
    assert f["origin_identity"] == "MIIBpk second line of nothing"
    assert f["description"] == "first"
    assert pr.parse_fields("stray\n- A: \nmore") == {"a": "more"}
    assert pr.parse_fields(f"--------{pr.TAG}\n- A: 1") == {"a": "1"}
    assert pr.parse_fields(None) == {}
    assert pr.parse_fields("- not a field line here") == {}


def test_parse_cleans_placeholders():
    p = pr.parse(event())
    assert p.display_name == "Lineage X"
    assert p.fields["admin_subdomain"] == "" and p.fields["currency"] == ""


def test_claim_then_handle_pending(fs):
    pr.claim(meta(event()))
    assert fs.rows[1][1:4] == [UPD, MSG, pr.CLAIMED] and pr.open_claims() == [UPD]
    plan = pr.handle(ctx(event()))
    assert plan.status == pr.PENDING
    row = fs.rows[1]
    assert row[1:6] == [UPD, MSG, "PENDING", "lineage-x", "Lineage X"]
    assert row[12] == "" and row[13] == "" and row[15] == "'=1+1" and row[18] == ""
    assert fs.writes == ["append", ("update", 2)] and pr.open_claims() == []
    pr.release(meta(event()))  # completed: untouched
    assert fs.rows[1][3] == "PENDING"


def test_handle_missing_name(fs):
    text = event(**{"Display Name": "N/A"})
    pr.claim(meta(text))
    plan = pr.handle(ctx(text))
    assert plan.status == pr.REJECTED_MISSING_NAME
    assert fs.rows[1][3] == pr.REJECTED_MISSING_NAME and fs.rows[1][18] == pr.MISSING_NAME_MESSAGE


def test_handle_refusals_and_dry_run(fs):
    with pytest.raises(NotApplicable):
        pr.handle(ctx("[CONTRIBUTION EVENT]"))
    assert pr.handle(ctx(event(), dry_run=True)).status == pr.PENDING and fs.writes == []
    with pytest.raises(RuntimeError, match="no intake meta"):
        pr.handle(ctx(event(), intake=False))
    with pytest.raises(RuntimeError, match="no Telegram update id"):
        pr.handle(ctx(event(), update_id=""))
    with pytest.raises(RuntimeError, match="is gone"):
        pr.handle(ctx(event()))


def test_claim_refusals(fs):
    with pytest.raises(NotApplicable, match="first non-empty line"):
        pr.claim(meta(f"[CONTRIBUTION EVENT] {pr.TAG}"))
    with pytest.raises(NotApplicable, match="no update id"):
        pr.claim(meta(event(), update_id=" "))
    pr.claim(meta(event()))
    with pytest.raises(NotApplicable, match="already on"):
        pr.claim(meta(event()))


def test_release(fs):
    pr.release(meta(event()))
    assert fs.writes == []
    pr.claim(meta(event()))
    fs.rows.append(["", "other", "", pr.CLAIMED])
    pr.release(meta(event()))
    assert fs.rows[1] == [""] * 19 and pr.open_claims() == ["other"]


def test_open_claims_skips_markers_without_id(fs):
    fs.rows.append(["", "", "", pr.CLAIMED])
    assert pr.open_claims() == []


def test_dedupe_key_and_spec():
    assert pr.dedupe_key(event() + "Request Transaction ID: RTX1\n") == "RTX1"
    assert pr.dedupe_key(event()) == "MIIBpk second line of nothing"
    spec = REGISTRY[pr.FLOW]
    assert spec is pr.SPEC and spec.claim is pr.claim
    assert spec.replaces_actions == ("processProgramRegistrationsFromTelegramChatLogs",)
