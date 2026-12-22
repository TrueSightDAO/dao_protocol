"""KAN-290: book a natively captured AGL4 sale onto the main ledger (three legs, one append)."""

from __future__ import annotations

import pytest

from truesight_dao_client.server.native import base, runner
from truesight_dao_client.server.native import sales_capture as sc
from truesight_dao_client.server.native import sales_main_ledger as ml
from truesight_dao_client.server.native.base import IntakeMeta, NativeContext
from truesight_dao_client.server.sheets import base as sheets_base

MSG = "[SALES EVENT]\n- Item: QR1\n- Sales price: $25"


def _row(status=ml.BOOKING_MARKER, ledger="https://agroverse.shop/agl4", uid="Edgar_1"):
    r = [""] * 20
    r[0], r[1], r[2], r[3], r[4], r[5] = uid, "m1", MSG, "Gary Teh", "QR1", 25
    r[6], r[7], r[8], r[9] = ledger, "20261222", "Cacao Nibs 200g", status
    r[15], r[16] = "Kirsten Ritschel", "Gary Teh"
    return r


class Fake:
    def __init__(self, rows, landed="'offchain transactions'!A7290:G7292"):
        self.sales = [["h"] * 20] + rows
        self.landed = landed
        self.appends, self.cells, self.raw = [], [], []
        self.fail_append = False

    def get_values(self, sid, a1):
        return [list(r) for r in self.sales]

    def append_rows(self, sid, a1, rows):
        if self.fail_append:
            raise OSError("sheets down")
        self.appends.append((sid, a1, rows))
        return {"updates": {"updatedRange": self.landed}}

    def batch_update(self, sid, data):
        for d in data:
            rng = d["range"].split("!")[1]
            r = int(rng[1:])
            self.sales[r - 1][ml.QS_STATUS] = d["values"][0][0]
            self.cells.append((rng, d["values"][0][0]))

    def update_cell_raw(self, sid, a1, value):
        self.raw.append((a1, value))


@pytest.fixture
def fake(monkeypatch):
    def install(rows, **kw):
        f = Fake(rows, **kw)
        for name in ("get_values", "append_rows", "batch_update", "update_cell_raw"):
            monkeypatch.setattr(ml.sheets, name, getattr(f, name))
        monkeypatch.setattr(ml.sheets, "appended_rows", sheets_base.appended_rows)
        monkeypatch.delenv(ml.TELEGRAM_TOKEN_ENV, raising=False)
        return f

    return install


def _ctx(dry_run=False, intake=True):
    meta = IntakeMeta(text=MSG, update_id="Edgar_1", message_id="m1") if intake else None
    return NativeContext(
        text=MSG, flow=ml.FLOW, mode="shadow" if dry_run else "on", dry_run=dry_run, intake=meta
    )


@pytest.mark.parametrize(
    "raw,want",
    [
        ("https://agroverse.shop/agl4", ml.AGL4),
        ("https://agroverse.shop/shipments/agl4", ml.AGL4),
        ("https://agroverse.shop/agl4/?utm_source=telegram", ml.AGL4),
        ("https://agroverse.shop/shipments/agl13/index.html", "https://agroverse.shop/agl13"),
        ("NA", ""),
        (None, ""),
        ("somewhere else", "somewhere else"),
    ],
)
def test_normalize_agroverse_url(raw, want):
    assert ml.normalize_agroverse_url(raw) == want


def test_legs_are_the_scripts_rows_to_insert():
    assert ml.legs_for(_row()) == [
        ["20261222", MSG, "Kirsten Ritschel", -1, "Cacao Nibs 200g", "", True],
        ["20261222", MSG, "Gary Teh", 25, "USD", "", True],
        ["20261222", MSG, ml.TREE_CONTRACT, 1, ml.TREE_CURRENCY, "", True],
    ]
    bare = _row()
    bare[15] = bare[16] = ""
    bare[5] = ""
    legs = ml.legs_for(bare)
    assert legs[0][2] == legs[1][2] == "Gary Teh" and legs[1][3] == 0  # col D fallback, price 0


def test_books_three_legs_in_one_append_then_tokenizes(fake):
    f = fake([_row()])
    plan = ml.handle(_ctx())
    assert plan.outcome == "TOKENIZED" and plan.lines == "7290,7291,7292"
    assert len(f.appends) == 1 and len(f.appends[0][2]) == 3
    assert f.appends[0][1] == "'offchain transactions'!A:G"
    assert f.raw == [("'QR Code Sales'!K2", "7290,7291,7292")]
    assert f.sales[1][ml.QS_STATUS] == "TOKENIZED"


