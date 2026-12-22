"""[PAYOUT EVENT] native port (KAN-287).

GAS source: tokenomics google_app_scripts/1MnAsIQAxcSfZO_hALOtMFJ4y1k4OnqeXKMwYs6xev600rPNUYepqcXsT/
process_payout_event_telegram_logs.js. Bank refs and hashes below are synthetic.
"""

from __future__ import annotations

import math

import pytest

from truesight_dao_client.server.native import REGISTRY
from truesight_dao_client.server.native import payout_event as pe
from truesight_dao_client.server.native.base import IntakeMeta, NativeContext, NotApplicable

NOW = "12/22/2026 10:00:00"
ISO = "2026-12-22T18:00:00.000Z"
MANAGED_ID = "MANAGEDabc123"
META = IntakeMeta(text="", update_id="Edgar_20261222180000_001", message_id="Edgar_m1")

SUNMINT = [
    # A..R ; col D (3) = tree id, col R (17) = linked QR
    ["", "", "", "T-UNCOMMITTED"] + [""] * 14,
    ["", "", "", "T-MAIN"] + [""] * 13 + ["QR-MAIN"],
    ["", "", "", "T-MANAGED"] + [""] * 13 + ["QR-MANAGED"],
    ["", "", "", "T-NOLEDGER"] + [""] * 13 + ["QR-NONE"],
    ["", "", "", "T-NOLISTING"] + [""] * 13 + ["QR-UNLISTED"],
    ["", "", "", "T-GHOSTQR"] + [""] * 13 + ["QR-NOT-IN-SHEET"],
]
QRS = [
    ["QR-MAIN", "", "https://agroverse.shop/agl4"],
    ["QR-MANAGED", "", "https://agroverse.shop/agl13"],
    ["QR-UNLISTED", "", "https://agroverse.shop/agl99"],
    ["QR-NONE"],
]
LISTING = [
    [""] * 11
    + ["https://agroverse.shop/agl13"]
    + [""] * 15
    + [f"https://docs.google.com/spreadsheets/d/{MANAGED_ID}/edit"]
]


def _text(**over) -> str:
    fields = {
        "Program": "crf-anapu",
        "Recipient": "pk-recipient1",
        "Amount": "5",
        "Currency": "BRL",
        "Tree Planting ID": "T-UNCOMMITTED",
        "Bank Ref Type": "PIX-E2E",
        "Bank Ref": "E0000REFAAAA",
        "Paid At": "2026-12-21T10:00:00Z",
        "Receipt URL": "https://example.com/r",
        "Submission Source": "https://cfr.truesight.me/",
    }
    fields.update(over)
    lines = [pe.TAG] + [f"- {k}: {v}" for k, v in fields.items() if v is not None]
    lines += ["--------", "My Digital Signature: PK", "Request Transaction ID: SIG"]
    return "\n".join(lines)


class FakeSheets:
    def __init__(self):
        self.tier1 = [pe.TIER1_HEADERS]
        self.tier2_header = [pe.TIER2_HEADERS]
        self.offchain = [["Date", "Description", "Fund Handler", "Amount", "Currency"]]
        self.sunmint = SUNMINT
        self.main: list = []
        self.managed: list = []
        self.tier1_appended: list = []
        self.tier2_appended: list = []
        self.cells: dict = {}
        self.header_writes: list = []
        self.chat_a = [["update_id"]]
        self.chat_r = [["api_response"]]
        self.fail = set()
        self.keys: list = []

    def get_values(self, sid, rng, **k):
        self.keys.append((sid, k.get("key_path")))
        if "SunMint Tree Planting" in rng:
            return self.sunmint
        if "Agroverse QR codes" in rng:
            return QRS
        if "Shipment Ledger Listing" in rng:
            return LISTING
        if "offchain transactions" in rng:
            if "read_offchain" in self.fail:
                raise RuntimeError("read")
            return self.offchain
        if rng == "'payouts'!A:O":
            return self.tier1
        if rng == "'payouts'!1:1":
            return self.tier1[:1]
        if rng == "'payout events'!1:1":
            return self.tier2_header
        raise AssertionError(rng)

    def batch_get(self, sid, ranges, **k):
        return [self.chat_a, self.chat_r]

    def batch_update(self, sid, data, **k):
        self.keys.append((sid, k.get("key_path")))
        self.header_writes.append((sid, data))

    def append_rows(self, sid, rng, rows, **k):
        self.keys.append((sid, k.get("key_path")))
        if sid == pe.MAIN_LEDGER_ID:
            assert rng == "'offchain transactions'!A:G"
            if "main" in self.fail:
                raise RuntimeError("main")
            self.main.extend(rows)
        else:
            assert sid == MANAGED_ID and rng == "'Transactions'!A:F"
            if "managed" in self.fail:
                raise RuntimeError("managed")
            self.managed.extend(rows)
        return {}

    def append_row(self, sid, rng, row, **k):
        self.keys.append((sid, k.get("key_path")))
        if rng.startswith("'payouts'"):
            if "tier1" in self.fail:
                raise RuntimeError("t1")
            self.tier1_appended.append(row)
        else:
            assert sid == "PRIVATE" and rng == "'payout events'!A:Q"
            if "tier2" in self.fail:
                raise RuntimeError("t2")
            self.tier2_appended.append(row)

    def update_cell_raw(self, sid, rng, value, **k):
        self.cells[rng] = value


