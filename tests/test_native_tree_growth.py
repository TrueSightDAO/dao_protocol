"""[KAN-318] tests for the native [TREE GROWTH MONITORING EVENT] flow."""

from __future__ import annotations

import re

import pytest

from truesight_dao_client.server.native import tree_growth as tg
from truesight_dao_client.server.native.base import (
    REGISTRY,
    IntakeMeta,
    NativeContext,
    NotApplicable,
    Submitter,
)
from truesight_dao_client.server.sheets import base as real_sheets

MSG, UPD, QR = "Edgar_M88", "Edgar_U88", "AGL13_TREE_7"
TREE_LAT, TREE_LNG = -3.0943902, -52.0959313

_A1 = re.compile(
    r"^'(?P<tab>(?:[^']|'')+)'!(?P<c1>[A-Z]+)(?P<r1>\d*)(?::(?P<c2>[A-Z]+)(?P<r2>\d*))?$"
)


def _col(letters):
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    return n - 1


def event(**over) -> str:
    fields = {
        "Tree ID": QR,
        "Species": "Theobroma cacao",
        "DBH (cm)": "4.2",
        "Latitude": str(TREE_LAT),
        "Longitude": str(TREE_LNG),
        "Measured At": "2026-09-02T20:30:58Z",
        "Close-up Photo URL": "https://x/close.jpg",
        "Context Photo URL": "https://x/ctx.jpg",
        "Analysis Commit URL": "=HYPERLINK(1)",
    }
    fields.update(over)
    body = "\n".join(f"- {k}: {v}" for k, v in fields.items() if v is not None)
    return f"\ufeff{tg.TAG}\r\n{body}\n--------\nMy Digital Signature: PK\nRequest Transaction ID: RTX9\n"


def tree_row(qr=QR, lat=TREE_LAT, lng=TREE_LNG, status="planted"):
    row = [""] * 18
    row[3], row[10], row[11], row[12], row[13], row[17] = "SM-MSG-1", lat, lng, status, "cacao", qr
    return row


class FakeSheets:
    quoted_prefix = staticmethod(real_sheets.quoted_prefix)

    def __init__(self):
        self.tabs = {
            tg.TRACKING_TAB: [list(tg.TRACKING_HEADERS)],
            tg.SUNMINT_TAB: [["hdr"], tree_row("OTHER"), tree_row()],
            tg.CHAT_LOGS_TAB: [["Update ID"], [UPD, "", "", MSG] + [""] * 14 + ["NO", "FALSE"]],
        }
        self.batches = []

    @staticmethod
    def _parse(rng):
        m = _A1.match(rng)
        assert m, rng
        c1 = _col(m["c1"])
        r1 = int(m["r1"]) if m["r1"] else 1
        c2 = _col(m["c2"]) if m["c2"] else c1
        r2 = int(m["r2"]) if m["r2"] else (r1 if not m["c2"] else None)
        return m["tab"], c1, r1, c2, r2

    def get_values(self, sid, rng, *a, **k):
        assert sid == tg.SHEET_ID
        tab, c1, r1, c2, r2 = self._parse(rng)
        grid = self.tabs[tab]
        last = len(grid) if r2 is None else min(r2, len(grid))
        return [list(row[c1 : c2 + 1]) for row in grid[r1 - 1 : last]] or None

    def append_row_raw(self, sid, rng, row, *a, **k):
        self.tabs[self._parse(rng)[0]].append(list(row))

    def batch_update(self, sid, data, *a, **k):
        self.batches.append([d["range"] for d in data])
        for item in data:
            tab, c1, r1, _c2, _r2 = self._parse(item["range"])
            grid = self.tabs[tab]
            row = grid[r1 - 1]
            vals = item["values"][0]
            while len(row) < c1 + len(vals):
                row.append("")
            for dc, v in enumerate(vals):
                row[c1 + dc] = v


@pytest.fixture
def fs(monkeypatch):
    fake = FakeSheets()
    monkeypatch.setattr(tg, "sheets", fake)
    return fake


