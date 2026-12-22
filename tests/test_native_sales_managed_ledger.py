"""KAN-291: book a natively captured non-AGL4 sale onto its managed shipment ledger."""

from __future__ import annotations

import pytest

from truesight_dao_client.server.native import base
from truesight_dao_client.server.native import sales_managed_ledger as mg
from truesight_dao_client.server.native.base import IntakeMeta, NativeContext
from truesight_dao_client.server.sheets import base as sheets_base

MSG = "[SALES EVENT]\n- Item: QR13\n- Sales price: $25"
AGL13 = "https://agroverse.shop/agl13"
LEDGER_ID = "1AbC_ledger-13"
LEDGER_URL = f"https://docs.google.com/spreadsheets/d/{LEDGER_ID}/edit#gid=0"


def _row(status=mg.BOOKING_MARKER, ledger=AGL13, uid="Edgar_1", qr="QR13"):
    r = [""] * 20
    r[0], r[1], r[2], r[3], r[4], r[5] = uid, "m1", MSG, "Gary Teh", qr, 25
    r[6], r[7], r[8], r[9] = ledger, "20261222", "Cacao Nibs 200g", status
    r[15], r[16] = "Kirsten Ritschel", "Gary Teh"
    return r


class Fake:
    def __init__(self, rows):
        self.sales = [["h"] * 20] + rows
        self.listing = [[""] * 11 + [AGL13] + [""] * 15 + [LEDGER_URL]]
        self.ledger = [["x - Item: OTHER_1", "", 5]]
        self.landed = "Transactions!A90:F92"
        self.appends, self.raw = [], []
        self.fail = set()
        self.keys: list = []

    def get_values(self, sid, a1, key_path=None):
        if sid == LEDGER_ID:
            self.keys.append(key_path)
        if "Shipment Ledger Listing" in a1:
            if "listing" in self.fail:
                raise OSError("listing down")
            return self.listing
        if sid == LEDGER_ID:
            if "ledger" in self.fail:
                raise OSError("no Transactions tab")
            return self.ledger
        return [list(r) for r in self.sales]

    def append_rows(self, sid, a1, rows, key_path=None):
        self.keys.append(key_path)
        if "append" in self.fail:
            raise OSError("sheets down")
        self.appends.append((sid, a1, rows))
        return {"updates": {"updatedRange": self.landed}}

    def batch_update(self, sid, data):
        for d in data:
            r = int(d["range"].split("!")[1][1:])
            self.sales[r - 1][mg.QS_STATUS] = d["values"][0][0]

    def update_cell_raw(self, sid, a1, value):
        self.raw.append((a1, value))


@pytest.fixture
def fake(monkeypatch):
    def install(rows):
        f = Fake(rows)
        for name in ("get_values", "append_rows", "batch_update", "update_cell_raw"):
            monkeypatch.setattr(mg.sheets, name, getattr(f, name))
        monkeypatch.setattr(mg.sheets, "appended_rows", sheets_base.appended_rows)
        monkeypatch.setattr(mg.sheets, "quoted_prefix", lambda tab: f"'{tab}'")
        monkeypatch.delenv(mg.TELEGRAM_TOKEN_ENV, raising=False)
        return f

    return install


def _ctx(dry_run=False, intake=True):
    meta = IntakeMeta(text=MSG, update_id="Edgar_1", message_id="m1") if intake else None
    return NativeContext(
        text=MSG, flow=mg.FLOW, mode="shadow" if dry_run else "on", dry_run=dry_run, intake=meta
    )


@pytest.mark.parametrize(
    "url,name",
    [
        ("https://agroverse.shop/agl13", "agl13"),
        ("https://agroverse.shop/shipments/agl13/index.html", "agl13"),
        ("https://agroverse.shop/agl4/", "agl4"),
        ("https://agroverse.shop/agl14.html", "agl14"),
        ("https://truesight.me/sunmint/sunmint-01?x=1#y", "sunmint-01"),
        ("https://agroverse.shop/pp1/extra", "pp1"),
        ("https://agroverse.shop/", ""),
        ("https://agroverse.shop/index", ""),
        ("https://agroverse.shop/-bad-", ""),
        ("https://elsewhere.com/agl13", ""),
        (None, ""),
    ],
)
def test_extract_agl_contract_name(url, name):
    assert mg.extract_agl_contract_name(url) == name


def test_is_managed():
    assert mg.is_managed(AGL13) and mg.is_managed("NA")
    assert not mg.is_managed("https://agroverse.shop/shipments/agl4/index.html")
    assert not mg.is_managed("") and not mg.is_managed(None)


def test_legs_are_the_scripts_dest_rows():
    assert mg.legs_for(_row(), "agl13") == [
        ["20261222", MSG, "Kirsten Ritschel", -1, "Cacao Nibs 200g", "Assets"],
        ["20261222", MSG, "Gary Teh", 25, "USD", "Assets"],
        [
            "20261222",
            MSG,
            "SunMint Tree Planting Contract - agl13",
            1,
            "Cacao Tree To Be Planted",
            "Liability",
        ],
    ]


