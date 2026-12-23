"""KAN-314: [CONTRIBUTOR ADD EVENT] native port (contributor_add)."""

from __future__ import annotations

import re

import pytest

from truesight_dao_client.server.native import base as nbase
from truesight_dao_client.server.native import contributor_add as ca

OPS = ca.OPS_SHEET_ID
MAIN = ca.MAIN_LEDGER_ID
DEDUP = ca.DEDUP_TAB
CONTRIB = ca.CONTRIBUTORS_TAB


def _event(**over):
    fields = {
        "Contributor Name": "Aisha Rahman",
        "Contributor Email": "aisha@example.com",
        "Submitted At": "2026-12-06",
    }
    fields.update(over)
    lines = ["[CONTRIBUTOR ADD EVENT]"]
    lines += [f"- {k}: {v}" for k, v in fields.items() if v is not None]
    lines += ["--------", "", "My Digital Signature: KEY"]
    return "\n".join(lines)


def _col(letters: str) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    return n - 1


_A1 = re.compile(r"^([A-Z]+)(\d*)(?::([A-Z]+)(\d*))?$")


class FakeSheets:
    """Trims trailing empties on read, as the real Sheets API does."""

    def __init__(self, tabs: dict | None = None) -> None:
        self.tabs: dict = {}
        for (ss, tab), rows in (tabs or {}).items():
            self.tabs[(ss, tab)] = [list(r) for r in rows]
        self.updates: list = []
        self.appends: list = []

    # -- helpers ----------------------------------------------------------
    def _rows(self, ss: str, tab: str) -> list:
        return self.tabs.setdefault((ss, tab), [])

    def _split(self, a1: str) -> tuple[str, str]:
        head, _, rest = a1.rpartition("!")
        return head.strip("'").replace("''", "'"), rest

    def _parse(self, a1: str):
        tab, rng = self._split(a1)
        m = _A1.match(rng)
        if not m:
            raise AssertionError(f"unparsed range {a1!r}")
        c1, r1, c2, r2 = m.groups()
        first, last = _col(c1), _col(c2 or c1)
        return tab, (int(r1) if r1 else None), first, (int(r2) if r2 else None), last

    # -- API --------------------------------------------------------------
    def get_values(self, spreadsheet_id: str, a1_range: str, key_path=None):
        tab, r1, c1, r2, c2 = self._parse(a1_range)
        rows = self._rows(spreadsheet_id, tab)
        start = (r1 or 1) - 1
        stop = r2 if r2 else len(rows)
        out = []
        for row in rows[start:stop]:
            sliced = list(row[c1 : c2 + 1])
            while sliced and (sliced[-1] == "" or sliced[-1] is None):
                sliced.pop()
            out.append(sliced)
        return out or None

    def batch_update(self, spreadsheet_id: str, data: list, key_path=None):
        for item in data:
            self.updates.append((spreadsheet_id, item))
            tab, r1, c1, r2, c2 = self._parse(item["range"])
            rows = self._rows(spreadsheet_id, tab)
            values = item["values"]
            while len(rows) < r1:
                rows.append([])
            for offset, value_row in enumerate(values):
                target = rows[r1 - 1 + offset]
                for width, value in enumerate(value_row):
                    idx = c1 + width
                    while len(target) <= idx:
                        target.append("")
                    target[idx] = value
        return {"updatedCells": 1}

    def append_row_raw(self, spreadsheet_id: str, a1_range: str, row_values: list, key_path=None):
        tab, *_ = self._parse(a1_range)
        self.appends.append((spreadsheet_id, tab, list(row_values)))
        self._rows(spreadsheet_id, tab).append(list(row_values))
        return {"updates": {"updatedRange": f"{tab}!A1"}}

    # -- assertions -------------------------------------------------------
    def contributor_rows(self) -> list:
        return self._rows(MAIN, CONTRIB)

    def dedup_rows(self) -> list:
        return self._rows(OPS, DEDUP)


def _contrib_cell(row: int, col: int):
    rows = FS.contributor_rows()
    if row - 1 >= len(rows):
        return ""
    r = rows[row - 1]
    return r[col] if col < len(r) else ""


FS: FakeSheets