@pytest.fixture
def fs(monkeypatch):
    f = FakeSheets()
    for name in (
        "get_values",
        "batch_get",
        "batch_update",
        "append_rows",
        "append_row",
        "update_cell_raw",
    ):
        monkeypatch.setattr(pe.sheets, name, getattr(f, name))
    monkeypatch.setattr(pe, "_now_in", lambda tz: NOW)
    monkeypatch.setattr(pe, "_now_iso", lambda: ISO)
    monkeypatch.setattr(pe, "_sheet_tz", lambda sid: pe.LEDGER_TZ)
    monkeypatch.setenv(pe.PRIVATE_SHEET_ENV, "PRIVATE")
    monkeypatch.setenv("DAO_PROTOCOL_CFR_PROGRAM_SA_JSON", "PRIVATE-KEY")
    return f


def _ctx(text, dry_run=False, intake=META):
    return NativeContext(
        text=text, flow=pe.FLOW, mode="shadow" if dry_run else "on", dry_run=dry_run, intake=intake
    )


# --- pure ------------------------------------------------------------------------------


def test_tag_detection():
    assert pe.is_payout_event("\n  " + pe.TAG + "\n- x: y")
    assert not pe.is_payout_event("hello\n" + pe.TAG)
    assert not pe.is_payout_event("")


def test_norm_key_aliases():
    assert pe.norm_key("Program") == "program_slug"
    assert pe.norm_key("Planting Identity (pk_hash)") == "recipient_pk_hash"
    assert pe.norm_key("Tree Planting IDs") == "tree_planting_id"
    assert pe.norm_key("Trees") == "tree_planting_id"
    assert pe.norm_key(" Bank Ref ") == "bank_ref"
    assert pe.norm_key("Weird--Key!") == "weird_key"


def test_parse_folds_continuations_and_stops_at_the_terminator():
    text = pe.TAG + "\n- Notes: line one\nline two\n\nstray\n- Amount: 5\n--------\n- Bank Ref: X"
    assert pe.parse(text) == {"notes": "line one line two stray", "amount": "5"}
    assert pe.parse("orphan line\n- a:") == {"a": ""}
    assert pe.parse("- a:\ncont") == {"a": "cont"}


def test_parse_ignores_signature_lines_unlike_gas():
    fields = pe.parse(_text())
    assert fields["submission_source"] == "https://cfr.truesight.me/"


def test_clean():
    assert pe.clean(None) == "" and pe.clean(" x ") == "x"
    assert pe.clean("(Pending Governor Assignment)") == "" and pe.clean("N/A") == ""


def test_normalise_tree_ids():
    assert pe.normalise_tree_ids(" a, b;a\nc ,, ") == "a, b, c"
    assert pe.normalise_tree_ids(None) == ""


@pytest.mark.parametrize(
    "slug,src,want",
    [
        ("CRF-ANAPU", "", True),
        ("", "https://cfr.truesight.me/form", True),
        ("", "cfr.truesight.me:443/x", True),
        ("", "http://other.org", False),
        ("x", "", False),
        ("", "https://cfr.truesight.me.evil.org/", False),
    ],
)
def test_is_cfr(slug, src, want):
    assert pe.is_cfr(slug, src) is want