def test_books_three_legs_and_accounts(fake):
    f = fake([_row()])
    plan = mg.handle(_ctx())
    assert plan.outcome == "ACCOUNTED" and plan.lines == "90,91,92" and plan.contract == "agl13"
    assert f.appends[0][0] == LEDGER_ID and f.appends[0][1] == "'Transactions'!A:F"
    assert f.raw == [("'QR Code Sales'!K2", "90,91,92")]
    assert f.sales[1][mg.QS_STATUS] == "ACCOUNTED"


def test_idempotency_guard_accounts_without_appending(fake):
    f = fake([_row()])
    f.ledger += [
        ["y - Item: QR13", "", ""],  # marker row, no amount: not booked
        ["y - Item: QR13", "", "abc"],
        ["y - Item: QR13", "", "0"],
    ]
    assert mg.booked_qr_codes(LEDGER_ID) == {"OTHER_1"}
    f.ledger.append(["z - Item: QR13", "", "-1"])
    f.ledger.append(["no item here", "", "3"])
    assert mg.booked_qr_codes(LEDGER_ID) == {"OTHER_1", "QR13"}
    plan = mg.handle(_ctx())
    assert plan.outcome == "ACCOUNTED" and f.appends == [] and f.raw == []
    assert f.sales[1][mg.QS_STATUS] == "ACCOUNTED"


def test_dry_run_plans_without_writing(fake):
    f = fake([_row(status="")])
    plan = mg.handle(_ctx(dry_run=True))
    assert plan.outcome == "DRY_RUN" and len(plan.legs) == 3 and f.appends == [] and f.raw == []


def test_dry_run_of_an_unroutable_row_writes_nothing(fake):
    f = fake([_row(status="", ledger="https://agroverse.shop/index")])
    plan = mg.handle(_ctx(dry_run=True))
    assert plan.outcome == "DRY_RUN" and plan.reason and f.raw == []


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [_row(status="")],
        [_row(status="ACCOUNTED")],
        [_row(ledger="https://agroverse.shop/agl4")],
    ],
)
def test_rows_not_handed_over_are_not_applicable(fake, rows):
    f = fake(rows)
    with pytest.raises(mg.NotNativelyCaptured):
        mg.handle(_ctx())
    assert f.appends == []


def test_no_intake_is_not_applicable(fake):
    fake([_row()])
    with pytest.raises(mg.NotNativelyCaptured):
        mg.handle(_ctx(intake=False))


def test_finds_its_row_past_later_unrelated_rows(fake):
    fake([_row(), _row(uid="Edgar_X")])
    assert mg.handle(_ctx()).sales_row == 2


def test_unroutable_contract_blocks(fake):
    f = fake([_row(ledger="https://agroverse.shop/index")])
    plan = mg.handle(_ctx())
    assert plan.outcome == "BLOCKED" and f.sales[1][mg.QS_STATUS] == "BLOCKED"
    assert f.raw[0][1].startswith("BLOCKED: column G does not name a routable ledger")


def test_unresolvable_ledger_blocks(fake, monkeypatch):
    f = fake([_row()])
    f.listing = []
    monkeypatch.setattr(mg, "resolve_redirect", lambda url: "https://agroverse.shop/agl13")
    plan = mg.handle(_ctx())
    assert plan.outcome == "BLOCKED"
    assert "did not redirect to a spreadsheet (got: https://agroverse.shop/agl13)" in f.raw[0][1]
    monkeypatch.setattr(mg, "resolve_redirect", lambda url: "")
    f.sales[1][mg.QS_STATUS] = mg.BOOKING_MARKER
    mg.handle(_ctx())
    assert "(got: nothing)" in f.raw[1][1]


def test_unreachable_ledger_blocks(fake):
    f = fake([_row()])
    f.fail.add("ledger")
    plan = mg.handle(_ctx())
    assert (
        plan.outcome == "BLOCKED"
        and "destination ledger unreachable (no Transactions tab)" in f.raw[0][1]
    )


def test_failed_or_unprovable_append_hands_back(fake):
    f = fake([_row()])
    f.fail.add("append")
    with pytest.raises(OSError):
        mg.handle(_ctx())
    assert f.sales[1][mg.QS_STATUS] == ""
    f.fail.clear()
    f.sales[1][mg.QS_STATUS] = mg.BOOKING_MARKER
    f.landed = "Transactions!A90"
    with pytest.raises(RuntimeError, match="reported rows"):
        mg.handle(_ctx())
    assert f.sales[1][mg.QS_STATUS] == "" and f.raw == []


