"""KAN-314: [CONTRIBUTOR ADD EVENT] native port (contributor_add)."""

from __future__ import annotations

import re

import pytest

from truesight_dao_client.server.native import base as nbase
from truesight_dao_client.server.native import contributor_add as ca

OPS = ca.OPS_SHEET_ID
MAIN = ca.MAIN_LEDGER_ID
DEDUP = ca.DEDUP_TAB
CONTACTS = ca.CONTRIBUTORS_TAB


def _event(
    name="Ada Lovelace", email="ada@example.org", submitted="2026-12-23T10:00:00Z", tag=True
):
    lines = ["[CONTRIBUTOR ADD EVENT]"] if tag else ["hello"]
    if name is not None:
        lines.append(f"- Contributor Name: {name}")
    if email is not None:
        lines.append(f"- Contributor Email: {email}")
    if submitted is not None:
        lines.append(f"- Submitted At: {submitted}")
    lines += ["--------", "", "My Digital Signature: KEY", "", "Request Transaction ID: TX9"]
    return "\n".join(lines)


def _col(letters: str) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    return n - 1


_A1 = re.compile(r"^([A-Z]+)(\d*)(?::([A-Z]+)(\d*))?$")


class FakeSheets:
    def __init__(self):
        self.tables: dict = {}
        self.appends: list = []
        self.updates: list = []

    def table(self, sid, tab):
        return self.tables.setdefault((sid, tab), [])

    @staticmethod
    def _split(rng):
        tab, _, a1 = rng.rpartition("!")
        return tab.strip("'"), a1

    def get_values(self, sid, rng, key_path=None, **k):
        tab, a1 = self._split(rng)
        m = _A1.match(a1)
        c0 = _col(m.group(1))
        c1 = _col(m.group(3) or m.group(1))
        r0 = int(m.group(2) or 1)
        r1 = int(m.group(4)) if m.group(4) else None
        rows = self.table(sid, tab)[r0 - 1 : r1]
        return [list(r[c0 : c1 + 1]) for r in rows]

    def append_row_raw(self, sid, rng, row, key_path=None):
        tab, _ = self._split(rng)
        self.table(sid, tab).append(list(row))
        self.appends.append((sid, tab, list(row)))
        return {}

    def batch_update(self, sid, data, key_path=None):
        for d in data:
            tab, a1 = self._split(d["range"])
            m = _A1.match(a1)
            r, c = int(m.group(2)), _col(m.group(1))
            t = self.table(sid, tab)
            while len(t) < r:
                t.append([])
            row = t[r - 1]
            for j, v in enumerate(d["values"][0]):
                while len(row) <= c + j:
                    row.append("")
                row[c + j] = v
            self.updates.append((sid, tab, a1, list(d["values"][0])))
        return {}

    quoted_prefix = staticmethod(lambda tab: "'" + tab + "'")


@pytest.fixture
def fs(monkeypatch):
    f = FakeSheets()
    for name in ("get_values", "append_row_raw", "batch_update", "quoted_prefix"):
        monkeypatch.setattr(ca.sheets, name, getattr(f, name))
    monkeypatch.setattr(ca, "_now", lambda: "2026-12-23T12:00:00.000Z")
    f.table(OPS, DEDUP).append(["Telegram Update ID"])
    f.table(MAIN, CONTACTS).extend(
        [
            ["Contributors"],
            ["Gary Teh", "", "", "gary@example.org"],
            ["Contributor Name", "", "", "Email"],
            ["Kirsten Ritschel", "", "", "kirsten@example.org"],
        ]
    )
    return f


def _meta(text=None, uid="U1"):
    return nbase.IntakeMeta(text=_event() if text is None else text, update_id=uid, message_id="M1")


def _ctx(text=None, dry=False, intake="default"):
    text = _event() if text is None else text
    meta = _meta(text) if intake == "default" else intake
    return nbase.NativeContext(
        text=text, flow=ca.FLOW, mode="shadow" if dry else "on", dry_run=dry, intake=meta
    )


# ------------------------------------------------------------------ parse


def test_parse_ok():
    p = ca.parse(_event())
    assert (p.name, p.email, p.submitted_at, p.error) == (
        "Ada Lovelace",
        "ada@example.org",
        "2026-12-23T10:00:00Z",
        "",
    )


def test_parse_strips_cr():
    p = ca.parse(_event().replace("\n", "\r\n"))
    assert p.email == "ada@example.org" and not p.error


@pytest.mark.parametrize(
    "text,error,name,email",
    [
        (_event(tag=False), "Missing event tag.", "", ""),
        ("", "Missing event tag.", "", ""),
        (_event(name=None), "Missing - Contributor Name: line.", "", ""),
        (_event(email=None), "Missing - Contributor Email: line.", "Ada Lovelace", ""),
        (_event(email="nope"), 'Contributor Email does not contain "@".', "Ada Lovelace", "nope"),
    ],
)
def test_parse_errors(text, error, name, email):
    p = ca.parse(text)
    assert (p.error, p.name, p.email) == (error, name, email)


