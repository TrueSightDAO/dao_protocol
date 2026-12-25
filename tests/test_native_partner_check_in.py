"""[KAN-317] tests for the native [PARTNER CHECK-IN EVENT] flow."""

from __future__ import annotations

import re

import pytest

from truesight_dao_client.server.native import partner_check_in as pci
from truesight_dao_client.server.native.base import (
    REGISTRY,
    IntakeMeta,
    NativeContext,
    NotApplicable,
)

PCI = "PCI_20260519204918_7b7"


def event(**over) -> str:
    fields = {
        "Partner ID": "love-of-ganesha",
        "Contributor Name": "Gary Teh",
        "Check-in Date": "2026-05-15",
        "Method": "In Person",
        "Stock Status": "OK",
        "Restock Needed": "No",
        "Restock Quantity": None,
        "Next Check-in Date": "2026-08-15",
        "Notes": "Visited: delivered 2 bags.",
        "Update ID": PCI,
        "Restock SKU": None,
    }
    fields.update(over)
    body = "\n".join(f"- {k}: {v}" for k, v in fields.items() if v is not None)
    return f"{pci.TAG}\n{body}\n--------\n\nMy Digital Signature: MIIBpk\n"


class FakeSheets:
    def __init__(self):
        self.rows: list = [list(pci.PARTNER_CHECK_INS_HEADERS)]
        self.writes: list = []

    def get_values(self, sid, rng, *a, **k):
        assert sid == pci.MAIN_LEDGER_SPREADSHEET_ID and rng == "'Partner Check-ins'!A2:N"
        return [list(r) for r in self.rows[1:]] or None

    def append_row_raw(self, sid, rng, row, *a, **k):
        assert rng == "'Partner Check-ins'!A:N"
        self.writes.append(("append", list(row)))
        self.rows.append(list(row))

    def batch_update(self, sid, data, *a, **k):
        (item,) = data
        m = re.match(r"^'Partner Check-ins'!A(\d+):N(\d+)$", item["range"])
        assert m and m[1] == m[2]
        self.writes.append(("update", int(m[1])))
        self.rows[int(m[1]) - 1] = list(item["values"][0])


@pytest.fixture
def fs(monkeypatch):
    fake = FakeSheets()
    monkeypatch.setattr(pci, "sheets", fake)
    return fake


def meta(text):
    return IntakeMeta(text=text, update_id="Edgar_U1", message_id="M1")


def ctx(text, dry_run=False):
    return NativeContext(text=text, flow=pci.FLOW, mode="on", dry_run=dry_run, intake=meta(text))


def test_helpers():
    assert pci._s(None) == "" and pci._cell(None, 0) == "" and pci._cell([], 2) == ""
    assert pci._cell(["a"], -1) == "" and pci._cell({}, 0) == ""
    assert pci._text(" =X ") == "'=X" and pci._text(None) == ""
    assert re.match(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$", pci._now())
    assert pci._col_letter(14) == "N" and pci._col_letter(27) == "AA"
    assert pci.signature("x") == ""


def test_parse():
    assert pci.parse("") == pci.Parsed()
    assert pci.parse("[SALES EVENT]").error == "Missing event tag."
    f = pci.parse(event() + "- After: sig\n").fields
    assert f["check_in_date"] == "2026-05-15" and f["next_check_in_date"] == "2026-08-15"
    assert f["notes"] == "Visited: delivered 2 bags." and "after" not in f
    assert pci.parse(f"{pci.TAG}\n\nfree text\n").fields == {}
    assert pci.parse(f"--------{pci.TAG}\n- A: 1").fields == {"a": "1"}  # empty body -> whole text


def test_check_in_row_layout():
    row = pci.check_in_row(partner_id="p", notes="n" * 2100, update_id=PCI, submitted_at="T")
    assert (
        len(row) == 14
        and row[0] == "T"
        and row[1] == "p"
        and len(row[9]) == 2000
        and row[10] == PCI
    )


def test_claim_then_handle_fills_one_row(fs):
    pci.claim(meta(event()))
    assert fs.rows[1][0] == pci.CLAIMED and fs.rows[1][10] == PCI
    assert pci.open_claims() == [PCI]
    plan = pci.handle(ctx(event()))
    assert plan.outcome == pci.RECORDED
    row = fs.rows[1]
    assert row[1:11] == [
        "love-of-ganesha",
        "Gary Teh",
        "2026-05-15",
        "In Person",
        "OK",
        "No",
        "",
        "2026-08-15",
        "Visited: delivered 2 bags.",
        PCI,
    ]
    assert row[11] == row[12] == "MIIBpk" and row[13] == ""
    assert fs.writes == [("append", fs.writes[0][1]), ("update", 2)]
    assert pci.open_claims() == []
    pci.release(meta(event()))  # completed: untouched
    assert fs.rows[1][1] == "love-of-ganesha"


def test_signature_field_fallback(fs):
    text = event().replace("My Digital Signature: MIIBpk\n", "") + ""
    text = text.replace("- Update ID", "- My Digital Signature: FIELDSIG\n- Update ID")
    plan = pci.handle(ctx(text, dry_run=True))
    assert plan.row[11] == "FIELDSIG"


def test_contributor_only_check_in(fs):
    text = event(**{"Partner ID": None, "Contributor Name": "Wayne - UX.APP"})
    pci.claim(meta(text))
    assert pci.handle(ctx(text)).outcome == pci.RECORDED and fs.rows[1][1] == ""


def test_claim_refusals(fs):
    with pytest.raises(NotApplicable, match="Missing event tag"):
        pci.claim(meta("[SALES EVENT]"))
    with pytest.raises(NotApplicable, match="no Update ID"):
        pci.claim(meta(event(**{"Update ID": None})))
    with pytest.raises(NotApplicable, match="missing both"):
        pci.claim(meta(event(**{"Partner ID": None, "Contributor Name": None})))
    pci.claim(meta(event()))
    with pytest.raises(NotApplicable, match="already on"):
        pci.claim(meta(event()))
    assert len(fs.rows) == 2


def test_handle_skips_dry_run_and_errors(fs):
    with pytest.raises(NotApplicable):
        pci.handle(ctx("[SALES EVENT]"))
    assert pci.handle(ctx(event(**{"Update ID": None}))).outcome == pci.SKIPPED
    assert pci.handle(ctx(event(), dry_run=True)).outcome == pci.RECORDED
    assert fs.writes == []
    with pytest.raises(RuntimeError, match="vanished"):
        pci.handle(ctx(event()))


def test_release_blanks_only_open_claim(fs):
    pci.release(meta(event(**{"Update ID": None})))
    pci.release(meta(event()))  # nothing claimed
    assert fs.writes == []
    pci.claim(meta(event()))
    pci.release(meta(event()))
    assert fs.rows[1] == [""] * 14 and pci.open_claims() == []


def test_open_claims_skips_marker_without_id(fs):
    fs.rows.append([pci.CLAIMED])
    assert pci.open_claims() == []


def test_dedupe_key_and_spec():
    assert pci.dedupe_key(event()) == PCI and pci.dedupe_key("x") == ""
    spec = REGISTRY[pci.FLOW]
    assert spec is pci.SPEC and spec.claim is pci.claim and spec.release is pci.release
    assert spec.replaces_actions == ("processPartnerCheckInsFromTelegramChatLogs",)
