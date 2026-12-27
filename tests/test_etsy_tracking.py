"""KAN-342: push tracking to Etsy once the sale ships (jobs/etsy_tracking.py)."""

from __future__ import annotations

import pytest

from truesight_dao_client.server.jobs import etsy_orders as eo
from truesight_dao_client.server.jobs import etsy_tracking as et
from truesight_dao_client.server.jobs import shipped_emails as se
from truesight_dao_client.server.native.sales_capture import CLAIMED_BY
from truesight_dao_client.server.services import etsy

NOW = 1_798_329_600.0  # 2026-12-27T00:00:00Z


def order(
    rid="4294465664",
    email="buyer@example.com",
    ordered="2026-12-26 21:02:00",
    shipped="No",
    pushed="",
    name="",
):
    r = [""] * len(eo.HEADERS)
    r[eo.COL_RECEIPT] = rid
    r[et.COL_NAME] = name
    r[et.COL_ORDERED] = ordered
    r[eo.COL_EMAIL] = email
    r[eo.COL_SHIPPED] = shipped
    r[eo.COL_TRACKING_PUSHED] = pushed
    return r


def sale(
    email="buyer@example.com",
    tracking="1ZXG9979YN08909525",
    provider="UPS",
    date="20261226",
    status="ACCOUNTED",
    buyer_email="",
    buyer_name="",
):
    r = [""] * 20
    r[se.COL_BUYER_NAME] = buyer_name
    r[se.COL_OWNER_EMAIL] = email
    r[se.COL_BUYER_EMAIL] = buyer_email
    r[se.COL_TRACKING] = tracking
    r[se.COL_PROVIDER] = provider
    r[se.COL_SALES_DATE] = date
    r[se.COL_STATUS] = status
    return r


OH = [eo.HEADERS]
SH = [[f"h{i}" for i in range(20)]]


@pytest.mark.parametrize(
    "provider,tracking,name",
    [
        ("UPS", "1Z", "ups"),
        ("", "1ZABC", "ups"),
        ("USPS Priority", "9400", "usps"),
        ("FedEx", "1234", "fedex"),
        ("DHL Express", "x", "dhl"),
        ("", "9400", "usps"),
        ("Canada Post", "x", "canada post"),
    ],
)
def test_carrier_name(provider, tracking, name):
    assert et.carrier_name(provider, tracking) == name


def test_plan_matches_by_email_case_insensitive():
    pushes, amb = et.plan(OH + [order(email="Buyer@Example.com")], SH + [sale()])
    assert amb == []
    assert pushes == [
        {"row": 2, "receipt_id": "4294465664", "tracking": "1ZXG9979YN08909525", "provider": "UPS"}
    ]


def test_plan_buyer_email_column_wins():
    pushes, _ = et.plan(
        OH + [order()], SH + [sale(email="other@example.com", buyer_email="buyer@example.com")]
    )
    assert len(pushes) == 1


@pytest.mark.parametrize(
    "o,s",
    [
        (order(shipped="Yes"), sale()),
        (order(pushed="2026-12-27T00:00:00Z 1Z"), sale()),
        (order(email=""), sale()),
        (order(rid=""), sale()),
        (order(), sale(tracking="")),
        (order(), sale(email="someone@else.com")),
        (order(), sale(status=CLAIMED_BY)),
        (order(), sale(date="20261201")),  # an older sale to the same buyer
    ],
)
def test_plan_no_push(o, s):
    assert et.plan(OH + [o], SH + [s]) == ([], [])


def test_plan_without_order_date_accepts_any_sale_date():
    pushes, _ = et.plan(OH + [order(ordered="")], SH + [sale(date="20200101")])
    assert len(pushes) == 1


def test_plan_same_tracking_twice_is_one_push():
    pushes, amb = et.plan(OH + [order()], SH + [sale(), sale(tracking="1zxg9979yn08909525")])
    assert len(pushes) == 1 and amb == []


