"""[KAN-318] tests for the native [MEDIA RETRACTION EVENT] flow."""

from __future__ import annotations

import re

import pytest

from truesight_dao_client.server.native import media_retraction as mr
from truesight_dao_client.server.native.base import (
    REGISTRY,
    IntakeMeta,
    NativeContext,
    NotApplicable,
    Submitter,
)
from truesight_dao_client.server.sheets import base as real_sheets

MSG, UPD = "Edgar_M99", "Edgar_U99"
HEADER = ["Plot ID", "Farm ID", "Status", "Owner", "Media", "Farmer"]
U1, U2 = "https://x/a.jpg", "https://x/b.jpg"
GOV = Submitter(name="Gary", email="g@example.com", is_governor=True)
FARMER = Submitter(name="Ana Silva", email="a@example.com")
OTHER = Submitter(name="Mo", email="m@example.com")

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
        "Plot ID": "PL-003",
        "Media URLs": f"{U1}, ,{U2}",
        "Reason": "wrong farm",
        "Retractor Email": "gary@example.com",
        "Retraction Source": "Sentinel",
    }
    fields.update(over)
    body = "\n".join(f"- {k}: {v}" for k, v in fields.items() if v is not None)
    return f"{mr.TAG}\r\n{body}\n--------\nMy Digital Signature: PK\nRequest Transaction ID: RTX\n"