def test_js_number():
    assert pe.js_number("") == 0 and pe.js_number(" 0.5 ") == 0.5 and pe.js_number("1e2") == 100
    assert math.isnan(pe.js_number("1,000")) and math.isnan(pe.js_number("abc"))
    assert pe.js_number(None) == 0


def test_leg_shapes():
    def shape(legs):
        return [(g.target, g.amount, g.literal) for g in legs]

    assert shape(pe.compute_legs("5", "BRL", "W", False, False)) == [
        ("main", -5, "BRL"),
        ("main", -1, pe.TO_BE_PAID),
        ("main", 1, pe.PLANTED_UNASSIGNED),
    ]
    assert shape(pe.compute_legs("5", "BRL", "W", True, True)) == [
        ("main", -5, "BRL"),
        ("main", -1, pe.TO_BE_PAID),
    ]
    assert shape(pe.compute_legs("2.5", "BRL", "W", True, False, accrued=False)) == [
        ("main", 1, pe.TO_BE_PAID),
        ("qr", -2.5, "BRL"),
        ("main", 2.5, "BRL"),
        ("main", -1, pe.TO_BE_PAID),
    ]
    assert pe.compute_legs("x", "BRL", "W", False, False) == []
    assert pe.compute_legs("5", " ", "W", False, False) == []
    legs = pe.compute_legs("5", "BRL", "W", False, False)
    assert [(g.kind, g.is_revenue) for g in legs] == [
        ("cash", ""),
        ("inventory", "N"),
        ("inventory", "N"),
    ]


def test_tree_is_accrued():
    descs = ["[TREE PLANTING EVENT] SunMint Tree Planting row 12", "tree T-9 accrued"]
    assert pe.tree_is_accrued("T-9", 99, descs)
    assert pe.tree_is_accrued("T-x", 12, descs)
    assert not pe.tree_is_accrued("T-x", 1, descs)  # 'row 12' is not 'row 1'
    assert not pe.tree_is_accrued("", 5, descs)
    assert pe.tree_is_accrued("T-x", 1, None)


def test_ledger_holder():
    p = pe.build_payout(pe.parse(_text()), ISO, "u", "m")
    assert pe.ledger_holder(p) == pe.CFR_PROGRAM_ACCOUNT
    p2 = pe.build_payout(
        pe.parse(_text(Program="other", **{"Submission Source": "x"})), ISO, "u", "m"
    )
    assert pe.ledger_holder(p2) == "pk-recipient1"


def test_build_payout_defaults():
    p = pe.build_payout({"recipient_pk_hash": "N/A"}, ISO, "u", "m")
    assert (p.recipient_pk_hash, p.currency, p.tree_planting_id, p.status) == (
        pe.UNLINKED_RECIPIENT,
        "BRL",
        "unlinked",
        "live",
    )
    assert pe.build_payout({"program": "crf-anapu"}, ISO, "u", "m").program_slug == "crf-anapu"


def test_rows_are_15_and_17_cols():
    p = pe.build_payout(pe.parse(_text()), ISO, "u1", "m1")
    assert len(p.row()) == 15 and len(p.row(tier2=True)) == 17
    assert p.row()[:3] == [ISO, "u1", "crf-anapu"]


def test_dedupe_key():
    assert pe.dedupe_key(_text()) == "E0000REFAAAA|T-UNCOMMITTED"
    assert pe.dedupe_key(_text(**{"Tree Planting ID": None})) == "E0000REFAAAA|unlinked"
    assert pe.dedupe_key(_text(**{"Bank Ref": ""})) == ""


def test_registered():
    spec = REGISTRY["payout_event"]
    assert spec is pe.SPEC and spec.intake_marker == "PROCESSED:PAYOUT_EVENT"
    assert spec.replaces_actions == ("processPayoutEventsFromTelegramChatLogs",)


def test_now_helpers_shapes():
    import re

    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", pe._now_iso())
    assert re.fullmatch(r"\d\d/\d\d/\d{4} \d\d:\d\d:\d\d", pe._now_in(pe.LEDGER_TZ))


