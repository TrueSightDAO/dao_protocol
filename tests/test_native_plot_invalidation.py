"""[KAN-318] tests for the native [PLOT INVALIDATION EVENT] flow."""

from __future__ import annotations

import re

import pytest

from truesight_dao_client.server.native import plot_invalidation as pi
from truesight_dao_client.server.native.base import (
    REGISTRY,
    IntakeMeta,
    NativeContext,
    NotApplicable,
    Submitter,
)
from truesight_dao_client.server.sheets import base as real_sheets

MSG, UPD = "Edgar_M77", "Edgar_U77"
PLOTS_HEADER = ["Plot ID", "Farm ID", "Status", "Notes"]
GOV = Submitter(name="Gary", email="g@example.com", is_governor=True)
MEMBER = Submitter(name="Mo", email="m@example.com")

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
        "Reason": "duplicate of PL-002",
        "Retractor Email": "g@example.com",
    }
    fields.update(over)
    body = "\n".join(f"- {k}: {v}" for k, v in fields.items() if v is not None)
    return f"{pi.TAG}\r\n{body}\n--------\nMy Digital Signature: PK\n"


class FakeSheets:
    quoted_prefix = staticmethod(real_sheets.quoted_prefix)

    def __init__(self):
        self.tabs = {
            pi.TRACKING_TAB: [list(pi.TRACKING_HEADERS)],
            pi.PLOTS_TAB: [
                list(PLOTS_HEADER),
                ["PL-002", "F1", "verified"],
                [" pl-003 ", "F1", "verified"],
            ],
            pi.CHAT_LOGS_TAB: [["Update ID"], [UPD, "", "", MSG] + [""] * 14 + ["NO", "FALSE"]],
        }
        self.batches: list = []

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
        assert sid == pi.SHEET_ID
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
            for dr, vals in enumerate(item["values"]):
                while len(grid) < r1 + dr:
                    grid.append([])
                row = grid[r1 + dr - 1]
                while len(row) < c1 + len(vals):
                    row.append("")
                for dc, v in enumerate(vals):
                    row[c1 + dc] = v


@pytest.fixture
def fs(monkeypatch):
    fake = FakeSheets()
    monkeypatch.setattr(pi, "sheets", fake)
    return fake


@pytest.fixture
def pings(monkeypatch):
    sent = []
    monkeypatch.setattr(
        pi.farm_boundary, "ping_plots_index_rebuild", lambda: sent.append(1) or True
    )
    return sent


def meta(text, message_id=MSG):
    return IntakeMeta(text=text, update_id=UPD, message_id=message_id)


def ctx(text, submitter=GOV, dry_run=False, intake=True):
    return NativeContext(
        text=text,
        flow=pi.FLOW,
        mode="on",
        dry_run=dry_run,
        intake=meta(text) if intake else None,
        submitter=submitter,
    )


def tracking(fs):
    return fs.tabs[pi.TRACKING_TAB]


def plots(fs):
    return fs.tabs[pi.PLOTS_TAB]


def run(fs, text, **kw):
    pi.claim(meta(text))
    return pi.handle(ctx(text, **kw))


# --------------------------------------------------------------------------- parsing + helpers


def test_parse():
    p = pi.parse(event())
    assert (p.plot_id, p.reason, p.retractor_email, p.public_signature) == (
        "PL-003",
        "duplicate of PL-002",
        "g@example.com",
        "PK",
    )
    empty = pi.parse(f"{pi.TAG}\n- Plot ID:\n- Boundary Type: approx\n- Reason: x\n")
    assert empty.plot_id == "" and empty.public_signature == ""
    assert pi.normalize(None) == ""