def test_parse_submitted_optional():
    assert ca.parse(_event(submitted=None)).submitted_at == ""


# ------------------------------------------------------------------ helpers


def test_text_guard():
    assert ca._text("=HYPERLINK(1)") == "'=HYPERLINK(1)"
    assert ca._text("+1") == "'+1"
    assert ca._text("Ada") == "Ada"
    assert ca._text(5) == 5


def test_cell_and_s():
    assert ca._cell(["a"], 3) == "" and ca._cell([None], 0) == "" and ca._cell(["x"], 0) == "x"
    assert ca._s(None) == "" and ca._s(" a ") == "a"


def test_now_shape():
    assert re.match(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$", ca._now())


def test_dedupe_key():
    assert ca.dedupe_key(_event()) == "TX9"
    assert ca.dedupe_key("nothing") == ""
    assert ca.dedupe_key(None) == ""


# ------------------------------------------------------------------ directory / plan


def test_directory_first_empty_gap(fs):
    fs.table(MAIN, CONTACTS).append(["", "residual", "", ""])
    fs.table(MAIN, CONTACTS).append(["Later Person", "", "", "later@example.org"])
    d = ca.read_directory()
    assert d.first_empty == 5
    assert d.names["later person"] == 6 and d.emails["later@example.org"] == 6


def test_directory_appends_after_last(fs):
    d = ca.read_directory()
    assert d.first_empty == 5  # rows 2-4 hold data -> row 5
    assert d.names["gary teh"] == 2


def test_directory_empty_sheet(fs):
    fs.tables[(MAIN, CONTACTS)] = [["title"]]
    assert ca.read_directory().first_empty == 2


def test_directory_none(fs, monkeypatch):
    monkeypatch.setattr(ca.sheets, "get_values", lambda *a, **k: None)
    assert ca.read_directory() == ca.Directory({}, {}, 2)


def test_plan_duplicate_name_and_email(fs):
    d = ca.read_directory()
    p = ca.plan_for(ca.parse(_event(name=" kirsten ritschel ")), d)
    assert p.status == "duplicate" and "already exists at row 4" in p.notes and "name" in p.notes
    p = ca.plan_for(ca.parse(_event(email="KIRSTEN@example.org")), d)
    assert p.status == "duplicate" and p.notes.startswith('Contributor email "KIRSTEN@example.org"')


def test_plan_parse_error(fs):
    p = ca.plan_for(ca.parse(_event(email="x")), ca.read_directory())
    assert (p.outcome, p.status) == ("REJECTED", "parse_error")


def test_plan_added(fs):
    p = ca.plan_for(ca.parse(_event()), ca.read_directory())
    assert (p.status, p.contributor_row) == ("added", 5)
    assert p.notes == "Added to Contributors contact information row 5."


# ------------------------------------------------------------------ claim / release / open


def test_claim_appends_claim_row(fs):
    ca.claim(_meta())
    sid, tab, row = fs.appends[-1]
    assert (sid, tab) == (OPS, DEDUP)
    assert row == [
        "U1",
        "2026-12-23T10:00:00Z",
        "Ada Lovelace",
        "ada@example.org",
        ca.CLAIMED,
        "",
        "2026-12-23T12:00:00.000Z",
    ]
    assert ca.open_claims() == ["U1"]


def test_claim_guards_formula(fs):
    ca.claim(_meta(_event(name="=IMPORTXML(1)")))
    assert fs.appends[-1][2][2] == "'=IMPORTXML(1)"


def test_claim_unparseable_still_claims(fs):
    ca.claim(_meta(_event(email="bad")))
    assert fs.appends[-1][2][4] == ca.CLAIMED


def test_claim_no_update_id(fs):
    with pytest.raises(nbase.NotApplicable):
        ca.claim(_meta(uid=" "))


def test_claim_already_seen(fs):
    fs.table(OPS, DEDUP).append(["U1", "", "", "", "added"])
    with pytest.raises(nbase.NotApplicable):
        ca.claim(_meta())
    assert fs.appends == []


def test_release_blanks_open_claim(fs):
    ca.claim(_meta())
    ca.release(_meta())
    assert fs.table(OPS, DEDUP)[1] == [""] * 7
    assert ca.open_claims() == []


def test_release_picks_last_claim(fs):
    fs.table(OPS, DEDUP).append(["U1", "", "", "", ca.CLAIMED])
    fs.table(OPS, DEDUP).append(["U2", "", "", "", ca.CLAIMED])
    fs.table(OPS, DEDUP).append(["U1", "", "", "", ca.CLAIMED])
    ca.release(_meta())
    assert fs.updates[-1][2] == "A4:G4"


def test_release_never_resolved(fs):
    fs.table(OPS, DEDUP).append(["U1", "", "", "", "added"])
    ca.release(_meta())
    assert fs.updates == []


def test_open_claims_skips_blank_ids(fs):
    fs.table(OPS, DEDUP).append(["", "", "", "", ca.CLAIMED])
    fs.table(OPS, DEDUP).append(["U7", "", "", "", "duplicate"])
    assert ca.open_claims() == []


def test_dedup_rows_none(monkeypatch):
    monkeypatch.setattr(ca.sheets, "get_values", lambda *a, **k: None)
    monkeypatch.setattr(ca.sheets, "quoted_prefix", lambda t: t)
    assert ca.open_claims() == []


# ------------------------------------------------------------------ handle


def test_handle_dry_run_writes_nothing(fs):
    plan = ca.handle(_ctx(dry=True, intake=None))
    assert plan.status == "added" and fs.updates == [] and fs.appends == []


def test_handle_adds_contributor(fs):
    ca.claim(_meta())
    plan = ca.handle(_ctx())
    assert plan.outcome == "ADDED"
    assert fs.table(MAIN, CONTACTS)[4][:4] == ["Ada Lovelace", "", "", "ada@example.org"]
    audit = fs.table(OPS, DEDUP)[1]
    assert audit[4] == "added" and audit[5] == "Added to Contributors contact information row 5."
    assert ca.open_claims() == []


def test_handle_formula_guarded_on_contacts(fs):
    text = _event(name="@Ada")
    ca.claim(_meta(text))
    ca.handle(_ctx(text))
    assert fs.table(MAIN, CONTACTS)[4][0] == "'@Ada"


def test_handle_duplicate_records_without_writing_contacts(fs):
    text = _event(name="Gary Teh", email="new@example.org")
    ca.claim(_meta(text))
    plan = ca.handle(_ctx(text))
    assert plan.status == "duplicate"
    assert all(u[1] != CONTACTS for u in fs.updates)
    assert fs.table(OPS, DEDUP)[1][4] == "duplicate"


def test_handle_parse_error_recorded(fs):
    text = _event(email=None)
    ca.claim(_meta(text))
    plan = ca.handle(_ctx(text))
    assert plan.status == "parse_error"
    assert fs.table(OPS, DEDUP)[1][5] == "Missing - Contributor Email: line."


def test_handle_needs_intake(fs):
    with pytest.raises(RuntimeError, match="no intake"):
        ca.handle(_ctx(intake=None))


def test_handle_claim_gone(fs):
    with pytest.raises(RuntimeError, match="is gone"):
        ca.handle(_ctx())


def test_handle_destination_guard(fs, monkeypatch):
    ca.claim(_meta())
    real = fs.get_values

    def racing(sid, rng, key_path=None, **k):
        if rng.endswith("!A5:D5"):
            return [["Someone Else"]]
        return real(sid, rng, key_path, **k)

    monkeypatch.setattr(ca.sheets, "get_values", racing)
    with pytest.raises(RuntimeError, match="no longer empty"):
        ca.handle(_ctx())
    assert ca.open_claims() == ["U1"]


def test_handle_destination_guard_email_only(fs, monkeypatch):
    ca.claim(_meta())
    real = fs.get_values

    def racing(sid, rng, key_path=None, **k):
        if rng.endswith("!A5:D5"):
            return [["", "", "", "x@example.org"]]
        return real(sid, rng, key_path, **k)

    monkeypatch.setattr(ca.sheets, "get_values", racing)
    with pytest.raises(RuntimeError, match="no longer empty"):
        ca.handle(_ctx())


def test_handle_destination_read_empty(fs, monkeypatch):
    ca.claim(_meta())
    real = fs.get_values

    def blank(sid, rng, key_path=None, **k):
        if rng.endswith("!A5:D5"):
            return []
        return real(sid, rng, key_path, **k)

    monkeypatch.setattr(ca.sheets, "get_values", blank)
    assert ca.handle(_ctx()).status == "added"


def test_handle_destination_read_none(fs, monkeypatch):
    ca.claim(_meta())
    real = fs.get_values

    def none(sid, rng, key_path=None, **k):
        if rng.endswith("!A5:D5"):
            return None
        return real(sid, rng, key_path, **k)

    monkeypatch.setattr(ca.sheets, "get_values", none)
    assert ca.handle(_ctx()).status == "added"


# ------------------------------------------------------------------ registration


def test_spec_registered():
    spec = nbase.REGISTRY[ca.FLOW]
    assert spec.event_tags == (ca.TAG,)
    assert spec.replaces_actions == ("processContributorAddsFromTelegramChatLogs",)
    assert (
        spec.claim is ca.claim and spec.release is ca.release and spec.open_claims is ca.open_claims
    )


def test_directory_name_without_email(fs):
    fs.table(MAIN, CONTACTS).append(["No Email Person"])
    d = ca.read_directory()
    assert d.names["no email person"] == 5 and 5 not in d.emails.values()


def test_directory_first_empty_is_the_first_of_two_gaps(fs):
    fs.table(MAIN, CONTACTS).extend([[""], ["", "", "", ""], ["Z"]])
    assert ca.read_directory().first_empty == 5
