"""[PLOT FINANCING EVENT] native port (KAN-288).

GAS source: tokenomics google_app_scripts/1MnAsIQAxcSfZO_hALOtMFJ4y1k4OnqeXKMwYs6xev600rPNUYepqcXsT/
process_plot_financing_event_telegram_logs.js. Every expectation below is what that
file writes for the same input.
"""

from __future__ import annotations

import pytest

from truesight_dao_client.server.native import REGISTRY
from truesight_dao_client.server.native import plot_financing as pf
from truesight_dao_client.server.native.base import IntakeMeta, NativeContext, NotApplicable

NOW = "12/22/2026 09:30:00"
OPS_NOW = "12/22/2026 14:30:00"
PLOTS = [
    ["Plot ID"] + [""] * 18 + ["Farmer"],
    ["PLOT-A"] + [""] * 19,  # col T blank -> seedable
    ["PLOT-B"] + [""] * 18 + ["Maria Silva"],
    ["PLOT-C"],  # short row: col T absent
]


def _text(**over) -> str:
    fields = {
        "Plot ID": "PLOT-A",
        "Farmer": "Maria Silva",
        "Tree Count": "10",
        "Amount": "1,250.50",
        "Currency": "BRL",
        "Bank Ref": "PIXREF1",
        "Receipt URL": "https://example.com/r.pdf",
    }
    fields.update(over)
    lines = [pf.TAG] + [f"- {k}: {v}" for k, v in fields.items() if v is not None]
    lines += ["--------", "My Digital Signature: PK", "Request Transaction ID: SIG"]
    return "\n".join(lines)


META = IntakeMeta(text="", update_id="Edgar_20261222093000_001", message_id="Edgar_m1")


class FakeSheets:
    def __init__(self, plots=None, tracking=None, chat_a=None, chat_r=None):
        self.plots = PLOTS if plots is None else plots
        self.tracking = [pf.TRACKING_HEADERS] + (tracking or [])
        self.chat_a = chat_a if chat_a is not None else [["update_id"]]
        self.chat_r = chat_r if chat_r is not None else [["api_response"]]
        self.ledger: list = []
        self.cells: dict = {}
        self.appended: list = []
        self.fail_ledger = False
        self.fail_seed = False
        self.fail_tracking = False

    def get_values(self, sid, rng, **k):
        if "SunMint Plots" in rng:
            return self.plots
        if rng.endswith("A1:L1"):
            return self.tracking[:1]
        if "Plot Financing" in rng and "B2:B" in rng:
            return [[r[1]] for r in self.tracking[1:]]
        raise AssertionError(rng)

    def batch_get(self, sid, ranges, **k):
        return [self.chat_a, self.chat_r]

    def append_rows(self, sid, rng, rows, **k):
        assert sid == pf.MAIN_LEDGER_ID and rng.endswith("!A:G")
        if self.fail_ledger:
            raise RuntimeError("quota")
        self.ledger.extend(rows)
        return {"updates": {"updatedRange": "'offchain transactions'!A10:G11"}}

    def update_cell(self, sid, rng, value, **k):
        if self.fail_seed:
            raise RuntimeError("seed")
        self.cells[rng] = value

    def update_cell_raw(self, sid, rng, value, **k):
        self.cells[rng] = value

    def append_row(self, sid, rng, row, **k):
        if self.fail_tracking:
            raise RuntimeError("tracking")
        self.tracking.append(row)

    def append_row_raw(self, sid, rng, row, **k):
        self.appended.append(row)
        self.tracking[:1] = [row]


@pytest.fixture
def fs(monkeypatch):
    f = FakeSheets()
    for name in (
        "get_values",
        "batch_get",
        "append_rows",
        "update_cell",
        "update_cell_raw",
        "append_row",
        "append_row_raw",
    ):
        monkeypatch.setattr(pf.sheets, name, getattr(f, name))
    monkeypatch.setattr(pf, "_now_sheet", lambda tz: NOW if tz is pf.LEDGER_TZ else OPS_NOW)
    return f


def _ctx(text, dry_run=False, intake=META):
    return NativeContext(
        text=text, flow=pf.FLOW, mode="shadow" if dry_run else "on", dry_run=dry_run, intake=intake
    )


# --- pure ---------------------------------------------------------------------------


def test_tag_must_open_the_message():
    assert pf.is_plot_financing("  \n" + pf.TAG + "\n- Plot ID: X")
    assert not pf.is_plot_financing("[CONTRIBUTION EVENT] about " + pf.TAG)
    assert not pf.is_plot_financing(None)


def test_parse_reads_every_label_and_ignores_the_rest():
    e = pf.parse(
        _text(Notes="n", Date="2026-12-01", **{"Submission Source": "dapp"}) + "\n- Odd: x"
    )
    assert (e.plot_id, e.farmer, e.tree_count, e.amount, e.currency) == (
        "PLOT-A",
        "Maria Silva",
        "10",
        "1,250.50",
        "BRL",
    )
    assert (e.bank_ref, e.receipt_url, e.notes, e.date, e.submission_source) == (
        "PIXREF1",
        "https://example.com/r.pdf",
        "n",
        "2026-12-01",
        "dapp",
    )
    assert pf.parse(None) == pf.Event()


