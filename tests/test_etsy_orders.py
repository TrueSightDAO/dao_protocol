"""KAN-341: Etsy order sync (jobs/etsy_orders.py)."""

from __future__ import annotations

import pytest

from truesight_dao_client.server.config import get_settings
from truesight_dao_client.server.jobs import etsy_orders as eo
from truesight_dao_client.server.services import etsy

NOW = 1_798_329_600.0  # 2026-12-27T00:00:00Z


def receipt(rid=4294465664, paid=True, shipped=False, created=NOW - 3600, **kw):
    r = {
        "receipt_id": rid,
        "name": "Luis De Leon",
        "buyer_email": "buyer@example.com",
        "formatted_address": "Luis De Leon\n333 Bronx River RD\nYONKERS, NY 10704\nUnited States",
        "is_paid": paid,
        "is_shipped": shipped,
        "created_timestamp": created,
        "subtotal": {"amount": 3000, "divisor": 100, "currency_code": "USD"},
        "total_shipping_cost": {"amount": 851, "divisor": 100, "currency_code": "USD"},
        "total_tax_cost": {"amount": 0, "divisor": 100, "currency_code": "USD"},
        "grandtotal": {"amount": 3851, "divisor": 100, "currency_code": "USD"},
        "transactions": [
            {
                "title": "Amazon Rainforest Ceremonial Cacao 200g",
                "quantity": 1,
                "variations": [{"formatted_name": "Size", "formatted_value": "200g"}],
            }
        ],
    }
    r.update(kw)
    return r


def test_money():
    assert eo.money({"amount": 3851, "divisor": 100}) == 38.51
    assert eo.money({"amount": 5, "divisor": 1}) == 5.0
    assert eo.money(None) == 0.0
    assert eo.money({}) == 0.0


def test_build_row():
    row = eo.build_row(receipt(), "2026-12-27T00:00:00Z")
    assert len(row) == len(eo.HEADERS)
    assert row[:4] == ["4294465664", "2026-12-26 23:00:00", "Luis De Leon", "buyer@example.com"]
    assert row[4] == "Amazon Rainforest Ceremonial Cacao 200g (Size: 200g) (x1)"
    assert row[5:11] == [1, 30.0, 8.51, 0.0, 38.51, "USD"]
    assert row[11] == "Luis De Leon 333 Bronx River RD YONKERS, NY 10704 United States"
    assert row[12] == "No" and row[16] == "2026-12-27T00:00:00Z"


def test_build_row_fallbacks():
    r = receipt(
        formatted_address="",
        transactions=[{"quantity": 2}, {"title": " Bar ", "quantity": 1}],
        grandtotal={"amount": 100, "divisor": 100},
        name=None,
        buyer_email=None,
        created_timestamp=None,
        first_line="1 Main St",
        city="Yonkers",
        is_shipped=True,
    )
    row = eo.build_row(r, "t")
    assert row[1] == "" and row[2] == "" and row[3] == ""
    assert row[4] == "Etsy item (x2); Bar (x1)" and row[5] == 3
    assert row[10] == "USD"
    assert row[11] == "1 Main St, Yonkers"
    assert row[12] == "Yes"


def test_ordered_uses_create_timestamp_fallback():
    r = receipt(created_timestamp=None, create_timestamp=NOW)
    assert eo._ordered(r) == "2026-12-27 00:00:00"


def test_notification_text():
    subject, body = eo.notification(eo.build_row(receipt(), "t"))
    assert subject == "[Etsy] New Order: Luis De Leon - $38.51"
    assert "Etsy receipt: 4294465664" in body
    assert "Shipping charged: $8.51" in body
    assert "https://www.etsy.com/your/orders/sold?order_id=4294465664" in body


def test_notification_other_currency_and_no_name():
    row = eo.build_row(receipt(name="", grandtotal={"amount": 100, "currency_code": "EUR"}), "t")
    subject, _ = eo.notification(row)
    assert subject == "[Etsy] New Order: Unknown - EUR 1.00"


def test_fetch_receipts_paginates(monkeypatch):
    calls = []

    def fake_get(path, params=None, auth=True):
        calls.append((path, dict(params)))
        n = eo.PAGE if params["offset"] == 0 else 3
        return {"results": [{"receipt_id": i} for i in range(n)]}

    monkeypatch.setattr(eo.etsy, "get", fake_get)
    monkeypatch.setattr(eo.etsy, "shop_id", lambda: "63068289")
    out = eo.fetch_receipts(123)
    assert len(out) == eo.PAGE + 3
    assert calls[0][0] == "/application/shops/63068289/receipts"
    assert calls[0][1]["min_created"] == 123 and calls[1][1]["offset"] == eo.PAGE


def test_fetch_receipts_stops_at_max_pages(monkeypatch):
    monkeypatch.setattr(eo.etsy, "get", lambda p, params=None: {"results": [{}] * eo.PAGE})
    monkeypatch.setattr(eo.etsy, "shop_id", lambda: "1")
    assert len(eo.fetch_receipts(0)) == eo.PAGE * eo.MAX_PAGES


# -- sheet + run ----------------------------------------------------------------------


class FakeSheets:
    def __init__(self, rows=None, missing=False):
        self.rows = rows
        self.missing = missing
        self.appended = []
        self.updates = []
        self.added_tab = False

    def get_values(self, sid, a1, **_):
        if self.missing:
            raise RuntimeError("Unable to parse range")
        return self.rows or []

    def batch_update(self, sid, data, **_):
        self.updates += data

    def append_row(self, sid, a1, row, **_):
        self.appended.append(row)

    def sheets_service(self, key_path=None):
        outer = self

        class _Req:
            def execute(self):
                outer.added_tab = True
                outer.missing = False

        class _S:
            def spreadsheets(self):
                return self

            def batchUpdate(self, spreadsheetId, body):
                assert body["requests"][0]["addSheet"]["properties"]["title"] == eo.TAB
                return _Req()

        return _S()