@pytest.fixture(autouse=True)
def _fake(monkeypatch):
    global FS
    FS = FakeSheets(
        {
            (MAIN, CONTRIB): [
                ["Name", "", "", "Email"],
                ["Kirsten Ritschel", "", "", "kirsten@example.com"],
            ],
            (OPS, DEDUP): [
                ["Update Id", "Submitted At", "Name", "Email", "Status", "Notes", "Processed At"],
            ],
        }
    )
    monkeypatch.setattr(ca, "sheets", FS)
    return FS


# ------------------------------------------------------------------ helpers


def test_text_and_cell_helpers():
    assert ca._text("=SUM(A1)") == "'=SUM(A1)"
    assert ca._text("+1") == "'+1"
    assert ca._text("-x") == "'-x"
    assert ca._text("@x") == "'@x"
    assert ca._text("plain") == "plain"
    assert ca._text(5) == 5
    assert ca._cell([], 3) == ""
    assert ca._cell(["a"], 0) == "a"
    assert ca._s(None) == ""
    assert ca._s(" x ") == "x"
    assert ca._q("New Contributor") == "'New Contributor'"
    assert ca._q("Bob's Tab") == "'Bob''s Tab'"


# ------------------------------------------------------------------ parse


def test_parse_ok():
    got = ca.parse(_event())
    assert got.name == "Aisha Rahman"
    assert got.email == "aisha@example.com"
    assert got.submitted_at == "2026-12-06"
    assert got.error == ""


def test_parse_missing_tag():
    assert ca.parse("hello there").error == "Missing event tag."


def test_parse_missing_name():
    got = ca.parse(_event(**{"Contributor Name": None}))
    assert got.error == "Missing - Contributor Name: line."


def test_parse_missing_email():
    got = ca.parse(_event(**{"Contributor Email": None}))
    assert got.error == "Missing - Contributor Email: line."
    assert got.name == "Aisha Rahman"


def test_parse_email_without_at():
    got = ca.parse(_event(**{"Contributor Email": "nope"}))
    assert got.error == 'Contributor Email does not contain "@".'
    assert got.submitted_at == "2026-12-06"


def test_parse_submitted_at_absent():
    got = ca.parse(_event(**{"Submitted At": None}))
    assert got.submitted_at == ""
    assert got.error == ""


# ------------------------------------------------------------------ dedup reads


def test_read_processed_update_ids():
    FS.dedup_rows().append(["U1", "", "", "", "added", "", ""])
    FS.dedup_rows().append(["", "", "", "", "", "", ""])
    FS.dedup_rows().append(["U2", "", "", "", "EDGAR CLAIMED", "", ""])
    got = ca.read_processed_update_ids()
    assert got == {"U1": "added", "U2": "edgar claimed"}


def test_read_processed_update_ids_empty_tab():
    FS.tabs[(OPS, DEDUP)] = []
    assert ca.read_processed_update_ids() == {}


def test_dedup_row_for():
    FS.dedup_rows().append(["U1", "", "N", "e@x.com", "added", "", ""])
    row, values = ca._dedup_row_for("U1")
    assert row == 2 and values[ca.D_STATUS] == "added"
    assert ca._dedup_row_for("NOPE") == (None, [])
    assert ca._dedup_row_for("") == (None, [])


def test_existing_names_and_emails():
    FS.contributor_rows().append(["", "", "", "residual-only@x.com"])
    assert ca.existing_names() == {"kirsten ritschel": 2}
    # A row with an empty column A still contributes its residual column-D email.
    assert ca.existing_emails() == {"kirsten@example.com": 2, "residual-only@x.com": 3}


def test_find_first_empty_contributor_row_takes_the_gap():
    FS.contributor_rows().append(["", "", "", "residual-only@x.com"])
    assert ca.find_first_empty_contributor_row() == 3
    assert len(FS.contributor_rows()) == 3


def test_find_first_empty_contributor_row_when_none_empty():
    FS.contributor_rows().append(["Someone", "", "", "someone@example.com"])
    assert ca.find_first_empty_contributor_row() == 4


# ------------------------------------------------------------------ claim / release