@pytest.mark.parametrize(
    "raw,want",
    [("1,250.50", "1250.50"), ("R$ 30", "30"), ("abc", ""), (None, ""), ("-4", "-4"), (7, "7")],
)
def test_num_matches_pfNum(raw, want):
    assert pf.num(raw) == want


def test_legs_are_cash_out_and_pool_mint():
    legs = pf.compute_legs(pf.parse(_text()))
    assert [(g.amount, g.literal, g.is_revenue, g.contributor) for g in legs] == [
        (-1250.5, "BRL", "", "Maria Silva"),
        (10, pf.PLANTED_UNASSIGNED, "N", "Maria Silva"),
    ]
    assert isinstance(legs[1].amount, int)


@pytest.mark.parametrize(
    "over",
    [
        {"Currency": ""},
        {"Amount": "0"},
        {"Amount": "-5"},
        {"Amount": "none"},
        {"Tree Count": "0"},
        {"Tree Count": ""},
    ],
)
def test_no_legs_unless_strictly_positive_with_a_currency(over):
    assert pf.compute_legs(pf.parse(_text(**over))) == []


def test_resolve_plot():
    assert pf.resolve_plot("PLOT-A", PLOTS) == (2, "")
    assert pf.resolve_plot(" PLOT-B ", PLOTS) == (3, "Maria Silva")
    assert pf.resolve_plot("PLOT-C", PLOTS) == (4, "")
    assert pf.resolve_plot("PLOT-Z", PLOTS) is None
    assert pf.resolve_plot("", PLOTS) is None
    assert pf.resolve_plot("Plot ID", PLOTS) is None  # the header row is never a plot


def test_seed_decision():
    assert pf.seed_decision("", "  ") == "NO_FARMER_IN_EVENT"
    assert pf.seed_decision("", "Ana") == "SEEDED"
    assert pf.seed_decision("Ana", "Ana") == "ALREADY_SET"
    assert pf.seed_decision("Ana", "Bia") == "MISMATCH_EXISTING"


def test_build_plan_booked_matches_the_gas_rows():
    plan = pf.build_plan(pf.parse(_text()), PLOTS, NOW, "u1", "m1")
    desc = "[PLOT FINANCING EVENT] PIXREF1 - plot PLOT-A"
    assert plan.ledger_rows == [
        [NOW, desc, "Maria Silva", -1250.5, "BRL", "", ""],
        [NOW, desc, "Maria Silva", 10, pf.PLANTED_UNASSIGNED, "", "N"],
    ]
    assert plan.tracking_row == [
        NOW,
        "u1",
        "m1",
        "PLOT-A",
        "Maria Silva",
        "10",
        "1250.50",
        "BRL",
        "PIXREF1",
        "https://example.com/r.pdf",
        "BOOKED",
        "",
    ]
    assert (plan.plot_row, plan.seed) == (2, "SEEDED")


def test_every_booked_plan_moves_cash_out_and_trees_in():
    """Property: a booked plan is exactly one negative cash leg and one positive mint."""
    for amount in ("1", "0.01", "99999.99", "1,000"):
        for trees in ("1", "3", "250"):
            plan = pf.build_plan(
                pf.parse(_text(Amount=amount, **{"Tree Count": trees})), PLOTS, NOW, "u", "m"
            )
            cash, mint = plan.legs
            assert cash.amount == -float(pf.num(amount)) and cash.literal == "BRL"
            assert mint.amount == float(trees) and mint.literal == pf.PLANTED_UNASSIGNED


def test_build_plan_plot_not_found_books_nothing():
    plan = pf.build_plan(pf.parse(_text(**{"Plot ID": "PLOT-Z"})), PLOTS, NOW, "u", "m")
    assert plan.ledger_rows == [] and plan.tracking_row[10:] == [
        "LEDGER_NOT_BOOKED",
        "PLOT_NOT_FOUND",
    ]


def test_build_plan_bad_amount_books_nothing():
    plan = pf.build_plan(pf.parse(_text(Amount="0")), PLOTS, NOW, "u", "m")
    assert plan.ledger_rows == []
    assert plan.tracking_row[10:] == ["LEDGER_NOT_BOOKED", pf.REASON_BAD_INPUT]


def test_build_plan_mismatched_registry_farmer_still_books_as_gas(caplog):
    plan = pf.build_plan(
        pf.parse(_text(**{"Plot ID": "PLOT-B", "Farmer": "Other"})), PLOTS, NOW, "u", "m"
    )
    assert plan.status == "BOOKED" and plan.seed == "MISMATCH_EXISTING"
    assert plan.ledger_rows[0][2] == "Other"
    assert "registry farmer differs" in caplog.text


def test_dedupe_key():
    assert pf.dedupe_key(_text()) == "PLOT-A|PIXREF1"
    assert pf.dedupe_key(_text(**{"Plot ID": ""})) == ""