@pytest.fixture
def fs(monkeypatch):
    f = FakeSheets(rows=[eo.HEADERS])
    for name in ("get_values", "batch_update", "append_row", "sheets_service"):
        monkeypatch.setattr(eo.sheets, name, getattr(f, name))
    return f


@pytest.fixture
def mail(monkeypatch, tmp_path):
    token = tmp_path / "gmail.json"
    token.write_text("{}")
    monkeypatch.setenv("DAO_PROTOCOL_GMAIL_TOKEN_JSON", str(token))
    monkeypatch.setenv("DAO_PROTOCOL_ORDER_NOTIFICATION_EMAIL", "admin@example.com")
    get_settings.cache_clear()
    sent = []
    monkeypatch.setattr(eo.order_notification, "_gmail_send", lambda m, t, s: sent.append(m))
    yield sent
    get_settings.cache_clear()


def _receipts(monkeypatch, receipts):
    monkeypatch.setattr(eo, "fetch_receipts", lambda min_created: receipts)


def test_run_not_connected(monkeypatch, fs):
    def boom(min_created):
        raise etsy.NotConnected("x")

    monkeypatch.setattr(eo, "fetch_receipts", boom)
    assert eo.run(now=NOW)["skipped"].startswith("not connected")
    assert fs.appended == []


def test_run_appends_new_paid_receipts_once_and_notifies(monkeypatch, fs, mail):
    _receipts(
        monkeypatch,
        [
            receipt(rid=2, created=NOW - 10),
            receipt(rid=1, created=NOW - 20),
            receipt(rid=3, paid=False),
        ],
    )
    result = eo.run(now=NOW)
    assert result == {"new": 2, "shipped_updates": 0, "skipped": ""}
    assert [r[0] for r in fs.appended] == ["1", "2"]  # oldest first
    assert len(mail) == 2 and mail[0]["To"] == "admin@example.com"
    assert mail[0]["Subject"].startswith("[Etsy] New Order")


def test_run_duplicate_in_one_fetch_is_written_once(monkeypatch, fs, mail):
    _receipts(monkeypatch, [receipt(rid=7), receipt(rid=7)])
    assert eo.run(now=NOW)["new"] == 1


def test_run_known_receipt_updates_shipped_flag_only_when_changed(monkeypatch, fs, mail):
    fs.rows = [eo.HEADERS, ["5"] + [""] * 11 + ["No"], ["6"] + [""] * 11 + ["Yes"], ["8"]]
    _receipts(
        monkeypatch,
        [receipt(rid=5, shipped=True), receipt(rid=6, shipped=True), receipt(rid=8, shipped=True)],
    )
    result = eo.run(now=NOW)
    assert result["new"] == 0 and result["shipped_updates"] == 2
    assert [u["range"] for u in fs.updates] == ["'Etsy Orders'!M2", "'Etsy Orders'!M4"]
    assert mail == []


def test_run_creates_missing_tab_with_header(monkeypatch, fs, mail):
    fs.missing = True
    _receipts(monkeypatch, [receipt()])
    eo.run(now=NOW)
    assert fs.added_tab
    assert fs.updates[0] == {"range": "'Etsy Orders'!A1", "values": [eo.HEADERS]}
    assert len(fs.appended) == 1


def test_run_empty_tab_gets_header(monkeypatch, fs, mail):
    fs.rows = []
    _receipts(monkeypatch, [])
    eo.run(now=NOW)
    assert fs.updates == [{"range": "'Etsy Orders'!A1", "values": [eo.HEADERS]}]


def test_run_skips_receipt_without_id(monkeypatch, fs, mail):
    _receipts(monkeypatch, [{"is_paid": True}])
    assert eo.run(now=NOW)["new"] == 0


def test_notify_skipped_without_recipient(monkeypatch, fs, mail):
    monkeypatch.setenv("DAO_PROTOCOL_ORDER_NOTIFICATION_EMAIL", "")
    get_settings.cache_clear()
    _receipts(monkeypatch, [receipt()])
    assert eo.run(now=NOW)["new"] == 1
    assert mail == []


def test_notify_failure_does_not_stop_sync(monkeypatch, fs, mail):
    def boom(*a):
        raise RuntimeError("gmail down")

    monkeypatch.setattr(eo.order_notification, "_gmail_send", boom)
    _receipts(monkeypatch, [receipt(rid=1), receipt(rid=2, created=NOW)])
    assert eo.run(now=NOW)["new"] == 2


def test_run_defaults_now_and_main(monkeypatch, fs, mail, capsys):
    seen = {}

    def fake(min_created):
        seen["min"] = min_created
        return []

    monkeypatch.setattr(eo, "fetch_receipts", fake)
    from truesight_dao_client.server.jobs import etsy_tracking

    monkeypatch.setattr(etsy_tracking, "run", lambda: {"pushed": 0})
    eo.main([])
    out = capsys.readouterr().out
    assert "'new': 0" in out and "'pushed': 0" in out
    assert seen["min"] > NOW - eo.LOOKBACK_S - 10**8


def test_run_accepts_older_was_paid_field(monkeypatch, fs, mail):
    # Live receipts carry ``is_paid``; ``was_paid`` is the older name and still counts.
    r = receipt()
    del r["is_paid"]
    r["was_paid"] = True
    _receipts(monkeypatch, [r])
    assert eo.run(now=NOW)["new"] == 1


def test_run_skips_unpaid(monkeypatch, fs, mail):
    _receipts(monkeypatch, [receipt(paid=False)])
    assert eo.run(now=NOW)["new"] == 0