def test_plan_two_tracking_numbers_is_ambiguous():
    pushes, amb = et.plan(OH + [order()], SH + [sale(), sale(tracking="OTHER")])
    assert pushes == [] and amb == ["4294465664"]


def test_plan_two_open_orders_same_email_is_ambiguous():
    pushes, amb = et.plan(OH + [order(rid="1"), order(rid="2")], SH + [sale()])
    assert pushes == [] and amb == ["1", "2"]


def test_plan_without_email_matches_on_buyer_name():
    # Etsy's API withholds buyer_email; the name on the order is the key then.
    pushes, amb = et.plan(
        OH + [order(email="", name="Luis  De Leon")], SH + [sale(buyer_name="luis de leon")]
    )
    assert amb == [] and [p["receipt_id"] for p in pushes] == ["4294465664"]


@pytest.mark.parametrize(
    "o,s",
    [
        (order(email="", name=""), sale(buyer_name="Luis De Leon")),
        (order(email="", name="Luis De Leon"), sale(buyer_name="Someone Else")),
        (order(email="", name="Luis De Leon"), sale(buyer_name="")),
        # an order with an email is never matched on name alone
        (order(name="Luis De Leon"), sale(email="x@y.com", buyer_name="Luis De Leon")),
    ],
)
def test_plan_name_no_push(o, s):
    assert et.plan(OH + [o], SH + [s]) == ([], [])


def test_plan_two_open_orders_same_name_is_ambiguous():
    pushes, amb = et.plan(
        OH + [order(rid="1", email="", name="Ana"), order(rid="2", email="", name="ana")],
        SH + [sale(buyer_name="Ana")],
    )
    assert pushes == [] and amb == ["1", "2"]


# -- run ---------------------------------------------------------------------------------


@pytest.fixture
def world(monkeypatch):
    w = {
        "orders": OH + [order()],
        "sales": SH + [sale()],
        "writes": [],
        "posts": [],
        "connected": True,
        "fail": False,
    }

    def get_values(sid, a1, **_):
        return w["orders"] if a1.startswith("'Etsy Orders'") else w["sales"]

    def batch_update(sid, data, **_):
        w["writes"] += [(d["range"], d["values"][0][0]) for d in data]

    def post(path, data):
        if w["fail"]:
            raise etsy.EtsyError("HTTP 400")
        w["posts"].append((path, data))
        return {}

    monkeypatch.setattr(et.sheets, "get_values", get_values)
    monkeypatch.setattr(et.sheets, "batch_update", batch_update)
    monkeypatch.setattr(et.etsy, "post", post)
    monkeypatch.setattr(et.etsy, "shop_id", lambda: "63068289")
    monkeypatch.setattr(et.etsy, "status", lambda: {"connected": w["connected"]})
    return w


def test_run_pushes_and_stamps(world):
    assert et.run(now=NOW) == {"pushed": 1, "failed": 0, "ambiguous": [], "skipped": ""}
    assert world["posts"] == [
        (
            "/application/shops/63068289/receipts/4294465664/tracking",
            {"tracking_code": "1ZXG9979YN08909525", "carrier_name": "ups", "send_bcc": "true"},
        )
    ]
    assert world["writes"] == [
        ("'Etsy Orders'!M2", "Yes"),
        ("'Etsy Orders'!N2", "2026-12-27T00:00:00Z 1ZXG9979YN08909525"),
    ]


def test_run_not_connected(world):
    world["connected"] = False
    assert et.run(now=NOW)["skipped"].startswith("not connected")
    assert world["posts"] == []


def test_run_failed_push_is_not_stamped_and_retries_later(world):
    world["fail"] = True
    assert et.run(now=NOW)["failed"] == 1
    assert world["writes"] == []


def test_run_empty_orders_tab(world):
    world["orders"] = OH
    assert et.run(now=NOW)["pushed"] == 0


def test_run_reports_ambiguous(world):
    world["sales"] = SH + [sale(), sale(tracking="OTHER")]
    result = et.run()
    assert result["ambiguous"] == ["4294465664"] and world["posts"] == []
