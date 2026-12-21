"""Tests for /qr-code-check (PR6a). Lookup, Stripe, and sheet writes are mocked — no network."""

from __future__ import annotations

from types import SimpleNamespace

from fastapi.testclient import TestClient

from truesight_dao_client.server.main import create_app
from truesight_dao_client.server.routes import qr_code_check as route
from truesight_dao_client.server.sheets import qr_code_lookup, qr_code_sales
from truesight_dao_client.server.services import stripe_client

client = TestClient(create_app(), follow_redirects=False)

_MINTED = {
    "qr_code": "QR1",
    "status": "MINTED",
    "landing_page": "https://agroverse.shop/p/qr1",
    "Currency": "Ceremonial Cacao",
    "Price": "25",
    "farm name": "Oscar",
    "state": "Bahia",
    "country": "Brazil",
    "Year": "2024",
    "Product Image": "https://img/x.jpg",
}
_SAMPLE = {**_MINTED, "status": "SAMPLE"}

# A tree-assigned bag QR: the sheet's landing_page still points at the shop
# (with the legacy ``www.`` host) but the status means "lineage lookup", so the
# scan must resolve to the DAO provenance page instead.
_ASSIGNED = {
    **_MINTED,
    "status": "ASSIGNED_TO_TREE",
    "landing_page": "https://www.agroverse.shop/shipments/agl4",
}


def test_missing_qr_code_400():
    assert client.get("/qr-code-check").status_code == 400


def test_format_json_returns_lookup(monkeypatch):
    monkeypatch.setattr(
        qr_code_lookup, "lookup", lambda c: {"qr_code": c, "status": "MINTED", "landing_page": "x"}
    )
    r = client.get("/qr-code-check?qr_code=QR1&format=json")
    assert r.status_code == 200 and r.json()["status"] == "MINTED"


def test_error_lookup_returns_json(monkeypatch):
    monkeypatch.setattr(qr_code_lookup, "lookup", lambda c: {"error": "not found", "qr_code": c})
    assert client.get("/qr-code-check?qr_code=NOPE").json()["error"] == "not found"


def test_sample_redirects_to_landing(monkeypatch):
    monkeypatch.setattr(qr_code_lookup, "lookup", lambda c: _SAMPLE)
    r = client.get("/qr-code-check?qr_code=QR1")
    assert r.status_code == 302
    loc = r.headers["location"]
    assert loc.startswith("https://agroverse.shop/p/qr1?")
    assert "utm_campaign=sample_gift" in loc and "status=SAMPLE" in loc


def test_minted_creates_session_and_redirects(monkeypatch):
    monkeypatch.setattr(qr_code_lookup, "lookup", lambda c: _MINTED)
    captured = {}

    def fake_create(qr, product_data, cents, success_url, cancel_url):
        captured.update(cents=cents, name=product_data["name"], success=success_url)
        return SimpleNamespace(url="https://checkout.stripe.com/pay")

    monkeypatch.setattr(stripe_client, "create_qr_checkout_session", fake_create)
    r = client.get("/qr-code-check?qr_code=QR1")
    assert r.status_code == 302
    assert r.headers["location"] == "https://checkout.stripe.com/pay"
    assert captured["cents"] == 2500
    assert "session_id={CHECKOUT_SESSION_ID}" in captured["success"]


def test_minted_no_stripe_is_502(monkeypatch):
    monkeypatch.setattr(qr_code_lookup, "lookup", lambda c: _MINTED)
    monkeypatch.setattr(stripe_client, "create_qr_checkout_session", lambda *a, **k: None)
    assert client.get("/qr-code-check?qr_code=QR1").status_code == 502


def _paid_session(qr="QR1"):
    charge = SimpleNamespace(amount=2500, balance_transaction="bt_1")
    return SimpleNamespace(
        payment_status="paid",
        metadata={"qr_code": qr},
        payment_intent=SimpleNamespace(charges=SimpleNamespace(data=[charge])),
        customer_details={"email": "buyer@example.com"},
        customer_email=None,
        created=1700000000,
    )