def test_registered():
    spec = REGISTRY["plot_financing"]
    assert spec is pf.SPEC and spec.intake_marker == pf.PROCESSED_MARKER
    assert spec.replaces_actions == ("processPlotFinancingEventsFromTelegramChatLogs",)


def test_now_sheet_shape():
    import re

    assert re.fullmatch(r"\d\d/\d\d/\d{4} \d\d:\d\d:\d\d", pf._now_sheet(pf.OPS_TZ))


# --- handle ---------------------------------------------------------------------------


def test_handle_books_seeds_and_tracks(fs):
    plan = pf.handle(_ctx(_text()))
    assert fs.ledger == plan.ledger_rows and len(fs.ledger) == 2
    assert fs.ledger[0][0] == NOW and plan.tracking_row[0] == OPS_NOW
    assert fs.cells == {"'SunMint Plots'!T2": "Maria Silva"}
    assert fs.tracking[-1] == plan.tracking_row and fs.appended == []


def test_handle_writes_the_header_on_an_empty_tracking_tab(fs):
    fs.tracking = []
    pf.handle(_ctx(_text()))
    assert fs.appended == [pf.TRACKING_HEADERS]


def test_handle_never_overwrites_a_registry_farmer(fs):
    pf.handle(_ctx(_text(**{"Plot ID": "PLOT-B"})))
    assert fs.cells == {} and len(fs.ledger) == 2


def test_handle_unbooked_event_is_tracked_only(fs):
    pf.handle(_ctx(_text(**{"Plot ID": "PLOT-Z"})))
    assert fs.ledger == [] and fs.cells == {}
    assert fs.tracking[-1][10:] == ["LEDGER_NOT_BOOKED", "PLOT_NOT_FOUND"]


def test_dry_run_writes_nothing(fs):
    plan = pf.handle(_ctx(_text(), dry_run=True, intake=None))
    assert plan.status == "BOOKED" and plan.tracking_row[1:3] == ["", ""]
    assert fs.ledger == [] and fs.cells == {} and len(fs.tracking) == 1


def test_not_tag_first_is_not_applicable(fs):
    with pytest.raises(NotApplicable):
        pf.handle(_ctx("hello " + _text()))


def test_on_mode_without_intake_raises(fs):
    with pytest.raises(RuntimeError):
        pf.handle(_ctx(_text(), intake=None))


def test_already_tracked_is_not_booked_twice(fs):
    fs.tracking.append(["x", META.update_id])
    pf.handle(_ctx(_text()))
    assert fs.ledger == [] and fs.cells == {}


def test_a_ledger_failure_raises_before_anything_else(fs):
    fs.fail_ledger = True
    with pytest.raises(RuntimeError):
        pf.handle(_ctx(_text()))
    assert fs.cells == {} and len(fs.tracking) == 1


def test_failures_after_the_money_moved_never_raise(fs, caplog):
    fs.fail_seed = True
    fs.fail_tracking = True
    plan = pf.handle(_ctx(_text()))
    assert len(fs.ledger) == 2 and plan.seed == "SEED_ERROR"
    assert "farmer seed failed (RuntimeError)" in caplog.text
    assert "not written (RuntimeError)" in caplog.text


# --- claim / release / open_claims ------------------------------------------------------


def test_claim_writes_nothing_and_refuses_a_mention():
    pf.claim(IntakeMeta(text=_text(), update_id="u", message_id="m"))
    with pytest.raises(NotApplicable):
        pf.claim(IntakeMeta(text="see " + pf.TAG, update_id="u", message_id="m"))


def test_release_blanks_col_r_of_the_intake_row(fs):
    fs.chat_a = [["update_id"], ["old"], [META.update_id]]
    fs.chat_r = [["api_response"], [""], [pf.PROCESSED_MARKER]]
    pf.release(META)
    assert fs.cells == {"'Telegram Chat Logs'!R3": ""}


def test_release_leaves_a_foreign_col_r_alone(fs):
    fs.chat_a = [["update_id"], [META.update_id]]
    fs.chat_r = [["api_response"]]  # col R shorter than col A
    pf.release(META)
    assert fs.cells == {}


def test_release_without_the_row_only_warns(fs, caplog):
    pf.release(META)
    assert fs.cells == {} and "no intake row to release" in caplog.text


def test_release_only_scans_the_cron_window(fs):
    fs.chat_a = [["h"]] + [[f"r{i}"] for i in range(300)] + [[META.update_id]]
    fs.chat_r = [["h"]] + [[""]] * 300 + [[pf.PROCESSED_MARKER]]
    pf.release(META)
    assert fs.cells == {"'Telegram Chat Logs'!R302": ""}


def test_open_claims_are_marked_edgar_rows_without_tracking(fs):
    fs.chat_a = [["update_id"], ["Edgar_1"], ["Edgar_2"], ["12345"], ["Edgar_3"], ["Edgar_4"]]
    fs.chat_r = [
        ["api_response"],
        [pf.PROCESSED_MARKER],
        [pf.PROCESSED_MARKER],
        [pf.PROCESSED_MARKER],
        [""],
    ]
    fs.tracking.append(["t", "Edgar_2"])
    assert pf.open_claims() == ["Edgar_1"]