def test_claim_appends_a_claimed_dedup_row():
    ca.claim(nbase.IntakeMeta(text=_event(), update_id="U9", message_id="M9"))
    ss, tab, values = FS.appends[-1]
    assert (ss, tab) == (OPS, DEDUP)
    assert values[0] == "U9"
    assert values[ca.D_STATUS] == ca.CLAIMED
    assert values[ca.D_NAME] == "Aisha Rahman"


def test_claim_needs_an_update_id():
    with pytest.raises(nbase.NotApplicable):
        ca.claim(nbase.IntakeMeta(text=_event(), update_id="", message_id="M9"))


def test_claim_refuses_an_already_recorded_update():
    FS.dedup_rows().append(["U1", "", "", "", "added", "", ""])
    with pytest.raises(nbase.NotApplicable):
        ca.claim(nbase.IntakeMeta(text=_event(), update_id="U1", message_id="M9"))


def test_claim_text_guards_a_formula_name():
    ca.claim(
        nbase.IntakeMeta(
            text=_event(**{"Contributor Name": "=cmd|'/c calc'!A1"}),
            update_id="U7",
            message_id="M7",
        )
    )
    assert FS.appends[-1][2][ca.D_NAME] == "'=cmd|'/c calc'!A1"


def test_release_blanks_a_still_claimed_row():
    FS.dedup_rows().append(["U9", "", "N", "e@x.com", ca.CLAIMED, "", ""])
    ca.release(nbase.IntakeMeta(text=_event(), update_id="U9", message_id="M9"))
    assert FS.dedup_rows()[1] == [""] * ca.DEDUP_WIDTH


def test_release_never_hands_back_a_resolved_row():
    FS.dedup_rows().append(["U9", "", "N", "e@x.com", "added", "notes", ""])
    ca.release(nbase.IntakeMeta(text=_event(), update_id="U9", message_id="M9"))
    assert FS.dedup_rows()[1][ca.D_STATUS] == "added"


def test_release_with_no_row_is_a_noop():
    ca.release(nbase.IntakeMeta(text=_event(), update_id="MISSING", message_id="M9"))
    assert len(FS.dedup_rows()) == 1


def test_open_claims():
    FS.dedup_rows().append(["U1", "", "", "", ca.CLAIMED, "", ""])
    FS.dedup_rows().append(["", "", "", "", ca.CLAIMED, "", ""])
    FS.dedup_rows().append(["U2", "", "", "", "added", "", ""])
    assert ca.open_claims() == ["U1"]


# ------------------------------------------------------------------ handle

CTX = nbase.NativeContext


def _claim_row(update_id="U9", status=ca.CLAIMED):
    FS.dedup_rows().append([update_id, "", "", "", status, "", ""])
    return len(FS.dedup_rows())


def _ctx(text=None, update_id="U9"):
    return CTX(
        text=text if text is not None else _event(),
        flow=ca.FLOW,
        mode="on",
        dry_run=False,
        intake=nbase.IntakeMeta(text=_event(), update_id=update_id, message_id="M9"),
    )


def test_handle_dry_run_writes_nothing():
    plan = ca.handle(CTX(text=_event(), flow=ca.FLOW, mode="shadow", dry_run=True, intake=None))
    assert plan.outcome == "DRY_RUN" and plan.status == ca.ADDED
    assert FS.updates == [] and FS.appends == []


def test_handle_dry_run_reports_a_parse_error():
    plan = ca.handle(
        CTX(text="not an event", flow=ca.FLOW, mode="shadow", dry_run=True, intake=None)
    )
    assert plan.status == ca.PARSE_ERROR
    assert plan.reason == "Missing event tag."


def test_handle_without_intake_is_an_error():
    with pytest.raises(RuntimeError):
        ca.handle(CTX(text=_event(), flow=ca.FLOW, mode="on", dry_run=False, intake=None))


def test_handle_when_the_claim_row_is_gone():
    with pytest.raises(RuntimeError):
        ca.handle(_ctx(update_id="GONE"))


def test_handle_on_an_already_resolved_row_is_a_duplicate():
    _claim_row(status="added")
    plan = ca.handle(_ctx())
    assert plan.outcome == "DUPLICATE" and plan.status == "added"


