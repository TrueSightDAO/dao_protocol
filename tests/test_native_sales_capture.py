"""KAN-289: [SALES EVENT] capture, native. Golden rows are the script's own rowToAppend."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from truesight_dao_client.server.native import sales_capture as sc
from truesight_dao_client.server.native.base import LEDGER_WRITER_SA_ENV, IntakeMeta, NativeContext

NOW = datetime(2026, 12, 22, 15, 0, 0, tzinfo=timezone.utc)  # 07:00 in Los Angeles
QR = "2024OSCAR_20250711_NIBS_11"
LEDGER = "https://agroverse.shop/agl13"


def _qr_row(code, ledger=LEDGER, inv="Cacao Nibs 200g"):
    row = [""] * 35
    row[0], row[2], row[3], row[8] = code, ledger, "MINTED", inv
    return row


class FakeSheets:
    def __init__(self):
        self.tabs = {
            (sc.OPS_SHEET_ID, sc.CHAT_LOGS_TAB): [
                ["update_id", "chat", "", "message_id"],
                ["Edgar_1", "-100123", "", "m1", "Edgar", "", "x", "", "", "", "", "20261222"],
            ],
            (sc.OPS_SHEET_ID, sc.SALES_TAB): [["h"] * 20],
            (sc.MAIN_LEDGER_ID, sc.CONTRIBUTORS_TAB): [
                ["Name", "", "", "", "", "", "", "Handle"],
                ["Kirsten Ritschel", "", "", "", "", "", "", "@kiki"],
                ["Gary Teh", "", "", "", "", "", "", "@garyjob"],
            ],
            (sc.MAIN_LEDGER_ID, sc.QR_TAB): [["QR Code"], _qr_row(QR), _qr_row("2024A_1_2", "")],
            (sc.MAIN_LEDGER_ID, sc.LEDGER_LISTING_TAB): [["Name"], [""] * 11 + [LEDGER], ["x"]],
            (sc.MAIN_LEDGER_ID, sc.STRIPE_TAB): [["h"], ["", "", "cs_live_abc"]],
        }
        self.batches = []
        self.keys = []
        self.appends = []

    def _tab(self, sid, a1):
        tab = a1.split("!")[0].strip("'")
        return self.tabs.setdefault((sid, tab), [])

    def get_values(self, sid, a1):
        return [list(r) for r in self._tab(sid, a1)]

    def append_row_raw(self, sid, a1, row):
        self.appends.append((sid, a1, list(row)))
        self._tab(sid, a1).append(list(row))

    def batch_update(self, sid, data, key_path=None):
        self.batches.append((sid, data))
        self.keys.append(key_path)
        for d in data:
            tab, rng = d["range"].split("!")
            if tab.strip("'") == sc.SALES_TAB and ":" in rng:
                r = int("".join(ch for ch in rng.split(":")[0] if ch.isdigit()))
                rows = self.tabs[(sid, sc.SALES_TAB)]
                if rng.startswith("A") and rng.split(":")[1].startswith("T"):
                    rows[r - 1] = list(d["values"][0])
                elif rng.startswith("A"):
                    rows[r - 1][0:2] = d["values"][0]
            elif tab.strip("'") == sc.SALES_TAB:
                r = int("".join(ch for ch in rng if ch.isdigit()))
                self.tabs[(sid, sc.SALES_TAB)][r - 1][sc.QS_STATUS] = d["values"][0][0]

    def quoted_prefix(self, tab):
        return f"'{tab}'"


@pytest.fixture
def fake(monkeypatch):
    f = FakeSheets()
    for name in ("get_values", "append_row_raw", "batch_update", "quoted_prefix"):
        monkeypatch.setattr(sc.sheets, name, getattr(f, name))
    monkeypatch.delenv(sc.TELEGRAM_TOKEN_ENV, raising=False)
    return f


def _msg(**fields):
    lines = ["[SALES EVENT]"] + [f"- {k}: {v}" for k, v in fields.items()]
    return "\n".join(lines + ["--------", "My Digital Signature: x"])


def _meta(text, uid="Edgar_1", mid="m1"):
    return IntakeMeta(text=text, update_id=uid, message_id=mid)


SALE = _msg(
    **{
        "Item": QR,
        "Sales price": "$25",
        "Sold by": "Kirsten Ritschel",
        "Cash proceeds collected by": "Gary Teh",
        "Owner email": "buyer@example.com",
        "Buyer Name": "Ana Buyer",
        "Stripe Session ID": "cs_live_abc",
        "Shipping Provider": "UPS",
        "Tracking number": "1Z999",
    }
)


# --- parse ---------------------------------------------------------------------------


def test_parse_reads_every_field():
    s = sc.parse(SALE)
    assert (s.qr_code, s.sale_price, s.sold_by, s.cash_proceeds_collected_by) == (
        QR,
        25.0,
        "Kirsten Ritschel",
        "Gary Teh",
    )
    assert s.owner_email == s.buyer_email == "buyer@example.com"
    assert (s.buyer_name, s.stripe_session_id, s.shipping_provider, s.tracking_number) == (
        "Ana Buyer",
        "cs_live_abc",
        "UPS",
        "1Z999",
    )


def test_parse_optional_field_rules():
    text = "[SALES EVENT]\n- Item: Q\n- Sales price: 12.50\n- Owner email:\n- Buyer: Bo\n- Buyer Email: (none)\n- Tracking number: none"
    s = sc.parse(text)
    assert s.sale_price == 12.5 and s.owner_email == "" and s.buyer_name == "Bo"
    assert s.buyer_email == "" and s.tracking_number == ""


def test_parse_missing_item_or_price_is_empty_and_dashes_normalised():
    assert sc.parse("[SALES EVENT]\n- Sales price: 5").qr_code == ""
    assert sc.parse("[SALES EVENT]\n- Item: Q").sale_price is None
    assert sc.parse("[SALES EVENT]\n– Item: Q\n- Sales price: 5").qr_code == "Q"
    assert sc.normalize_message(None) == ""  # type: ignore[arg-type]
    assert sc.normalize_message("a b") == "a\nb"


@pytest.mark.parametrize(
    "value,leak",
    [
        ("", False),
        (None, False),
        ("- Stripe Session ID:", True),
        ("a@b.co", False),
        ("Submission Source: dao_client / cash sale", True),
        ("Note:", False),
        ("anonymous cash sale - no customer email", False),
    ],
)
def test_label_leak_guard(value, leak):
    assert sc.looks_like_label_leak(value) is leak


def test_label_leak_values_are_dropped_by_the_optional_parser():
    assert sc._optional_field("- Owner email: Shipping Provider: UPS", "Owner email") == ""


def test_dedupe_key_and_price_cell_and_col_letter():
    assert sc.dedupe_key(SALE) == QR
    assert sc._price_cell(25.0) == 25 and isinstance(sc._price_cell(25.0), int)
    assert sc._price_cell(12.5) == 12.5
    assert sc.col_letter(0) == "A" and sc.col_letter(26) == "AA" and sc.col_letter(34) == "AI"


# --- contributors / ledger helpers -------------------------------------------------------


def test_contributor_validation_and_name_resolution(fake):
    rows = sc._contributors()
    assert sc.is_valid_contributor("Gary Teh", rows)
    assert sc.is_valid_contributor("@kiki", rows) and sc.is_valid_contributor("kiki", rows)
    assert not sc.is_valid_contributor("Nobody", rows)
    assert sc.reporter_name("Gary Teh", rows) == "Gary Teh"
    assert sc.reporter_name("kiki", rows) == "Kirsten Ritschel"
    assert sc.reporter_name("Nobody", rows) == "Nobody"


def test_ledger_url_rules(fake):
    qr_rows, valid = sc._qr_rows(), sc._valid_ledger_urls()
    assert valid == {LEDGER}
    assert sc.ledger_url_for(QR, qr_rows, valid) == LEDGER
    assert sc.ledger_url_for("", qr_rows, valid) == ""
    assert sc.ledger_url_for("NOPE", qr_rows, valid) == ""
    assert sc.ledger_url_for("2024A_1_2", qr_rows, valid) == ""  # blank col C
    fake.tabs[(sc.MAIN_LEDGER_ID, sc.QR_TAB)].append(_qr_row("Q2"))
    fake.tabs[(sc.MAIN_LEDGER_ID, sc.QR_TAB)].append(_qr_row("Q3", "https://agroverse.shop/agl4"))
    qr_rows = sc._qr_rows()
    assert sc.ledger_url_for(f"{QR}, Q2, NOPE", qr_rows, valid) == LEDGER  # all agree
    valid.add("https://agroverse.shop/agl4")
    assert sc.ledger_url_for(f"{QR}, Q3", qr_rows, valid) == ""  # disagree -> blank


def test_known_qr_helpers():
    on = {"2024OSCAR_20250812_3"}
    assert sc.find_any_known_qr("sold 2024OSCAR_20250812_3 today", on) == "2024OSCAR_20250812_3"
    assert sc.find_any_known_qr("nothing", on) == ""
    assert sc.find_any_known_qr("2024X_1_1 then 2024OSCAR_20250812_3", on) == "2024OSCAR_20250812_3"
    assert sc.hinted_qr("qr_code=ABC_1") == "ABC_1"
    assert sc.hinted_qr("[QR CODE EVENT] ABC_2") == "ABC_2"
    assert sc.hinted_qr("- Item: ABC 3") == "ABC 3"
    assert sc.hinted_qr("x 2024OSCAR_20260330_37 y") == "2024OSCAR_20260330_37"
    assert sc.hinted_qr("") == ""


# --- build_plan ---------------------------------------------------------------------------


def test_a_full_sale_is_the_scripts_row_to_append(fake):
    plan = sc.build_plan(_meta(SALE), NOW)
    assert plan.outcome == "CAPTURED"
    assert plan.sales_row == [
        "Edgar_1",
        "m1",
        SALE,
        "Gary Teh",
        QR,
        25,
        LEDGER,
        "20261222",
        "Cacao Nibs 200g",
        "",
        "",
        "buyer@example.com",
        "cs_live_abc",
        "UPS",
        "1Z999",
        "Kirsten Ritschel",
        "Gary Teh",
        "",
        "Ana Buyer",
        "buyer@example.com",
    ]
    assert plan.qr_cells == {
        "D2": "SOLD",
        "AA2": "2026-12-22 07:00:00",
        "L2": "buyer@example.com",
        "AI2": "Ana Buyer",
    }
    assert plan.stripe_cells == {"M2": "UPS", "N2": "1Z999", "P2": QR}
    assert plan.notify_chat_id == "-100123" and plan.sold_by == "Kirsten Ritschel"


def test_sold_by_falls_back_to_the_chat_log_contributor(fake):
    fake.tabs[(sc.OPS_SHEET_ID, sc.CHAT_LOGS_TAB)][1][4] = "@garyjob"
    plan = sc.build_plan(_meta(_msg(Item=QR, **{"Sales price": "9"})), NOW)
    assert plan.sales_row[15] == "@garyjob"  # getReporterName(null, '@garyjob') keeps it
    assert plan.sales_row[3] == "@garyjob"


def test_unknown_qr_still_captures_without_qr_writes(fake):
    plan = sc.build_plan(
        _meta(_msg(Item="NOPE_1", **{"Sales price": "9", "Sold by": "Gary Teh"})), NOW
    )
    assert plan.outcome == "CAPTURED" and plan.qr_cells == {} and plan.sales_row[8] == ""


def test_a_leaked_owner_email_is_not_written_to_the_qr_row(fake, monkeypatch):
    monkeypatch.setattr(
        sc, "_optional_field", lambda m, label: "- Leak:" if label == "Owner email" else ""
    )
    plan = sc.build_plan(_meta(_msg(Item=QR, **{"Sales price": "9", "Sold by": "Gary Teh"})), NOW)
    assert "L2" not in plan.qr_cells


def test_ignored_outcomes(fake):
    fake.tabs[(sc.OPS_SHEET_ID, sc.SALES_TAB)].append(["Edgar_0", "m0", "t", "", QR])
    dup = sc.build_plan(_meta(SALE), NOW)
    assert dup.outcome == "IGNORED" and dup.remark == sc.REMARK_DUPLICATE
    assert dup.sales_row[:3] == ["Edgar_1", "m1", SALE] and dup.sales_row[9] == "IGNORED"
    assert dup.sales_row[7] == "20261222" and len(dup.sales_row) == sc.SALES_WIDTH

    no_price_known = sc.build_plan(_meta(_msg(Item=QR)), NOW)
    assert no_price_known.remark == sc.REMARK_SKIPPED_DUPLICATE_QR

    bad = sc.build_plan(_meta(_msg(Item="NEW_1", **{"Sales price": "9", "Sold by": "Nobody"})), NOW)
    assert bad.remark == sc.REMARK_BAD_CONTRIBUTOR
    bad_cash = sc.build_plan(
        _meta(
            _msg(
                Item="NEW_1",
                **{"Sales price": "9", "Sold by": "Gary Teh", "Cash proceeds collected by": "X"},
            )
        ),
        NOW,
    )
    assert bad_cash.remark == sc.REMARK_BAD_CONTRIBUTOR


def test_no_structured_sale_and_no_known_qr_needs_grok(fake):
    with pytest.raises(sc.NeedsGrok):
        sc.build_plan(_meta("[SALES EVENT]\n- Sales price: 5"), NOW)
    fake.tabs[(sc.OPS_SHEET_ID, sc.SALES_TAB)].append(["Edgar_0", "m0", "t", "", "OTHER_1"])
    with pytest.raises(sc.NeedsGrok):
        sc.build_plan(_meta("[SALES EVENT]\n- Sales price: 5"), NOW)


def test_our_own_stub_is_not_a_duplicate(fake):
    sc.claim(_meta(SALE))
    fake.tabs[(sc.OPS_SHEET_ID, sc.SALES_TAB)][-1][sc.QS_QR] = QR  # as if half-completed
    assert sc.build_plan(_meta(SALE), NOW).outcome == "CAPTURED"


def test_stripe_writes(fake):
    assert sc._stripe_writes(sc.Sale(qr_code=QR, stripe_session_id="")) == {}
    assert sc._stripe_writes(sc.Sale(qr_code=QR, stripe_session_id="pi_123")) == {}
    assert sc._stripe_writes(sc.Sale(qr_code=QR, stripe_session_id="cs_test_zzz")) == {}
    assert sc._stripe_writes(sc.Sale(qr_code=QR, stripe_session_id="cs_live_abc")) == {"P2": QR}


def test_missing_chat_log_row_gives_blank_date(fake):
    plan = sc.build_plan(_meta(SALE, mid="unknown"), NOW)
    assert plan.sales_row[7] == "" and plan.notify_chat_id == ""


# --- claim / release / open_claims / handle -------------------------------------------------


def test_claim_then_handle_completes_the_stub_in_place(fake):
    meta = _meta(SALE)
    sc.claim(meta)
    stub = fake.tabs[(sc.OPS_SHEET_ID, sc.SALES_TAB)][1]
    assert stub[0] == "Edgar_1" and stub[1] == "m1" and stub[9] == sc.CLAIMED_BY
    assert sc.open_claims() == ["Edgar_1"]
    plan = sc.handle(NativeContext(text=SALE, flow=sc.FLOW, mode="on", dry_run=False, intake=meta))
    assert plan.outcome == "CAPTURED"
    assert fake.tabs[(sc.OPS_SHEET_ID, sc.SALES_TAB)][1] == plan.sales_row
    sids = [sid for sid, _ in fake.batches]
    assert sids.count(sc.MAIN_LEDGER_ID) == 2  # QR row + Stripe row
    assert sc.open_claims() == []


def test_handle_writes_the_stripe_row_with_the_ledger_manager_key(fake, monkeypatch):
    # KAN-335: the Stripe tab is protected; only the ledger-manager SA may edit it.
    monkeypatch.setenv(LEDGER_WRITER_SA_ENV, "/keys/ledger.json")
    meta = _meta(SALE)
    sc.claim(meta)
    sc.handle(NativeContext(text=SALE, flow=sc.FLOW, mode="on", dry_run=False, intake=meta))
    stripe = [
        k
        for (sid, data), k in zip(fake.batches, fake.keys)
        if any(sc.STRIPE_TAB in d["range"] for d in data)
    ]
    assert stripe == ["/keys/ledger.json"]
    others = [
        k
        for (sid, data), k in zip(fake.batches, fake.keys)
        if not any(sc.STRIPE_TAB in d["range"] for d in data)
    ]
    assert others and all(k is None for k in others)


def test_handle_ignored_writes_no_qr_or_stripe_cells(fake):
    text = _msg(Item="NEW_1", **{"Sales price": "9", "Sold by": "Nobody"})
    meta = _meta(text)
    sc.claim(meta)
    plan = sc.handle(NativeContext(text=text, flow=sc.FLOW, mode="on", dry_run=False, intake=meta))
    assert plan.outcome == "IGNORED"
    assert [sid for sid, _ in fake.batches] == [sc.OPS_SHEET_ID]


def test_handle_dry_run_writes_nothing_and_guards(fake):
    meta = _meta(SALE)
    plan = sc.handle(
        NativeContext(text=SALE, flow=sc.FLOW, mode="shadow", dry_run=True, intake=meta)
    )
    assert plan.outcome == "CAPTURED" and fake.batches == []
    with pytest.raises(RuntimeError, match="no intake"):
        sc.handle(NativeContext(text=SALE, flow=sc.FLOW, mode="on", dry_run=False))
    with pytest.raises(RuntimeError, match="vanished"):
        sc.handle(NativeContext(text=SALE, flow=sc.FLOW, mode="on", dry_run=False, intake=meta))


def test_release_hands_only_our_unfinished_claim_back(fake, caplog):
    meta = _meta(SALE)
    fake.tabs[(sc.OPS_SHEET_ID, sc.SALES_TAB)].append(["Edgar_other", "mX"])
    sc.release(meta)  # nothing claimed yet
    assert "no claim row" in caplog.text
    sc.claim(meta)
    sc.release(meta)
    stub = fake.tabs[(sc.OPS_SHEET_ID, sc.SALES_TAB)][2]
    assert stub[0:2] == ["", ""] and stub[9] == sc.RELEASED_BY
    # a completed row is never re-exposed
    meta2 = _meta(SALE, uid="Edgar_2", mid="m2")
    sc.claim(meta2)
    fake.tabs[(sc.OPS_SHEET_ID, sc.SALES_TAB)][3][sc.QS_STATUS] = ""
    sc.release(meta2)
    assert "NOT releasing" in caplog.text
    assert fake.tabs[(sc.OPS_SHEET_ID, sc.SALES_TAB)][3][0] == "Edgar_2"


def test_notification_sent_only_with_a_token(fake, monkeypatch):
    sent = []
    monkeypatch.setattr(sc.requests, "post", lambda url, json, timeout: sent.append(json))
    meta = _meta(SALE)
    sc.claim(meta)
    sc.handle(NativeContext(text=SALE, flow=sc.FLOW, mode="on", dry_run=False, intake=meta))
    assert sent == []
    monkeypatch.setenv(sc.TELEGRAM_TOKEN_ENV, "tok")
    plan = sc.build_plan(meta, NOW)
    sc._notify(plan)
    assert sent[0]["chat_id"] == "-100123" and QR in sent[0]["text"]
    assert "Cacao Nibs 200g by Kirsten Ritschel" in sent[0]["text"]
    plan.sales_row[8] = ""
    sc._notify(plan)
    assert "detected Unknown by" in sent[1]["text"]

    def boom(*a, **k):
        raise OSError("network")

    monkeypatch.setattr(sc.requests, "post", boom)
    sc._notify(plan)  # swallowed


def test_registered_and_replaces_the_sales_processing_action():
    assert sc.SPEC.replaces_actions == ("parseTelegramChatLogs",)
    assert sc.SPEC.open_claims is sc.open_claims and sc.SPEC.claim is sc.claim