def test_helpers():
    assert pi._cell([None], 0) == "" and pi._cell([], 1) == ""
    assert pi._text("=X") == "'=X" and pi._text(3) == 3
    assert re.match(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$", pi._now())
    assert pi._col_letter(0) == "A" and pi._col_letter(26) == "AA"
    assert pi._plans_header_index(["Plot Name", "Status x"], ("status",)) == 1
    assert pi._plans_header_index(["a"], ("status",)) == -1


def test_tracking_row():
    assert pi.tracking_row("u", "=m", "p", "r", "e", "S", "T") == [
        "u",
        "'=m",
        "p",
        "r",
        "e",
        "S",
        "T",
    ]


# --------------------------------------------------------------------------- role gate


def test_authorized_paths(fs):
    assert pi.authorized(ctx(event())) is True
    assert pi.authorized(ctx(event(), submitter=MEMBER)) is False
    assert pi.authorized(ctx(event(), submitter=None, intake=False)) is False
    fs.tabs[pi.CHAT_LOGS_TAB][1][19] = "TRUE"
    assert pi.authorized(ctx(event(), submitter=MEMBER)) is True
    fs.tabs[pi.CHAT_LOGS_TAB][1][19] = "FALSE"
    fs.tabs[pi.CHAT_LOGS_TAB][1][18] = "yes"
    assert pi.authorized(ctx(event(), submitter=None)) is True


def test_chat_row_lookup(fs):
    assert pi._chat_row("") == []
    assert pi._chat_row("nope") == []
    fs.tabs[pi.CHAT_LOGS_TAB] = []
    assert pi._chat_row(MSG) == []


# --------------------------------------------------------------------------- plan


def test_plan_adds_missing_audit_headers():
    plan = pi.plan_plot_invalidation("pl-003", "r", "", PLOTS_HEADER, [["x"], ["PL-003"]])
    assert plan.row_found and plan.plot_row == 3
    assert plan.header_cells == (
        (4, "Invalidated By"),
        (5, "Invalidated Reason"),
        (6, "Invalidated At"),
    )
    assert plan.cells[:3] == ((2, "invalid"), (4, "unknown"), (5, "r"))


def test_plan_uses_existing_audit_headers():
    header = ["Plot ID", "Status", "Invalidated By", "", "Invalidated At", "Invalidated Reason"]
    plan = pi.plan_plot_invalidation("PL-1", "r", "e", header, [["PL-1"]])
    assert plan.header_cells == () and [c for c, _ in plan.cells] == [1, 2, 5, 4]


@pytest.mark.parametrize(
    "plot_id, header, rows",
    [
        ("", PLOTS_HEADER, [["PL-1"]]),
        ("PL-1", [], []),
        ("PL-1", ["Farm", "Status"], [["PL-1"]]),
        ("PL-9", PLOTS_HEADER, [["PL-1"]]),
        ("PL-1", ["Plot ID", "Notes"], [["PL-1"]]),
    ],
)
def test_plan_not_found(plot_id, header, rows):
    assert pi.plan_plot_invalidation(plot_id, "r", "e", header, rows).row_found is False


def test_read_plots_empty(fs):
    fs.tabs[pi.PLOTS_TAB] = []
    assert pi.read_plots() == ([], [])


# --------------------------------------------------------------------------- handle


def test_handle_invalidates_in_one_batch(fs, pings):
    res = run(fs, event())
    assert res["status"] == pi.PROCESSED and res["invalidated"] and res["plot_row"] == 3
    row = plots(fs)[2]
    assert row[2] == "invalid" and row[4:6] == ["g@example.com", "duplicate of PL-002"]
    assert plots(fs)[0][4:7] == ["Invalidated By", "Invalidated Reason", "Invalidated At"]
    trk = tracking(fs)[1]
    assert trk[:6] == [UPD, MSG, "PL-003", "duplicate of PL-002", "g@example.com", pi.PROCESSED]
    assert len(fs.batches) == 1 and pings == [1]
    assert pi.open_claims() == []
    pi.release(meta(event()))  # completed: untouched
    assert tracking(fs)[1][5] == pi.PROCESSED


def test_handle_rejects_unverified_role(fs, pings):
    res = run(fs, event(), submitter=MEMBER)
    assert res["status"] == pi.REJECTED_ROLE and tracking(fs)[1][5] == pi.REJECTED_ROLE
    assert plots(fs)[2][2] == "verified" and pings == []


def test_handle_plot_not_found(fs, pings):
    text = event(**{"Plot ID": "PL-404"})
    pi.claim(meta(text))
    tracking(fs).append([UPD, "later-message", "PL-1", "r", "e", pi.PROCESSED, "T"])
    res = pi.handle(ctx(text))
    assert (
        res["status"] == pi.PLOT_NOT_FOUND
        and tracking(fs)[1][5] == pi.PLOT_NOT_FOUND
        and pings == []
    )


def test_handle_skip_blanks_a_stray_claim(fs, pings):
    text = event(Reason=None)
    tracking(fs).append(["", MSG, "", "", "", pi.CLAIMED, ""])
    res = pi.handle(ctx(text))
    assert res["status"] == pi.SKIPPED and tracking(fs)[1] == [""] * 7


def test_handle_dry_run_and_errors(fs, pings):
    assert pi.handle(ctx(event(), dry_run=True))["status"] == pi.PROCESSED
    assert fs.batches == [] and len(tracking(fs)) == 1
    with pytest.raises(RuntimeError, match="no intake meta"):
        pi.handle(ctx(event(), intake=False))
    with pytest.raises(RuntimeError, match="is gone"):
        pi.handle(ctx(event()))


# --------------------------------------------------------------------------- claim / release


def test_claim_refusals(fs):
    with pytest.raises(NotApplicable, match="no message id"):
        pi.claim(meta(event(), message_id=""))
    with pytest.raises(NotApplicable, match="missing Plot ID"):
        pi.claim(meta(event(Reason=None)))
    pi.claim(meta(event()))
    assert pi.open_claims() == [MSG]
    with pytest.raises(NotApplicable, match="already on"):
        pi.claim(meta(event()))


def test_release(fs):
    pi.release(meta(event()))  # nothing to release
    pi.claim(meta(event()))
    tracking(fs).append(["", MSG, "x", "", "", pi.CLAIMED, ""])  # not bare: skipped
    tracking(fs).append(["", "other", "", "", "", pi.CLAIMED, ""])
    pi.release(meta(event()))
    assert tracking(fs)[1] == [""] * 7 and tracking(fs)[2][2] == "x"


def test_open_claims_skips_markers_without_id(fs):
    tracking(fs).append(["", "", "", "", "", pi.CLAIMED, ""])
    assert pi.open_claims() == []


def test_dedupe_key_and_spec():
    assert pi.dedupe_key(event()) == "PL-003"
    spec = REGISTRY[pi.FLOW]
    assert spec is pi.SPEC and spec.claim is pi.claim and spec.release is pi.release
    assert spec.replaces_actions == ("processPlotInvalidationFromTelegramChatLogs",)