def test_sheet_tz_reads_the_spreadsheet_zone(monkeypatch):
    class _Svc:
        def spreadsheets(self):
            return self

        def get(self, **k):
            assert k["fields"] == "properties.timeZone"
            return self

        def execute(self):
            return {"properties": {"timeZone": "America/Sao_Paulo"}}

    monkeypatch.setattr(pe.sheets, "sheets_service", lambda *a, **k: _Svc())
    assert str(pe._sheet_tz("x")) == "America/Sao_Paulo"


# --- handle: bookings -------------------------------------------------------------------


def test_uncommitted_cfr_payout_books_three_main_legs_and_both_tiers(fs):
    fs.offchain.append(["d", "SunMint Tree Planting row 2", "x", 1, pe.TO_BE_PAID])
    plan = pe.handle(_ctx(_text()))
    desc = "[FARMER PAYMENT EVENT] E0000REFAAAA - tree T-UNCOMMITTED"
    who = pe.CFR_PROGRAM_ACCOUNT
    assert fs.main == [
        [NOW, desc, who, -5, "BRL", "", ""],
        [NOW, desc, who, -1, pe.TO_BE_PAID, "", "N"],
        [NOW, desc, who, 1, pe.PLANTED_UNASSIGNED, "", "N"],
    ]
    assert fs.managed == []
    t1 = fs.tier1_appended[0]
    assert t1 == [
        ISO,
        META.update_id,
        "crf-anapu",
        "https://cfr.truesight.me/",
        "pk-recipient1",
        "5",
        "BRL",
        "T-UNCOMMITTED",
        "PIX-E2E",
        "E0000REFAAAA",
        "2026-12-21T10:00:00Z",
        "https://example.com/r",
        "BOOKED",
        "",
        "",
    ]
    assert fs.tier2_appended == [t1 + ["", ""]]
    assert plan.outcome == "RECORDED"


def test_an_unaccrued_cfr_tree_gets_the_late_accrual_leg(fs):
    pe.handle(_ctx(_text()))
    assert [r[3:5] for r in fs.main][0] == [1, pe.TO_BE_PAID]
    assert len(fs.main) == 4


def test_committed_main_ledger_tree(fs):
    pe.handle(
        _ctx(_text(Program="x", **{"Submission Source": "dapp", "Tree Planting ID": "T-MAIN"}))
    )
    assert [r[2:5] for r in fs.main] == [
        ["pk-recipient1", -5, "BRL"],
        ["pk-recipient1", -1, pe.TO_BE_PAID],
    ]
    assert fs.tier2_appended == []


def test_committed_managed_ledger_tree_writes_the_managed_leg_first(fs):
    pe.handle(
        _ctx(
            _text(
                Program="x", **{"Submission Source": "dapp", "Tree Planting ID": "nope, T-MANAGED"}
            )
        )
    )
    assert fs.managed == [
        [
            NOW,
            "[FARMER PAYMENT EVENT] E0000REFAAAA - tree T-MANAGED",
            "pk-recipient1",
            -5,
            "BRL",
            "Assets",
        ]
    ]
    assert [r[3:5] for r in fs.main] == [[5, "BRL"], [-1, pe.TO_BE_PAID]]


@pytest.mark.parametrize(
    "tree,reason",
    [
        ("T-ABSENT", "SUNMINT_ROW_NOT_FOUND"),
        ("T-NOLEDGER", "QR_LEDGER_UNRESOLVED"),
        ("T-NOLISTING", "QR_LEDGER_UNRESOLVED"),
        ("T-GHOSTQR", "QR_LEDGER_UNRESOLVED"),
    ],
)
def test_unresolvable_trees_book_nothing_and_say_why(fs, tree, reason):
    pe.handle(_ctx(_text(**{"Tree Planting ID": tree})))
    assert fs.main == [] and fs.managed == []
    assert fs.tier1_appended[0][12:] == [
        "LEDGER_NOT_BOOKED",
        "",
        f"SunMint settlement not booked: {reason}",
    ]


def test_bad_amount_books_nothing(fs):
    fs.offchain.append(["d", "T-UNCOMMITTED", "x", 1, pe.TO_BE_PAID])
    pe.handle(_ctx(_text(Amount="1,000")))
    assert fs.main == [] and "BAD_AMOUNT_OR_CURRENCY" in fs.tier1_appended[0][14]


