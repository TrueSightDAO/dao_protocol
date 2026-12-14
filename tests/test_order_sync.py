"""Tests for the order-sync audit-log (PR6b + KAN-274 full-row parity).

Stripe and the checkout-log sheet are mocked — no network, no sheet writes. The parity
fixture is a SANITIZED two-bar order shaped like the real one KAN-274 was filed against:
the repo must never carry a real buyer's name, email or address.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from truesight_dao_client.server import order_sync
from truesight_dao_client.server.routes import stripe_order_sync
from truesight_dao_client.server.main import create_app
from truesight_dao_client.server.services import stripe_client
from truesight_dao_client.server.sheets import stripe_checkout_log

client = TestClient(create_app())

SKU = "8 Ounce Package Kraft Pouch CP340992735BR"
ADDRESS = SimpleNamespace(
    line1="1 Test Way",
    line2=None,
    city="Testville",
    state="CA",
    postal_code="90001",
    country="US",
)
FLAT_ADDRESS = "1 Test Way, Testville, CA, 90001, US"
TOKEN_HDR = {"X-Order-Sync-Token": "s3cret"}


def _item(description, quantity=1):
    return SimpleNamespace(description=description, quantity=quantity, price=None)


def _session(
    metadata,
    *,
    items=None,
    amount_total=5459,
    amount_subtotal=5459,
    currency="usd",
    livemode=True,
    fee_cents=194,
    shipping_details=None,
    shipping=None,
    shipping_options=None,
    shipping_rate=None,
    payment_status="paid",
):
    charge = SimpleNamespace(balance_transaction=SimpleNamespace(fee=fee_cents))
    return SimpleNamespace(
        id="cs_live_test_kan274",
        metadata=metadata,
        amount_total=amount_total,
        amount_subtotal=amount_subtotal,
        currency=currency,
        livemode=livemode,
        created=1765657278,
        payment_status=payment_status,
        customer_email="buyer@example.com",
        customer_details={"name": "Test Buyer", "email": "buyer@example.com"},
        line_items=SimpleNamespace(data=items if items is not None else [_item(SKU)]),
        payment_intent=SimpleNamespace(charges=SimpleNamespace(data=[charge])),
        shipping_details=shipping_details,
        shipping=shipping,
        shipping_options=shipping_options or [],
        shipping_rate=shipping_rate,
    )


def _two_bar_order():
    """Two $27-ish bars + $6.52 shipping — the KAN-274 shape, sanitized."""
    return _session(
        {"ledger": "AGL4"},
        items=[_item(SKU), _item(SKU)],
        amount_total=6111,
        amount_subtotal=5459,
        fee_cents=194,
        shipping_details=SimpleNamespace(name="Test Buyer", address=ADDRESS),
        shipping_options=[
            SimpleNamespace(
                shipping_amount=652,
                shipping_rate=SimpleNamespace(display_name="UPS Ground"),
            )
        ],
    )


# ── row parity ───────────────────────────────────────────────────────────────


def test_full_row_matches_apps_script():
    """A–N match `saveOrderToSheet`: all items, qty, address, cost, fee, provider."""
    row = order_sync.build_row(_two_bar_order())
    assert row[0].endswith("Z") and "T" in row[0]  # ISO timestamp like toISOString()
    assert row[1:] == [
        "Test Buyer",
        "cs_live_test_kan274",
        "",
        "",
        f"{SKU} (x1), {SKU} (x1)",
        2,
        61.11,
        "USD",
        FLAT_ADDRESS,
        "6.52",
        "1.94",
        "UPS Ground",
        "",
    ]


def test_multi_item_quantities_and_no_provider():
    session = _session(
        {"ledger": "AGL4"},
        items=[_item("Bar", 2), _item("Pouch", 3)],
        amount_total=12000,
        amount_subtotal=10000,
        fee_cents=398,
    )
    row = order_sync.build_row(session)
    assert row[5] == "Bar (x2), Pouch (x3)"
    assert row[6] == 5
    assert row[9] == ""  # no shipping address on the session
    assert row[10] == "20.00"
    assert row[12] == ""  # no shipping provider discoverable


def test_no_line_items_falls_back_to_product():
    session = _session(
        {"ledger": "AGL4"}, items=[], amount_total=2500, amount_subtotal=2500
    )
    row = order_sync.build_row(session)
    assert row[5] == "Product"
    assert row[6] == 1
    assert row[10] == "0.00"


def test_flat_shipping_address_dict_is_formatted():
    session = _session(
        {"ledger": "AGL4"},
        shipping=SimpleNamespace(
            address={
                "line1": "9 Other St",
                "line2": "Unit 4",
                "city": "Elsewhere",
                "state": "NY",
                "postal_code": "10001",
                "country": "US",
            }
        ),
    )
    assert (
        order_sync.build_row(session)[9]
        == "9 Other St, Unit 4, Elsewhere, NY, 10001, US"
    )


# ── sync behaviour ──────────────────────────────────────────────────────────


def test_sync_writes_full_row_and_notifies(monkeypatch):
    sent = {}
    monkeypatch.setattr(
        stripe_client, "retrieve_session_full", lambda sid: _two_bar_order()
    )
    monkeypatch.setattr(stripe_checkout_log, "record_exists", lambda sid: False)
    monkeypatch.setattr(
        stripe_checkout_log,
        "append_record",
        lambda row, environment=None: (
            sent.update(row=row, environment=environment) or True
        ),
    )
    monkeypatch.setattr(
        order_sync.order_notification,
        "send_order_notification",
        lambda **kwargs: sent.update(notified=kwargs) or "sent",
    )
    assert order_sync.sync("cs_live_test_kan274") == {"status": "created"}
    assert sent["environment"] == "PRODUCTION"
    assert sent["row"][2] == "cs_live_test_kan274"
    assert sent["row"][7] == 61.11
    assert sent["notified"]["amount_total"] == 61.11
    assert sent["notified"]["shipping_cost"] == 6.52


def test_record_exists_rechecked_before_append(monkeypatch):
    """Second dedup check: a session written between the checks is never double-appended."""
    seen = {"n": 0}

    def _exists(session_id):
        seen["n"] += 1
        return seen["n"] > 1

    appended = {}
    monkeypatch.setattr(
        stripe_client, "retrieve_session_full", lambda sid: _two_bar_order()
    )
    monkeypatch.setattr(stripe_checkout_log, "record_exists", _exists)
    monkeypatch.setattr(
        stripe_checkout_log,
        "append_record",
        lambda **kwargs: appended.update(kwargs) or True,
    )
    assert order_sync.sync("cs_x") == {"status": "already_exists"}
    assert appended == {}


def test_meta_channel_skipped(monkeypatch):
    monkeypatch.setattr(
        stripe_client,
        "retrieve_session_full",
        lambda sid: _session({"channel": "meta", "wix_products": "p:1"}),
    )
    assert order_sync.sync("cs_x")["status"] == "skipped"


def test_untagged_skipped(monkeypatch):
    monkeypatch.setattr(
        stripe_client, "retrieve_session_full", lambda sid: _session({})
    )
    assert order_sync.sync("cs_x")["status"] == "skipped"


def test_duplicate_already_exists(monkeypatch):
    monkeypatch.setattr(
        stripe_client,
        "retrieve_session_full",
        lambda sid: _session({"ledger": "AGL15"}),
    )
    monkeypatch.setattr(stripe_checkout_log, "record_exists", lambda sid: True)
    assert order_sync.sync("cs_x") == {"status": "already_exists"}


def test_notification_is_skipped_when_unconfigured():
    from truesight_dao_client.server.services import order_notification

    result = order_notification.send_order_notification(
        session=_two_bar_order(),
        customer_name="Test Buyer",
        customer_email="buyer@example.com",
        items="x",
        total_quantity=1,
        amount_total=1.0,
        shipping_cost=0.0,
        shipping_address="",
        stripe_fee=0.0,
        currency="USD",
    )
    assert result == "skipped"


def _notify_kwargs():
    return {
        "session": _two_bar_order(),
        "customer_name": "Test Buyer",
        "customer_email": "buyer@example.com",
        "items": "x",
        "total_quantity": 1,
        "amount_total": 1.0,
        "shipping_cost": 0.0,
        "shipping_address": "",
        "stripe_fee": 0.0,
        "currency": "USD",
    }


def test_notification_skipped_when_gmail_token_missing(monkeypatch, tmp_path):
    from truesight_dao_client.server.services import order_notification

    settings = SimpleNamespace(
        order_notification_email="admin@example.com",
        order_notification_from="Edgar <admin+edgar@example.com>",
        gmail_token_json=str(tmp_path / "missing.json"),
        gmail_timeout_s=5.0,
    )
    monkeypatch.setattr(order_notification, "get_settings", lambda: settings)
    assert order_notification.send_order_notification(**_notify_kwargs()) == "skipped"


def test_notification_sends_via_gmail_as_configured_alias(monkeypatch, tmp_path):
    import base64
    import email
    import json as _json

    from truesight_dao_client.server.services import order_notification

    token = tmp_path / "admin_gmail_token.json"
    token.write_text(
        _json.dumps({"client_id": "cid", "client_secret": "sec", "refresh_token": "rt"})
    )
    settings = SimpleNamespace(
        order_notification_email="admin@example.com",
        order_notification_from="Edgar <admin+edgar@example.com>",
        gmail_token_json=str(token),
        gmail_timeout_s=5.0,
    )
    monkeypatch.setattr(order_notification, "get_settings", lambda: settings)
    calls = []

    class _Resp:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    def fake_post(url, **kwargs):
        calls.append((url, kwargs))
        return _Resp({"access_token": "at"} if "oauth2" in url else {"id": "m1"})

    monkeypatch.setattr(order_notification.requests, "post", fake_post)
    assert order_notification.send_order_notification(**_notify_kwargs()) == "sent"
    assert calls[0][1]["data"]["refresh_token"] == "rt"
    send_url, send_kwargs = calls[1]
    assert send_url.endswith("/gmail/v1/users/me/messages/send")
    assert send_kwargs["headers"]["Authorization"] == "Bearer at"
    msg = email.message_from_bytes(base64.urlsafe_b64decode(send_kwargs["json"]["raw"]))
    assert msg["From"] == "Edgar <admin+edgar@example.com>"
    assert msg["To"] == "admin@example.com"
    assert msg["Subject"] == "New Order: Test Buyer - $1.00"


def test_notification_error_never_raises(monkeypatch, tmp_path):
    from truesight_dao_client.server.services import order_notification

    token = tmp_path / "t.json"
    token.write_text('{"client_id": "c", "client_secret": "s", "refresh_token": "r"}')
    settings = SimpleNamespace(
        order_notification_email="admin@example.com",
        order_notification_from="",
        gmail_token_json=str(token),
        gmail_timeout_s=5.0,
    )
    monkeypatch.setattr(order_notification, "get_settings", lambda: settings)

    def boom(*a, **k):
        raise RuntimeError("network down")

    monkeypatch.setattr(order_notification.requests, "post", boom)
    assert order_notification.send_order_notification(**_notify_kwargs()) == "error"


def _wire(monkeypatch, session, exists=False):
    """Point sync() at a fake Stripe session and capture any sheet/email side effects."""
    sent: dict = {}
    monkeypatch.setattr(stripe_client, "retrieve_session_full", lambda sid: session)
    monkeypatch.setattr(stripe_checkout_log, "record_exists", lambda sid: exists)
    monkeypatch.setattr(
        stripe_checkout_log,
        "append_record",
        lambda row, environment=None: sent.update(row=row) or True,
    )
    monkeypatch.setattr(
        order_sync.order_notification,
        "send_order_notification",
        lambda **kwargs: sent.update(notified=kwargs) or "sent",
    )
    return sent


def _unpaid_two_bar_order():
    """checkout.session.completed for an async payment method: not paid yet."""
    return _session(
        {"ledger": "AGL4"},
        items=[_item(SKU), _item(SKU)],
        amount_total=6111,
        amount_subtotal=5459,
        payment_status="unpaid",
    )


def test_unpaid_session_is_not_written(monkeypatch):
    """An append-only row for an unpaid session could never be corrected later."""
    sent = _wire(monkeypatch, _unpaid_two_bar_order())
    assert order_sync.sync("cs_live_test_kan274") == {
        "status": "skipped",
        "reason": "unpaid",
    }
    assert sent == {}  # no sheet write, no email


def test_unpaid_then_paid_writes_the_row(monkeypatch):
    """The paid event that follows carries the SAME id and must still write.

    This is why unpaid is SKIPPED and not raised: skipping leaves the col-C slot
    free, so the async_payment_succeeded pass still appends.
    """
    state = {"paid": False}
    monkeypatch.setattr(
        stripe_client,
        "retrieve_session_full",
        lambda sid: _two_bar_order() if state["paid"] else _unpaid_two_bar_order(),
    )
    monkeypatch.setattr(stripe_checkout_log, "record_exists", lambda sid: False)
    written: list = []
    monkeypatch.setattr(
        stripe_checkout_log,
        "append_record",
        lambda row, environment=None: written.append(environment) or True,
    )
    monkeypatch.setattr(
        order_sync.order_notification, "send_order_notification", lambda **k: "sent"
    )

    assert order_sync.sync("cs_live_test_kan274")["reason"] == "unpaid"
    assert written == []

    state["paid"] = True
    assert order_sync.sync("cs_live_test_kan274") == {"status": "created"}
    assert written == ["PRODUCTION"]


def test_missing_payment_status_is_not_written(monkeypatch):
    """Fail closed: an absent payment_status is not evidence of payment."""
    session = _session({"ledger": "AGL4"}, payment_status="")
    sent = _wire(monkeypatch, session)
    assert order_sync.sync("cs_x")["status"] == "skipped"
    assert sent == {}


def test_webhook_dispatches_async_payment_succeeded():
    """The async success event must reach the same order-sync handler."""
    from truesight_dao_client.server.routes import stripe_webhook

    handlers = stripe_webhook.HANDLERS["checkout.session.async_payment_succeeded"]
    assert handlers == (stripe_webhook._handle_checkout_session_completed,)


def test_route_requires_session_id(monkeypatch):
    # Authorization is checked BEFORE argument validation: an unauthenticated caller must
    # not be able to probe this route's contract (see test_route_fails_closed_when_token_unset).
    _token(monkeypatch)
    assert client.post("/stripe/order_sync", headers=TOKEN_HDR).status_code == 400


def _token(monkeypatch, value="s3cret"):
    """Stand in for DAO_PROTOCOL_ORDER_SYNC_SHARED_TOKEN."""
    monkeypatch.setattr(
        stripe_order_sync,
        "get_settings",
        lambda: SimpleNamespace(order_sync_shared_token=value),
    )


def test_route_delegates(monkeypatch):
    _token(monkeypatch)
    monkeypatch.setattr(
        order_sync, "sync", lambda sid: {"status": "created", "sid": sid}
    )
    r = client.post("/stripe/order_sync?session_id=cs_abc", headers=TOKEN_HDR)
    assert r.status_code == 200 and r.json() == {"status": "created", "sid": "cs_abc"}


# ── the shared-token gate on /stripe/order_sync ───────────────────────────────────
#
# This route takes no Stripe signature (Rails calls it), so without a gate ANY caller can
# make the box issue unbounded live Stripe API lookups -- and, given a leaked and still
# unpaid session id, force that session's row into an append-only tab.


def test_route_rejects_missing_token(monkeypatch):
    _token(monkeypatch)
    called = {"n": 0}
    monkeypatch.setattr(
        order_sync, "sync", lambda sid: called.update(n=called["n"] + 1) or {}
    )
    r = client.post("/stripe/order_sync?session_id=cs_abc")
    assert r.status_code == 401
    assert r.json()["error"] == "unauthorized"
    assert called["n"] == 0  # never reached Stripe


def test_route_rejects_wrong_token(monkeypatch):
    _token(monkeypatch)
    monkeypatch.setattr(order_sync, "sync", lambda sid: pytest.fail("must not run"))
    r = client.post(
        "/stripe/order_sync?session_id=cs_abc",
        headers={"X-Order-Sync-Token": "wrong"},
    )
    assert r.status_code == 401


def test_route_fails_closed_when_token_unset(monkeypatch):
    """An unset env var must never mean "open" -- that is the silent-exposure failure."""
    _token(monkeypatch, value="")
    monkeypatch.setattr(order_sync, "sync", lambda sid: pytest.fail("must not run"))
    r = client.post("/stripe/order_sync?session_id=cs_abc", headers=TOKEN_HDR)
    assert r.status_code == 503
    assert r.json()["error"] == "order_sync_token_not_configured"


def test_route_accepts_query_token(monkeypatch):
    """Rails has historically called with query params; a token there must also work."""
    _token(monkeypatch)
    monkeypatch.setattr(
        order_sync, "sync", lambda sid: {"status": "created", "sid": sid}
    )
    r = client.post("/stripe/order_sync?session_id=cs_abc&token=s3cret")
    assert r.status_code == 200 and r.json()["sid"] == "cs_abc"


# ── amount assertion ─────────────────────────────────────────────────────────────────
#
# The tab is append-only and dedups on col C, so a wrong-amount row can never be corrected
# later -- the same reasoning as the paid gate. Asserted only when checkout recorded what
# the total was SUPPOSED to be; absent metadata leaves behaviour unchanged.


def test_amount_match_still_writes(monkeypatch):
    session = _two_bar_order()
    session.metadata = {"ledger": "AGL4", "expected_amount_total": "6111"}
    sent = _wire(monkeypatch, session)
    assert order_sync.sync("cs_live_test_kan274")["status"] == "created"
    assert sent["row"][7] == 61.11


def test_amount_mismatch_is_refused(monkeypatch):
    """A cart whose items and expected total disagree is the r6432-r6437 failure mode."""
    session = _two_bar_order()
    session.metadata = {"ledger": "AGL4", "expected_amount_total": "5459"}
    sent = _wire(monkeypatch, session)
    result = order_sync.sync("cs_live_test_kan274")
    assert result["status"] == "skipped"
    assert result["reason"] == "amount_mismatch"
    assert result["expected_amount_total"] == 5459
    assert result["actual_amount_total"] == 6111
    assert sent == {}  # no sheet write, no email


def test_amount_accepts_dollar_string(monkeypatch):
    session = _two_bar_order()
    session.metadata = {"ledger": "AGL4", "expected_amount": "61.11"}
    sent = _wire(monkeypatch, session)
    assert order_sync.sync("cs_live_test_kan274")["status"] == "created"
    assert "row" in sent


def test_unparseable_expected_amount_does_not_block(monkeypatch):
    """Must not collapse to 0 and reject every write -- degrade to "no claim"."""
    session = _two_bar_order()
    session.metadata = {"ledger": "AGL4", "expected_amount_total": "n/a"}
    sent = _wire(monkeypatch, session)
    assert order_sync.sync("cs_live_test_kan274")["status"] == "created"
    assert "row" in sent


def test_no_expected_amount_is_unchanged(monkeypatch):
    sent = _wire(monkeypatch, _two_bar_order())
    assert order_sync.sync("cs_live_test_kan274")["status"] == "created"
    assert "row" in sent