def test_handle_parse_error_marks_the_row():
    _claim_row()
    plan = ca.handle(_ctx(text="[CONTRIBUTOR ADD EVENT]\n- nope"))
    assert plan.outcome == "PARSE_ERROR"
    assert FS.dedup_rows()[1][ca.D_STATUS] == ca.PARSE_ERROR
    assert FS.dedup_rows()[1][ca.D_NOTES] == "Missing - Contributor Name: line."
    assert FS.contributor_rows()[1] == ["Kirsten Ritschel", "", "", "kirsten@example.com"]


def test_handle_duplicate_name():
    _claim_row()
    plan = ca.handle(_ctx(text=_event(**{"Contributor Name": "kirsten ritschel"})))
    assert plan.outcome == "DUPLICATE"
    assert "already exists at row 2" in plan.reason
    assert FS.dedup_rows()[1][ca.D_STATUS] == ca.DUPLICATE
    assert len(FS.contributor_rows()) == 2


def test_handle_duplicate_email():
    _claim_row()
    plan = ca.handle(_ctx(text=_event(**{"Contributor Email": "Kirsten@Example.com"})))
    assert plan.outcome == "DUPLICATE"
    assert "already exists at row 2" in plan.reason
    assert len(FS.contributor_rows()) == 2


def test_handle_adds_to_the_first_empty_column_a_row():
    FS.contributor_rows().append(["", "", "", "residual-only@x.com"])
    _claim_row()
    plan = ca.handle(_ctx())
    assert plan.outcome == "PROCESSED"
    assert plan.contributor_row == 3
    assert _contrib_cell(3, ca.CA_NAME_COL) == "Aisha Rahman"
    assert _contrib_cell(3, ca.CA_EMAIL_COL) == "aisha@example.com"
    assert FS.dedup_rows()[1][ca.D_STATUS] == ca.ADDED
    assert "row 3" in FS.dedup_rows()[1][ca.D_NOTES]


def test_handle_reuses_the_gap_row_and_ratifies_it_over_the_residual():
    """Apps Script writes to the FIRST empty column-A row and its column-D write
    overwrites whatever residual sat there -- the gap row is REUSED, not skipped, and
    no fuller row below it is disturbed."""
    FS.contributor_rows().append(["", "", "", "residual-only@x.com"])  # row 3: the gap
    FS.contributor_rows().append(["Taken Name", "", "", "taken@example.com"])  # row 4
    _claim_row()
    plan = ca.handle(_ctx())
    assert plan.contributor_row == 3
    assert _contrib_cell(3, ca.CA_NAME_COL) == "Aisha Rahman"
    assert _contrib_cell(3, ca.CA_EMAIL_COL) == "aisha@example.com"
    assert _contrib_cell(4, ca.CA_NAME_COL) == "Taken Name"
    assert _contrib_cell(4, ca.CA_EMAIL_COL) == "taken@example.com"


def test_handle_never_writes_past_the_last_row():
    FS.contributor_rows().append(["Taken Name", "", "", "taken@example.com"])
    _claim_row()
    plan = ca.handle(_ctx())
    assert plan.contributor_row == 4
    assert len(FS.contributor_rows()) == 4


# ------------------------------------------------------------------ dedupe_key + spec


def test_dedupe_key_is_non_pii_and_stable():
    key = ca.dedupe_key(_event())
    assert len(key) == 16 and "aisha" not in key and "@" not in key
    assert key == ca.dedupe_key(_event(**{"Contributor Name": "AISHA RAHMAN"}))
    assert key != ca.dedupe_key(_event(**{"Contributor Email": "other@example.com"}))


def test_dedupe_key_empty_when_unparseable():
    assert ca.dedupe_key("total nonsense") == ""


def test_spec_replaces_only_the_contributor_add_action():
    spec = ca.SPEC
    assert spec.name == "contributor_add"
    assert spec.event_tags == ("[CONTRIBUTOR ADD EVENT]",)
    assert spec.spreadsheet_id == OPS
    assert spec.handler is ca.handle
    assert spec.claim is ca.claim and spec.release is ca.release
    assert spec.open_claims is ca.open_claims
    # The onboarding email is a SEPARATE Apps Script action this handler never calls.
    assert spec.replaces_actions == ("processContributorAddsFromTelegramChatLogs",)
    assert "sendOnboardingInvitation" not in spec.replaces_actions


def test_registry_carries_the_flow():
    assert "contributor_add" in nbase.REGISTRY