def test_no_tree_keeps_the_event_status(fs):
    pe.handle(_ctx(_text(**{"Tree Planting ID": None, "Status": "backfill"})))
    assert fs.main == [] and fs.tier1_appended[0][7] == "unlinked"
    assert fs.tier1_appended[0][12:] == ["backfill", "", ""]


def test_accrual_ignores_non_positive_and_other_literals(fs):
    fs.offchain += [
        ["d", "T-UNCOMMITTED", "x", -1, pe.TO_BE_PAID],
        ["d", "T-UNCOMMITTED", "x", 1, "BRL"],
        ["d"],
        ["d", None, "x", 1, pe.TO_BE_PAID],
    ]
    pe.handle(_ctx(_text()))
    assert len(fs.main) == 4  # still late-accrued


# --- handle: dedupe / reject ------------------------------------------------------------


def test_missing_bank_ref_is_rejected_on_tier1_only(fs):
    plan = pe.handle(_ctx(_text(**{"Bank Ref": "n/a"})))
    assert plan.outcome == "REJECTED" and fs.main == [] and fs.tier2_appended == []
    assert fs.tier1_appended[0][12] == "REJECTED_MISSING_BANK_REF"


def test_a_retry_of_the_same_transfer_and_tree_writes_nothing(fs):
    row = [""] * 15
    row[7], row[9] = "T-UNCOMMITTED", "E0000REFAAAA"
    fs.tier1.append(row)
    plan = pe.handle(_ctx(_text()))
    assert plan.outcome == "DUPLICATE" and fs.main == [] and fs.tier1_appended == []


def test_another_tree_in_the_same_batch_books(fs):
    row = [""] * 15
    row[7], row[9] = "T-MAIN", "E0000REFAAAA"
    fs.tier1.append(row)
    assert pe.handle(_ctx(_text())).outcome == "RECORDED"


def test_an_update_id_already_on_tier1_is_done(fs):
    fs.tier1.append(["", META.update_id])
    assert pe.handle(_ctx(_text())).outcome == "ALREADY_RECORDED"
    assert fs.tier1_appended == []


def test_tier1_index_tolerates_odd_tabs(fs):
    fs.tier1 = []
    assert pe._tier1_index() == (set(), set())
    fs.tier1 = [["x", "telegram_update_id"], ["", "u1"]]
    assert pe._tier1_index() == ({"u1"}, set())
    fs.tier1 = [["bank_ref"], ["R1"]]
    assert pe._tier1_index() == (set(), {"R1\0"})


# --- handle: safety -------------------------------------------------------------------------


def test_dry_run_writes_nothing_and_masks_the_bank_ref(fs):
    plan = pe.handle(_ctx(_text(), dry_run=True, intake=None))
    assert fs.main == [] and fs.tier1_appended == []
    blob = repr(plan)
    assert "E0000REFAAAA" not in blob and "E000…" in blob
    assert plan.main_rows and plan.tier1_row[9] == "E000…"


def test_dry_run_without_a_bank_ref_or_settlement(fs):
    plan = pe.handle(_ctx(_text(**{"Bank Ref": ""}), dry_run=True, intake=None))
    assert plan.outcome == "REJECTED" and plan.settlement is None
    row = [""] * 15
    row[7], row[9] = "T-UNCOMMITTED", "E0000REFAAAA"
    fs.tier1.append(row)
    plan = pe.handle(_ctx(_text(), dry_run=True, intake=None))
    assert plan.outcome == "DUPLICATE" and plan.tier1_row == [] and plan.settlement is None


def test_not_tag_first_and_missing_intake(fs):
    with pytest.raises(NotApplicable):
        pe.handle(_ctx("x " + _text()))
    with pytest.raises(RuntimeError):
        pe.handle(_ctx(_text(), intake=None))


def test_cfr_without_the_private_sheet_raises_before_money_moves(fs, monkeypatch):
    monkeypatch.delenv(pe.PRIVATE_SHEET_ENV)
    with pytest.raises(RuntimeError):
        pe.handle(_ctx(_text()))
    assert fs.main == [] and fs.tier1_appended == []


def test_a_read_failure_raises_before_money_moves(fs):
    fs.fail.add("read_offchain")
    with pytest.raises(RuntimeError):
        pe.handle(_ctx(_text()))
    assert fs.main == []