def meta(text, message_id=MSG):
    return IntakeMeta(text=text, update_id=UPD, message_id=message_id, contributor_name="Gary Teh")


def ctx(text, submitter=None, dry_run=False, intake=True):
    return NativeContext(
        text=text,
        flow=tg.FLOW,
        mode="on",
        dry_run=dry_run,
        intake=meta(text) if intake else None,
        submitter=submitter,
    )


def tracking(fs):
    return fs.tabs[tg.TRACKING_TAB]


def run(fs, text, **kw):
    tg.claim(meta(text))
    return tg.handle(ctx(text, **kw))


# --------------------------------------------------------------------------- helpers + parse


def test_helpers():
    assert tg._cell([None], 0) == "" and tg._cell([], 1) == ""
    assert tg._text("=X") == "'=X" and tg._text("-52.09") == "-52.09" and tg._text("-x") == "'-x"
    assert tg._text("+1e3") == "+1e3" and tg._text(4) == 4
    assert re.match(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$", tg._now())
    assert tg._col_letter(17) == "R" and tg._col_letter(26) == "AA"
    assert tg._num("1.5") == 1.5 and tg._num("x") is None and tg._num(None) is None
    assert tg.normalize("a\u2013b\u00a0c\rd") == "a-b c\nd"


def test_parse():
    p = tg.parse(event(**{"Species": "Cacao \u2014 criollo"}))
    assert p.tree_id == QR and p.dbh == "4.2" and p.species == "Cacao - criollo"
    assert p.public_signature == "PK" and p.request_transaction_id == "RTX9"
    empty = tg.parse(f"{tg.TAG}\n- Tree ID:\n- Species: x\n")
    assert (
        empty.tree_id == "" and empty.public_signature == "" and empty.request_transaction_id == ""
    )


def test_haversine():
    assert tg.haversine_km(0, 0, 0, 0) == 0
    assert round(tg.haversine_km(0, 0, 0, 1), 1) == 111.2


def test_find_tree():
    rows = [["hdr"], tree_row(lat="x"), tree_row("Q2")]
    assert tg.find_tree("", rows) is None and tg.find_tree("nope", rows) is None
    t = tg.find_tree(QR, rows)
    assert t.row == 2 and t.lat is None and t.status == "PLANTED" and t.species == "cacao"
    assert tg.find_tree("SM-MSG-1", rows).row == 2  # col D match


# --------------------------------------------------------------------------- authority + gates


def test_operator_paths(fs):
    assert tg.is_operator(ctx(event())) is False
    assert tg.is_operator(ctx(event(), submitter=Submitter(name="G", email="g", is_governor=True)))
    assert tg.is_operator(ctx(event(), intake=False)) is False
    fs.tabs[tg.CHAT_LOGS_TAB][1][19] = "true"
    assert tg.is_operator(ctx(event()))
    fs.tabs[tg.CHAT_LOGS_TAB][1][19] = ""
    fs.tabs[tg.CHAT_LOGS_TAB][1][18] = "YES"
    assert tg.is_operator(ctx(event()))
    assert tg.chat_log_authority("unknown") == (False, False)
    fs.tabs[tg.CHAT_LOGS_TAB] = [["hdr"]]
    assert tg.chat_log_authority(MSG) == (False, False)


def test_plan_gates():
    near = tg.TreeRef(row=3, lat=TREE_LAT, lng=TREE_LNG, status="")
    p = tg.parse(event())
    assert tg.plan_for(tg.parse(event(**{"Tree ID": None})), near, False).skip == "missing Tree ID"
    assert (
        tg.plan_for(tg.parse(event(**{"DBH (cm)": None})), near, False).skip == "missing DBH (cm)"
    )
    assert (
        tg.plan_for(p, tg.TreeRef(row=3, lat=None, lng=None, status="INVALID"), True).skip
        == "tree INVALID"
    )
    far = tg.TreeRef(row=3, lat=TREE_LAT + 1, lng=TREE_LNG, status="")
    assert tg.plan_for(p, far, False).skip.startswith("TOO FAR (111.")
    assert tg.plan_for(p, far, True).outcome == tg.PROCESSED  # operators exempt
    assert tg.plan_for(tg.parse(event(Latitude="n/a")), far, False).outcome == tg.PROCESSED
    assert (
        tg.plan_for(p, tg.TreeRef(row=3, lat=None, lng=1.0, status=""), False).outcome
        == tg.PROCESSED
    )
    assert tg.plan_for(p, None, False).outcome == tg.PROCESSED
    plan = tg.plan_for(p, near, False)
    assert plan.outcome == tg.PROCESSED and plan.distance_km < 0.001


# --------------------------------------------------------------------------- handle


def test_handle_processes_in_one_batch(fs):
    plan = run(fs, event())
    assert plan.outcome == tg.PROCESSED
    row = tracking(fs)[1]
    assert row[:5] == [UPD, MSG, QR, "Theobroma cacao", "4.2"]
    assert row[7:9] == [str(TREE_LAT), str(TREE_LNG)] and row[12] == "'=HYPERLINK(1)"
    assert row[14:17] == ["PK", "Gary Teh", tg.PROCESSED] and row[5] == row[6] == row[13] == ""
    assert len(fs.batches) == 1 and tg.open_claims() == []
    tg.release(meta(event()))  # completed: untouched
    assert tracking(fs)[1][16] == tg.PROCESSED


def test_handle_skip_blanks_the_claim(fs):
    fs.tabs[tg.SUNMINT_TAB][2] = tree_row(status="invalid")
    plan = run(fs, event())
    assert plan.skip == "tree INVALID" and tracking(fs)[1] == [""] * 18


def test_handle_dry_run_and_errors(fs):
    assert tg.handle(ctx(event(), dry_run=True)).outcome == tg.PROCESSED and fs.batches == []
    assert tg.handle(ctx(event(), dry_run=True, intake=False)).outcome == tg.PROCESSED
    with pytest.raises(RuntimeError, match="no intake meta"):
        tg.handle(ctx(event(), intake=False))
    with pytest.raises(RuntimeError, match="is gone"):
        tg.handle(ctx(event()))


# --------------------------------------------------------------------------- claim / release


def test_claim_refusals(fs):
    with pytest.raises(NotApplicable, match="no message id"):
        tg.claim(meta(event(), message_id=""))
    with pytest.raises(NotApplicable, match="missing Tree ID"):
        tg.claim(meta(event(**{"DBH (cm)": None})))
    tg.claim(meta(event()))
    assert tg.open_claims() == [MSG]
    with pytest.raises(NotApplicable, match="already on"):
        tg.claim(meta(event()))


def test_release(fs):
    tg.release(meta(event()))  # nothing to release
    tg.claim(meta(event()))
    tracking(fs).append(["", MSG, "x"] + [""] * 13 + [tg.CLAIMED, ""])  # not bare
    tracking(fs).append(["", "other"] + [""] * 14 + [tg.CLAIMED, ""])
    tracking(fs).append(["", "", ""] + [""] * 13 + [tg.CLAIMED, ""])
    tg.release(meta(event()))
    assert tracking(fs)[1] == [""] * 18 and tracking(fs)[2][2] == "x"
    assert tg.open_claims() == [MSG, "other"]


def test_claimed_row_skips_other_rows(fs):
    tg.claim(meta(event()))
    tracking(fs).append([UPD, "later", QR] + [""] * 13 + [tg.PROCESSED, "T"])
    assert tg._claimed_row(MSG) == 2


def test_dedupe_key_and_spec():
    assert tg.dedupe_key(event()) == "RTX9" and tg.dedupe_key("x") == ""
    spec = REGISTRY[tg.FLOW]
    assert spec is tg.SPEC and spec.claim is tg.claim and spec.release is tg.release
    assert spec.replaces_actions == ("processTreeGrowthMonitoringFromTelegramChatLogs",)