def test_dry_run_plans_without_writing(fake):
    f = fake([_row(status="")])
    plan = ml.handle(_ctx(dry_run=True))
    assert plan.outcome == "DRY_RUN" and len(plan.legs) == 3 and f.appends == []


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [_row(status="")],  # captured by the script: blank J is the tokenizer's
        [_row(status="TOKENIZED")],
        [_row(ledger="https://agroverse.shop/agl13")],
    ],
)
def test_rows_not_handed_over_are_not_applicable(fake, rows):
    f = fake(rows)
    with pytest.raises(ml.NotNativelyCaptured):
        ml.handle(_ctx())
    assert f.appends == []


def test_no_intake_is_not_applicable(fake):
    fake([_row()])
    with pytest.raises(ml.NotNativelyCaptured):
        ml.handle(_ctx(intake=False))


def test_a_failed_append_hands_the_row_back_and_raises(fake):
    f = fake([_row()])
    f.fail_append = True
    with pytest.raises(OSError):
        ml.handle(_ctx())
    assert f.sales[1][ml.QS_STATUS] == ""  # the script's tokenizer will book it
    assert f.raw == []


def test_an_unprovable_append_is_treated_as_failed(fake):
    f = fake([_row()], landed="'offchain transactions'!A7290:G7290")
    with pytest.raises(RuntimeError, match="reported rows"):
        ml.handle(_ctx())
    assert f.sales[1][ml.QS_STATUS] == ""


def test_notification_only_with_a_token(fake, monkeypatch):
    sent = []
    monkeypatch.setattr(ml.requests, "post", lambda url, json, timeout: sent.append(json))
    fake([_row()])
    ml.handle(_ctx())
    assert sent == []
    monkeypatch.setenv(ml.TELEGRAM_TOKEN_ENV, "tok")
    ml._notify("QR1", "Gary Teh")
    assert sent[0]["chat_id"] == ml.TELEGRAM_CHAT_ID and "QR1" in sent[0]["text"]
    ml._notify("", "Gary Teh")
    assert len(sent) == 1

    def boom(*a, **k):
        raise OSError("network")

    monkeypatch.setattr(ml.requests, "post", boom)
    ml._notify("QR1", "Gary Teh")  # swallowed


def test_open_claims_and_release(fake, caplog):
    f = fake([_row(uid="Edgar_1"), _row(status="TOKENIZED", uid="Edgar_2"), _row(uid="")])
    assert ml.open_claims() == ["Edgar_1"]
    ml.release(IntakeMeta(text="", update_id="Edgar_2", message_id=""))
    assert f.sales[2][ml.QS_STATUS] == "TOKENIZED"  # booked rows are never re-exposed
    ml.release(IntakeMeta(text="", update_id="Edgar_1", message_id=""))
    assert f.sales[1][ml.QS_STATUS] == ""
    ml.release(IntakeMeta(text="", update_id="Edgar_9", message_id=""))
    assert "no row to release" in caplog.text


def test_spec_wiring():
    assert ml.SPEC.replaces_actions == ("processTokenizedTransactions",)
    assert ml.SPEC.release is ml.release and ml.SPEC.open_claims is ml.open_claims
    names = list(base.REGISTRY)
    assert names.index("sales_capture") < names.index("sales_main_ledger")  # capture runs first


# --- capture hands AGL4 sales over only when booking is ON --------------------------------


def test_capture_hands_over_each_sale_to_the_flow_that_owns_it(monkeypatch):
    from truesight_dao_client.server.native import sales_managed_ledger as mg

    for k in ("DAO_PROTOCOL_NATIVE_SALES_MAIN_LEDGER", "DAO_PROTOCOL_NATIVE_SALES_MANAGED_LEDGER"):
        monkeypatch.delenv(k, raising=False)
    assert sc._booking_handoff("https://agroverse.shop/agl4") == ""
    assert sc._booking_handoff("https://agroverse.shop/agl13") == ""
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_SALES_MAIN_LEDGER", "on")
    assert sc._booking_handoff("https://agroverse.shop/shipments/agl4") == ml.BOOKING_MARKER
    assert sc._booking_handoff("https://agroverse.shop/agl13") == ""
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_SALES_MANAGED_LEDGER", "on")
    assert sc._booking_handoff("https://agroverse.shop/agl13") == mg.BOOKING_MARKER
    assert sc._booking_handoff("") == ""
    # no flow owns it (both Apps Script tokenizers skip it too): never handed over
    assert sc._booking_handoff("https://truesight.me/sunmint/agl4") == ""
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_SALES_MAIN_LEDGER", "shadow")
    assert sc._booking_handoff("https://agroverse.shop/agl4") == ""