def test_notifications_only_with_a_token(fake, monkeypatch):
    sent = []
    monkeypatch.setattr(mg.requests, "post", lambda url, json, timeout: sent.append(json["text"]))
    f = fake([_row(), _row(uid="Edgar_2", ledger="https://agroverse.shop/index", qr="")])
    mg.handle(_ctx())
    assert sent == []
    monkeypatch.setenv(mg.TELEGRAM_TOKEN_ENV, "tok")
    f.sales[1][mg.QS_STATUS] = mg.BOOKING_MARKER
    mg.handle(_ctx())
    assert "(agl13) by Gary Teh" in sent[0] and LEDGER_URL in sent[0]
    mg.handle(
        NativeContext(
            text=MSG,
            flow=mg.FLOW,
            mode="on",
            dry_run=False,
            intake=IntakeMeta(text=MSG, update_id="Edgar_2", message_id="m1"),
        )
    )
    assert sent[1].startswith("[BLOCKED] 1 sale row(s)") and "row 3 · " in sent[1]
    f.sales[1][mg.QS_STATUS] = mg.BOOKING_MARKER
    f.sales[1][mg.QS_QR] = ""
    mg.handle(_ctx())  # no QR: no completion message
    assert len(sent) == 2

    def boom(*a, **k):
        raise OSError("network")

    monkeypatch.setattr(mg.requests, "post", boom)
    mg._telegram("x")  # swallowed


# --- redirect resolution -------------------------------------------------------------------


class Resp:
    def __init__(self, code, location=None, text=""):
        self.status_code, self.text = code, text
        self.headers = {"Location": location} if location else {}


def _web(monkeypatch, fake_, script):
    f = fake_([])
    f.listing = [[""] * 11 + [AGL13]]  # listed but no AB
    calls = []

    def get(url, allow_redirects, timeout):
        calls.append(url)
        return script[url]

    monkeypatch.setattr(mg.requests, "get", get)
    return f, calls


def test_listing_lookup_wins(fake):
    fake([])
    assert mg.resolve_redirect(AGL13 + "  ") == LEDGER_URL


def test_http_redirect_chain(fake, monkeypatch):
    _, calls = _web(
        monkeypatch,
        fake,
        {
            AGL13: Resp(302, location="https://agroverse.shop/x"),
            "https://agroverse.shop/x": Resp(
                301, text="<script>window.location.href = '/y'</script>"
            ),
            "https://agroverse.shop/y": Resp(
                200,
                text="<script>window.location.replace('https://docs.google.com/spreadsheets/d/Z/edit')</script>",
            ),
            "https://docs.google.com/spreadsheets/d/Z/edit": Resp(200, text="<html>sheet</html>"),
        },
    )
    assert mg.resolve_redirect(AGL13) == "https://docs.google.com/spreadsheets/d/Z/edit"
    assert len(calls) == 4


def test_meta_refresh_and_dead_ends(fake, monkeypatch):
    _web(
        monkeypatch,
        fake,
        {
            AGL13: Resp(
                200,
                text='<meta http-equiv="refresh" content="0;url=https://docs.google.com/spreadsheets/d/M">',
            ),
            "https://docs.google.com/spreadsheets/d/M": Resp(200),
        },
    )
    assert mg.resolve_redirect(AGL13) == "https://docs.google.com/spreadsheets/d/M"
    _web(monkeypatch, fake, {AGL13: Resp(302)})
    assert mg.resolve_redirect(AGL13) == ""  # redirect with no Location and no script


def test_redirect_loop_and_errors(fake, monkeypatch, caplog):
    _web(monkeypatch, fake, {AGL13: Resp(302, location=AGL13)})
    assert mg.resolve_redirect(AGL13) == "" and "more than 10 redirects" in caplog.text

    f = fake([])
    f.fail.add("listing")

    def boom(*a, **k):
        raise OSError("dns")

    monkeypatch.setattr(mg.requests, "get", boom)
    assert mg.resolve_redirect(AGL13) == ""
    assert "listing lookup failed" in caplog.text and "redirect resolution failed" in caplog.text


# --- sweeper wiring --------------------------------------------------------------------------


def test_open_claims_and_release(fake, caplog):
    f = fake([_row(uid="Edgar_1"), _row(status="ACCOUNTED", uid="Edgar_2"), _row(uid="")])
    assert mg.open_claims() == ["Edgar_1"]
    mg.release(IntakeMeta(text="", update_id="Edgar_2", message_id=""))
    assert f.sales[2][mg.QS_STATUS] == "ACCOUNTED"
    mg.release(IntakeMeta(text="", update_id="Edgar_1", message_id=""))
    assert f.sales[1][mg.QS_STATUS] == ""
    mg.release(IntakeMeta(text="", update_id="Edgar_9", message_id=""))
    assert "no row to release" in caplog.text


def test_spec_wiring():
    assert mg.SPEC.replaces_actions == ("processNonAgl4Transactions",)
    names = list(base.REGISTRY)
    assert names.index("sales_capture") < names.index("sales_managed_ledger")


def test_managed_ledger_io_uses_the_ledger_writer_key(fake, monkeypatch):
    """KAN-285: edgar-dapp-listener cannot edit 17 of 19 managed ledgers."""
    monkeypatch.setenv("DAO_PROTOCOL_CFR_PROGRAM_SA_JSON", "/keys/ledger-manager.json")
    f = fake([_row()])
    mg.handle(_ctx())
    assert f.appends and f.keys and set(f.keys) == {"/keys/ledger-manager.json"}