def test_session_reconcile_marks_sold_and_enqueues_inventory_snapshot(monkeypatch):
    monkeypatch.setattr(qr_code_lookup, "lookup", lambda c: _MINTED)
    monkeypatch.setattr(stripe_client, "retrieve_session_with_charges", lambda sid: _paid_session())
    monkeypatch.setattr(
        stripe_client, "retrieve_balance_transaction", lambda bt: SimpleNamespace(fee=30)
    )
    monkeypatch.setattr(qr_code_sales, "already_recorded", lambda c: False)
    rec = {}
    snapped = {"n": 0}
    monkeypatch.setattr(
        qr_code_sales, "mark_sold_and_record", lambda *a, **k: rec.update(args=a) or {"ok": True}
    )
    monkeypatch.setattr(
        route.inventory_snapshot, "publish", lambda: snapped.update(n=snapped["n"] + 1) or True
    )
    r = client.get("/qr-code-check?qr_code=QR1&session_id=cs_test_1")
    assert r.status_code == 302
    assert "status=SOLD" in r.headers["location"]
    # net = (2500-30)/100 = 24.7, fee=0.3, total=25.0 → passed positionally
    assert rec["args"][2] == 24.7 and rec["args"][4] == 25.0
    assert snapped["n"] == 1, (
        "inventory snapshot must be enqueued after a successful reconcile (Rails parity)"
    )


def test_session_reconcile_succeeds_when_inventory_snapshot_raises(monkeypatch):
    # The snapshot enqueue is best-effort: a failure must not break the SOLD redirect.
    monkeypatch.setattr(qr_code_lookup, "lookup", lambda c: _MINTED)
    monkeypatch.setattr(stripe_client, "retrieve_session_with_charges", lambda sid: _paid_session())
    monkeypatch.setattr(
        stripe_client, "retrieve_balance_transaction", lambda bt: SimpleNamespace(fee=30)
    )
    monkeypatch.setattr(qr_code_sales, "already_recorded", lambda c: False)
    monkeypatch.setattr(qr_code_sales, "mark_sold_and_record", lambda *a, **k: {"ok": True})

    def boom():
        raise RuntimeError("GAS down")

    monkeypatch.setattr(route.inventory_snapshot, "publish", boom)
    r = client.get("/qr-code-check?qr_code=QR1&session_id=cs_test_1")
    assert r.status_code == 302 and "status=SOLD" in r.headers["location"]


def test_session_reconcile_handles_stripeobject_metadata(monkeypatch):
    """Regression: stripe>=7 metadata is a StripeObject with NO .get() — must not 500.
    (Production failure 2026-08-27: KeyError: 'get' -> HTTP 500 on checkout.)"""

    class FakeStripeObject:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    monkeypatch.setattr(qr_code_lookup, "lookup", lambda c: _MINTED)
    charge = SimpleNamespace(amount=500, balance_transaction="bt_1")
    session = FakeStripeObject(
        payment_status="paid",
        metadata=FakeStripeObject(qr_code="QR1"),  # StripeObject: no .get(), not a dict
        payment_intent=SimpleNamespace(charges=SimpleNamespace(data=[charge])),
        customer_details=FakeStripeObject(email="buyer@example.com"),
        customer_email=None,
        created=1700000000,
    )
    monkeypatch.setattr(stripe_client, "retrieve_session_with_charges", lambda sid: session)
    monkeypatch.setattr(
        stripe_client, "retrieve_balance_transaction", lambda bt: SimpleNamespace(fee=52)
    )
    monkeypatch.setattr(qr_code_sales, "already_recorded", lambda c: False)
    rec = {}
    monkeypatch.setattr(
        qr_code_sales, "mark_sold_and_record", lambda *a, **k: rec.update(args=a) or {"ok": True}
    )
    r = client.get("/qr-code-check?qr_code=QR1&session_id=cs_test_1")
    assert r.status_code == 302, r.text
    assert "status=SOLD" in r.headers["location"]
    # net = (500-52)/100 = 4.48, fee = 0.52, total = 5.0
    assert rec["args"][2] == 4.48 and rec["args"][3] == 0.52 and rec["args"][4] == 5.0