def test_capture_writes_the_marker_into_col_j(monkeypatch):
    from tests.test_native_sales_capture import SALE, FakeSheets, _meta

    f = FakeSheets()
    for name in ("get_values", "append_row_raw", "batch_update", "quoted_prefix"):
        monkeypatch.setattr(sc.sheets, name, getattr(f, name))
    f.tabs[(sc.MAIN_LEDGER_ID, sc.QR_TAB)][1][2] = "https://agroverse.shop/agl4"
    f.tabs[(sc.MAIN_LEDGER_ID, sc.LEDGER_LISTING_TAB)][1][11] = "https://agroverse.shop/agl4"
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_SALES_MAIN_LEDGER", "on")
    from datetime import datetime, timezone

    plan = sc.build_plan(_meta(SALE), datetime(2026, 12, 22, tzinfo=timezone.utc))
    assert plan.sales_row[9] == ml.BOOKING_MARKER


# --- runner: NotApplicable is SKIPPED, not FAILED -----------------------------------------


def test_runner_treats_not_applicable_as_skipped(monkeypatch):
    released, reported = [], []

    def handler(ctx):
        raise base.NotApplicable("not mine")

    spec = base.FlowSpec(
        name="kan290_probe",
        event_tags=("[KAN290 PROBE]",),
        spreadsheet_id="s",
        handler=handler,
        claim=lambda meta: None,
        release=lambda meta: released.append(meta.update_id),
    )
    monkeypatch.setitem(base.REGISTRY, spec.name, spec)
    monkeypatch.setattr(runner, "resolve_mode", lambda name: runner.MODE_ON)
    monkeypatch.setattr(runner, "report", lambda exc, flow: reported.append(flow))
    meta = IntakeMeta(text="t", update_id="Edgar_1", message_id="m")
    results = runner.run_for_event("[KAN290 PROBE] x", intake=meta, claimed=(spec.name,))
    assert [r.status for r in results if r.flow == spec.name] == [runner.SKIPPED]
    assert released == ["Edgar_1"] and reported == []


# --- sheets helpers ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "resp,rows",
    [
        ({"updates": {"updatedRange": "'offchain transactions'!A7290:G7292"}}, [7290, 7291, 7292]),
        ({"updates": {"updatedRange": "Sheet1!A5:G5"}}, [5]),
        ({"updates": {"updatedRange": "Sheet1!A5"}}, [5]),
        ({"updates": {}}, []),
        ({}, []),
        (None, []),
    ],
)
def test_appended_rows(resp, rows):
    assert sheets_base.appended_rows(resp) == rows


def test_append_rows_and_update_cell_raw_call_the_api(monkeypatch):
    calls = {}

    class Req:
        def __init__(self, kind, kw):
            calls[kind] = kw

        def execute(self):
            return {"ok": True}

    class Values:
        def append(self, **kw):
            return Req("append", kw)

        def update(self, **kw):
            return Req("update", kw)

        def get(self, **kw):
            class G:
                def execute(self_inner):
                    return {"values": [["a"], ["b"]]}

            return G()

    class Svc:
        def spreadsheets(self):
            class S:
                def values(self_inner):
                    return Values()

            return S()

    monkeypatch.setattr(sheets_base, "sheets_service", lambda key_path=None: Svc())
    sheets_base.append_rows("sid", "'offchain transactions'!A:G", [["1", "x"], ["2", "y"]])
    assert calls["append"]["range"] == "'offchain transactions'!A3:G3"
    assert calls["append"]["body"]["values"] == [[1, "x"], [2, "y"]]
    assert calls["append"]["valueInputOption"] == "USER_ENTERED"
    sheets_base.update_cell_raw("sid", "'QR Code Sales'!K2", "7290,7291")
    assert calls["update"]["valueInputOption"] == "RAW"
    assert calls["update"]["body"] == {"values": [["7290,7291"]]}


def test_finds_its_row_past_later_unrelated_rows(fake):
    f = fake([_row(), _row(uid="Edgar_X")])
    assert ml.handle(_ctx()).sales_row == 2
    assert f.sales[1][ml.QS_STATUS] == "TOKENIZED"