def test_a_main_failure_with_no_managed_leg_raises(fs):
    fs.fail.add("main")
    with pytest.raises(RuntimeError):
        pe.handle(_ctx(_text()))
    assert fs.tier1_appended == []


def test_a_managed_failure_raises_before_anything_lands(fs):
    fs.fail.add("managed")
    with pytest.raises(RuntimeError):
        pe.handle(
            _ctx(_text(Program="x", **{"Submission Source": "d", "Tree Planting ID": "T-MANAGED"}))
        )
    assert fs.main == []


def test_main_failure_after_the_managed_leg_is_recorded_as_partial(fs, caplog):
    fs.fail.add("main")
    pe.handle(_ctx(_text(**{"Tree Planting ID": "T-MANAGED"})))
    assert len(fs.managed) == 1 and fs.main == []
    assert fs.tier1_appended[0][12:] == [
        "LEDGER_NOT_BOOKED",
        "",
        "SunMint settlement not booked: PARTIAL_WRITE_1_OF_4",
    ]
    assert fs.tier2_appended[0][12] == "LEDGER_NOT_BOOKED"
    assert "after the managed leg (RuntimeError)" in caplog.text


def test_tier_write_failures_after_money_moved_never_raise(fs, caplog):
    fs.fail |= {"tier1", "tier2"}
    pe.handle(_ctx(_text()))
    assert len(fs.main) == 4
    assert "Tier-1 row" in caplog.text and "Tier-2 row" in caplog.text


def test_blank_header_rows_are_written_and_wrong_ones_refused(fs, caplog):
    fs.tier1 = [[]]
    fs.tier2_header = [["wrong"]]
    pe.handle(_ctx(_text()))
    assert fs.header_writes[0][1][0]["values"] == [pe.TIER1_HEADERS]
    assert fs.tier1_appended and fs.tier2_appended == []
    assert "Tier-2 row" in caplog.text


def test_the_private_workbook_uses_the_ledger_manager_key(fs):
    """KAN-287: only agroverse-ledger-manager can open the cfr program workbook."""
    fs.tier2_header = [[]]
    pe.handle(_ctx(_text()))
    assert fs.tier2_appended
    private = {k for sid, k in fs.keys if sid == "PRIVATE"}
    assert private == {"PRIVATE-KEY"}
    assert {k for sid, k in fs.keys if sid == pe.OPS_SHEET_ID} == {None}


# --- claim / release / open_claims ----------------------------------------------------------


def test_claim(fs, monkeypatch):
    pe.claim(IntakeMeta(text=_text(), update_id="u", message_id="m"))
    pe.claim(
        IntakeMeta(
            text=_text(Program="x", **{"Submission Source": "d"}), update_id="u", message_id="m"
        )
    )
    with pytest.raises(NotApplicable):
        pe.claim(IntakeMeta(text="see " + pe.TAG, update_id="u", message_id="m"))
    monkeypatch.delenv(pe.PRIVATE_SHEET_ENV)
    with pytest.raises(NotApplicable):
        pe.claim(IntakeMeta(text=_text(), update_id="u", message_id="m"))
    pe.claim(
        IntakeMeta(
            text=_text(Program="x", **{"Submission Source": "d"}), update_id="u", message_id="m"
        )
    )


def test_release(fs, caplog):
    fs.chat_a = [["h"], [META.update_id], ["other"]]
    fs.chat_r = [["h"], [pe.PROCESSED_MARKER]]
    pe.release(META)
    assert fs.cells == {"'Telegram Chat Logs'!R2": ""}
    fs.cells.clear()
    pe.release(IntakeMeta(text="", update_id="other", message_id=""))
    assert fs.cells == {}
    pe.release(IntakeMeta(text="", update_id="absent", message_id=""))
    assert "no intake row to release" in caplog.text


def test_open_claims(fs):
    fs.chat_a = [["h"], ["Edgar_1"], ["Edgar_2"], ["999"], ["Edgar_3"], ["Edgar_4"]]
    fs.chat_r = [["h"], [pe.PROCESSED_MARKER], [pe.PROCESSED_MARKER], [pe.PROCESSED_MARKER], [""]]
    fs.tier1.append(["", "Edgar_2"])
    assert pe.open_claims() == ["Edgar_1"]