def test_session_unpaid_is_400(monkeypatch):
    monkeypatch.setattr(qr_code_lookup, "lookup", lambda c: _MINTED)
    s = _paid_session()
    s.payment_status = "unpaid"
    monkeypatch.setattr(stripe_client, "retrieve_session_with_charges", lambda sid: s)
    assert client.get("/qr-code-check?qr_code=QR1&session_id=cs_x").status_code == 400


def test_session_already_recorded_is_400(monkeypatch):
    monkeypatch.setattr(qr_code_lookup, "lookup", lambda c: _MINTED)
    monkeypatch.setattr(stripe_client, "retrieve_session_with_charges", lambda sid: _paid_session())
    monkeypatch.setattr(qr_code_sales, "already_recorded", lambda c: True)
    r = client.get("/qr-code-check?qr_code=QR1&session_id=cs_x")
    assert r.status_code == 400 and "already recorded" in r.json()["error"]


def test_assigned_to_tree_redirects_to_provenance(monkeypatch):
    """ASSIGNED_TO_TREE scan -> truesight.me/qr/?id=<qr_code>, not the shop page."""
    monkeypatch.setattr(qr_code_lookup, "lookup", lambda c: _ASSIGNED)
    r = client.get("/qr-code-check?qr_code=QR1")
    assert r.status_code == 302, r.text
    assert r.headers["location"] == "https://truesight.me/qr/?id=QR1"


def test_assigned_to_tree_case_insensitive(monkeypatch):
    monkeypatch.setattr(
        qr_code_lookup, "lookup", lambda c: {**_ASSIGNED, "status": "assigned_to_tree"}
    )
    r = client.get("/qr-code-check?qr_code=QR1")
    assert r.status_code == 302
    assert r.headers["location"] == "https://truesight.me/qr/?id=QR1"


def test_assigned_to_tree_beats_www_landing(monkeypatch):
    """Regression: a www.agroverse.shop landing_page must not hijack the provenance route."""
    monkeypatch.setattr(qr_code_lookup, "lookup", lambda c: _ASSIGNED)
    loc = client.get("/qr-code-check?qr_code=QR1").headers["location"]
    assert "agroverse.shop" not in loc and "www" not in loc


def test_www_landing_stripped_to_apex(monkeypatch):
    """Non-tree statuses keep the shop landing, but the legacy www host is canonicalised."""
    monkeypatch.setattr(qr_code_lookup, "lookup", lambda c: {**_ASSIGNED, "status": "SOLD"})
    loc = client.get("/qr-code-check?qr_code=QR1").headers["location"]
    assert loc.startswith("https://agroverse.shop/shipments/agl4?")
    assert "//www." not in loc
    assert "status=SOLD" in loc


def test_blank_status_does_not_route_to_provenance(monkeypatch):
    monkeypatch.setattr(qr_code_lookup, "lookup", lambda c: {**_ASSIGNED, "status": ""})
    loc = client.get("/qr-code-check?qr_code=QR1").headers["location"]
    assert loc.startswith("https://agroverse.shop/shipments/agl4?")


def test_infrastructure_error_returns_503_without_leaking_path(monkeypatch):
    """A credential/Sheets failure must not masquerade as a 200 data answer.

    It was previously 200 + the raw exception string, which leaked a server
    filesystem path to a public scan and made monitoring read it as healthy.
    """
    monkeypatch.setattr(
        qr_code_lookup,
        "lookup",
        lambda c: {
            "error": "No such file or directory: '/etc/secret/key.json'",
            "qr_code": c,
            "infrastructure_error": True,
        },
    )
    r = client.get("/qr-code-check?qr_code=QR1&format=json")
    assert r.status_code == 503
    assert "/etc/secret" not in r.text
    assert "temporarily unavailable" in r.json()["error"]