class FakeSheets:
    quoted_prefix = staticmethod(real_sheets.quoted_prefix)

    def __init__(self):
        self.tabs = {
            mr.TRACKING_TAB: [list(mr.TRACKING_HEADERS)],
            mr.PLOTS_TAB: [
                list(HEADER),
                ["PL-002", "F1", "verified", "", U1],
                ["pl-003", "F1", "verified", "Ana Silva", "", "Ana Silva"],
            ],
            mr.CHAT_LOGS_TAB: [["Update ID"], [UPD, "", "", MSG] + [""] * 14 + ["NO", "FALSE"]],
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
        assert sid == mr.SHEET_ID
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
            row = self.tabs[tab][r1 - 1]
            vals = item["values"][0]
            while len(row) < c1 + len(vals):
                row.append("")
            for dc, v in enumerate(vals):
                row[c1 + dc] = v


@pytest.fixture
def fs(monkeypatch):
    fake = FakeSheets()
    monkeypatch.setattr(mr, "sheets", fake)
    return fake


def meta(text, message_id=MSG):
    return IntakeMeta(text=text, update_id=UPD, message_id=message_id)


def ctx(text, submitter=GOV, dry_run=False, intake=True):
    return NativeContext(
        text=text,
        flow=mr.FLOW,
        mode="on",
        dry_run=dry_run,
        intake=meta(text) if intake else None,
        submitter=submitter,
    )


def tracking(fs):
    return fs.tabs[mr.TRACKING_TAB]


def plot(fs):
    return fs.tabs[mr.PLOTS_TAB][2]


def run(fs, text, **kw):
    mr.claim(meta(text))
    return mr.handle(ctx(text, **kw))


# --------------------------------------------------------------------------- helpers + parse


def test_helpers():
    assert mr._cell([None], 0) == "" and mr._cell([], 1) == ""
    assert mr._text("=X") == "'=X" and mr._text(3) == 3
    assert re.match(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$", mr._now())
    assert mr._col_letter(0) == "A" and mr._col_letter(26) == "AA"
    assert mr._header_index(["Plot", "Media URLs x"], ("media urls",)) == 1
    assert mr._header_index(["a"], ("b",)) == -1


def test_parse():
    p = mr.parse(event())
    assert p.plot_id == "PL-003" and p.media_urls == (U1, U2) and p.reason == "wrong farm"
    assert (
        p.retraction_source == "Sentinel"
        and p.public_signature == "PK"
        and p.transaction_id == "RTX"
    )
    empty = mr.parse(f"{mr.TAG}\n- Plot ID:\n- Reason: x\n")
    assert empty.plot_id == "" and empty.media_urls == () and empty.public_signature == ""


# --------------------------------------------------------------------------- gate


def test_gate(fs):
    header, rows = mr.read_plots()
    ana_plot = rows[1]
    assert mr.gate_status(ctx(event()), header, ana_plot) == mr.PROCESSED
    assert mr.gate_status(ctx(event(), submitter=FARMER), header, ana_plot) == mr.PROCESSED
    assert mr.gate_status(ctx(event(), submitter=FARMER), header, rows[0]) == mr.PENDING_GOVERNOR
    assert mr.gate_status(ctx(event(), submitter=OTHER), header, ana_plot) == mr.PENDING_GOVERNOR
    assert mr.gate_status(ctx(event(), submitter=None), header, ana_plot) == mr.PENDING_GOVERNOR
    assert (
        mr.gate_status(ctx(event(), submitter=FARMER), ["Plot ID", "Farmer"], ["PL", "Ana Silva"])
        == mr.PROCESSED
    )
    assert (
        mr.gate_status(ctx(event(), submitter=FARMER), ["Plot ID"], ["PL"]) == mr.PENDING_GOVERNOR
    )
    fs.tabs[mr.CHAT_LOGS_TAB][1][19] = "TRUE"
    assert mr.gate_status(ctx(event(), submitter=None), header, []) == mr.PROCESSED
    fs.tabs[mr.CHAT_LOGS_TAB][1][19] = ""
    fs.tabs[mr.CHAT_LOGS_TAB][1][18] = "yes"
    assert mr.authorized(ctx(event(), submitter=OTHER))
    assert mr.authorized(ctx(event(), submitter=None, intake=False)) is False
    assert mr._chat_row("") == [] and mr._chat_row("nope") == []


# --------------------------------------------------------------------------- plan


def test_plan_retraction():
    rows = [["PL-1", "F9", "ok", "", U1, ""]]
    plan = mr.plan_media_retraction("f9", (U1, "", U2), HEADER, rows)  # farm id match
    assert plan.row_found and plan.plot_row == 2 and plan.invalidated == (U1, U2)
    assert plan.header_cells == ((6, "Invalidated Media"),)
    assert plan.cells == ((6, f"{U1}, {U2}"),) and plan.status_set is False
    header = HEADER + ["Invalidated Media"]
    again = mr.plan_media_retraction("PL-1", (U1,), header, [rows[0] + [U1]])
    assert again.invalidated == () and again.cells == ()
    bare = mr.plan_media_retraction("PL-2", (U2,), header, [["PL-2", "", "ok", "", "", "", ""]])
    assert bare.cells == ((6, U2), (2, "needs_revision")) and bare.status_set
    no_status = mr.plan_media_retraction("PL-2", (U2,), ["Plot ID", "Media"], [["PL-2", ""]])
    assert no_status.status_set is False


@pytest.mark.parametrize(
    "plot_id, header, rows",
    [
        ("", HEADER, []),
        ("PL-1", [], []),
        ("PL-1", ["Name"], [["PL-1"]]),
        ("PL-9", HEADER, [["PL-1"]]),
    ],
)
def test_plan_not_found(plot_id, header, rows):
    assert mr.plan_media_retraction(plot_id, (U1,), header, rows).row_found is False


def test_plan_without_farm_column():
    assert mr.plan_media_retraction("PL-1", (U1,), ["Plot ID"], [["x"], ["PL-1"]]).plot_row == 3


def test_read_plots_empty(fs):
    fs.tabs[mr.PLOTS_TAB] = []
    assert mr.read_plots() == ([], [])


# --------------------------------------------------------------------------- handle


def test_handle_governor_retracts_in_one_batch(fs):
    res = run(fs, event())
    assert res["status"] == mr.PROCESSED and res["invalidated"] == [U1, U2] and res["plot_row"] == 3
    assert fs.tabs[mr.PLOTS_TAB][0][6] == "Invalidated Media"
    assert plot(fs)[6] == f"{U1}, {U2}" and plot(fs)[2] == "needs_revision"
    trk = tracking(fs)[1]
    assert trk[:8] == [
        UPD,
        MSG,
        "PL-003",
        f"{U1}, {U2}",
        "wrong farm",
        "gary@example.com",
        "sentinel",
        mr.PROCESSED,
    ]
    assert len(fs.batches) == 1 and mr.open_claims() == []
    mr.release(meta(event()))  # completed: untouched
    assert tracking(fs)[1][7] == mr.PROCESSED


def test_handle_typed_sentinel_source_is_not_authority(fs):
    res = run(fs, event(), submitter=OTHER)
    assert res["status"] == mr.PENDING_GOVERNOR and res["invalidated"] == []
    assert plot(fs)[2] == "verified" and tracking(fs)[1][7] == mr.PENDING_GOVERNOR
    assert len(fs.batches[0]) == 1  # only the tracking row


def test_handle_plot_farmer_retracts_own_plot(fs):
    assert run(fs, event(), submitter=FARMER)["status"] == mr.PROCESSED


def test_handle_plot_not_found(fs):
    text = event(**{"Plot ID": "PL-404"})
    mr.claim(meta(text))
    tracking(fs).append([UPD, "later", "PL-1", "", "", "", "", mr.PROCESSED, "T"])
    assert mr.handle(ctx(text))["status"] == mr.PLOT_NOT_FOUND
    assert mr.handle(ctx(text, submitter=OTHER, dry_run=True))["status"] == mr.PENDING_GOVERNOR


def test_handle_skip_blanks_a_stray_claim(fs):
    text = event(Reason=None)
    tracking(fs).append(["", MSG, "", "", "", "", "", mr.CLAIMED, ""])
    assert mr.handle(ctx(text))["status"] == mr.SKIPPED and tracking(fs)[1] == [""] * 9


def test_handle_dry_run_and_errors(fs):
    assert mr.handle(ctx(event(), dry_run=True))["status"] == mr.PROCESSED and fs.batches == []
    with pytest.raises(RuntimeError, match="no intake meta"):
        mr.handle(ctx(event(), intake=False))
    with pytest.raises(RuntimeError, match="is gone"):
        mr.handle(ctx(event()))


# --------------------------------------------------------------------------- claim / release


def test_claim_refusals(fs):
    with pytest.raises(NotApplicable, match="no message id"):
        mr.claim(meta(event(), message_id=""))
    with pytest.raises(NotApplicable, match="missing Plot ID"):
        mr.claim(meta(event(**{"Media URLs": " , "})))
    mr.claim(meta(event()))
    assert mr.open_claims() == [MSG]
    with pytest.raises(NotApplicable, match="already on"):
        mr.claim(meta(event()))


def test_release(fs):
    mr.release(meta(event()))  # nothing to release
    mr.claim(meta(event()))
    tracking(fs).append(["", MSG, "x", "", "", "", "", mr.CLAIMED, ""])  # not bare
    tracking(fs).append(["", "other", "", "", "", "", "", mr.CLAIMED, ""])
    tracking(fs).append(["", "", "", "", "", "", "", mr.CLAIMED, ""])
    mr.release(meta(event()))
    assert tracking(fs)[1] == [""] * 9 and tracking(fs)[2][2] == "x"
    assert mr.open_claims() == [MSG, "other"]


def test_dedupe_key_and_spec():
    assert mr.dedupe_key(event()) == "PL-003"
    spec = REGISTRY[mr.FLOW]
    assert spec is mr.SPEC and spec.claim is mr.claim and spec.release is mr.release
    assert spec.replaces_actions == ("processMediaRetractionFromTelegramChatLogs",)
