"""Tests for /agroverse_shop/create_checkout_session. Stripe + EasyPost mocked \u2014 no network."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from truesight_dao_client.server.main import create_app
from truesight_dao_client.server.routes import shop_checkout

client = TestClient(create_app())

URL = "/agroverse_shop/create_checkout_session"

_ADDRESS = {
    "address": "742 Evergreen Terrace",
    "city": "Springfield",
    "state": "OR",
    "zip": "97477",
    "country": "US",
}

_RATE = {
    "shipping_rate_data": {
        "type": "fixed_amount",
        "fixed_amount": {"amount": 850, "currency": "usd"},
        "display_name": "Priority Mail - USPS",
        "delivery_estimate": {
            "minimum": {"unit": "business_day", "value": 2},
            "maximum": {"unit": "business_day", "value": 5},
        },
    }
}


def _item(**over):
    base = {
        "productId": "bar-1",
        "name": "Ceremonial Cacao",
        "price": 25.0,
        "quantity": 2,
        "weight": 3.5,
        "image": "/assets/bar.jpg",
    }
    base.update(over)
    return base


class _Session:
    id = "cs_test_123"
    url = "https://checkout.stripe.com/c/pay/cs_test_123"


@pytest.fixture
def wired(monkeypatch):
    """Capture the Stripe + EasyPost calls instead of making them."""
    seen = {"options": None, "stripe": None}

    def fake_rates(**kw):
        seen["weight_oz"] = kw.get("weight_oz")
        return [_RATE]

    def fake_session(**kw):
        seen["stripe"] = kw
        return _Session()

    monkeypatch.setattr(shop_checkout.easypost_service, "calculate_usps_rates", fake_rates)
    monkeypatch.setattr(
        shop_checkout.stripe_client, "create_shop_checkout_session", fake_session
    )
    return seen


def _post(**over):
    body = {"cart": {"items": [_item()], "sessionId": "s-1"}, "shippingAddress": _ADDRESS}
    body.update(over)
    return client.post(URL, json=body)


def test_empty_cart_is_400(wired):
    r = client.post(URL, json={"cart": {"items": []}, "shippingAddress": _ADDRESS})
    assert r.status_code == 400
    assert r.json()["status"] == "error"


def test_non_object_body_is_400(wired):
    assert client.post(URL, json=[1, 2, 3]).status_code == 400


def test_zero_price_is_400(wired):
    r = _post(cart={"items": [_item(price=0)]})
    assert r.status_code == 400
    assert "Invalid price" in r.json()["error"]


def test_zero_quantity_is_rejected(wired):
    """Regression: `quantity or 1` would quietly bill an explicit 0 as one unit."""
    r = _post(cart={"items": [_item(quantity=0)]})
    assert r.status_code == 400
    assert "quantity" in r.json()["error"]


def test_no_rates_refuses_and_never_calls_stripe(wired, monkeypatch):
    """Never build a session without freight: Stripe would bill free shipping."""
    # monkeypatch, NOT a bare assignment: `shop_checkout.easypost_service` is the same
    # module object `routes/shipping.py` imports, so assigning directly would clobber
    # it for the rest of the pytest session and break test_shipping.py.
    monkeypatch.setattr(
        shop_checkout.easypost_service, "calculate_usps_rates", lambda **kw: []
    )
    r = _post(shippingAddress={})
    assert r.status_code == 400
    assert wired["stripe"] is None


def test_success_shape(wired):
    r = _post()
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "success"
    assert body["checkoutUrl"] == _Session.url
    assert body["sessionId"] == _Session.id


def test_metadata_matches_gas_keys(wired):
    _post()
    md = wired["stripe"]["metadata"]
    assert set(md) == {"cartSessionId", "environment", "source"}
    assert md["source"] == "agroverse_shop"
    assert md["cartSessionId"] == "s-1"


def test_package_weight_formula(wired):
    """product weight*qty + 11.5oz box + 0.65oz per item."""
    _post()
    assert wired["weight_oz"] == pytest.approx(3.5 * 2 + 11.5 + 0.65 * 2)


def test_malformed_image_is_dropped(wired):
    r = _post(cart={"items": [_item(image="javascript:alert(1)")]})
    assert r.status_code == 200
    product = wired["stripe"]["line_items"][0]["price_data"]["product_data"]
    assert "images" not in product


def test_relative_image_is_absolutised(wired):
    _post()
    product = wired["stripe"]["line_items"][0]["price_data"]["product_data"]
    assert product["images"] == ["https://agroverse.shop/assets/bar.jpg"]


def test_production_base_url_is_apex_not_www():
    """Production must emit apex URLs, never ``www``.

    ``www.agroverse.shop`` answers 301 to the apex for every path, including
    images. Stripe fetches ``product_data.images`` server-side without following
    redirects, so a ``www`` image URL is a 301 there -- i.e. no image on the
    Stripe checkout page. Apex serves the same path with a direct 200.

    Written against the constants rather than through ``_post`` so it fails on
    the cause (the host) instead of on a keyword argument's default.
    """
    from truesight_dao_client.server.routes import shop_checkout

    assert shop_checkout._BASE_URLS["production"] == "https://agroverse.shop"
    assert shop_checkout._DEFAULT_BASE_URL == "https://agroverse.shop"
    for base in shop_checkout._BASE_URLS.values():
        assert "//www." not in base, f"{base} is a redirecting host, not a base URL"


def test_urls_follow_environment(wired):
    _post(environment="development")
    assert wired["stripe"]["success_url"].startswith("https://beta.agroverse.shop")


def test_stripe_unconfigured_is_503(wired, monkeypatch):
    monkeypatch.setattr(
        shop_checkout.stripe_client, "create_shop_checkout_session", lambda **kw: None
    )
    assert _post().status_code == 503


def test_stripe_exception_is_502(wired, monkeypatch):
    """A Stripe failure must surface as 502, not a 200 with status:error."""

    def boom(**kw):
        raise RuntimeError("card declined upstream")

    monkeypatch.setattr(
        shop_checkout.stripe_client, "create_shop_checkout_session", boom
    )
    r = _post()
    assert r.status_code == 502
    assert "card declined upstream" in r.json()["error"]


def test_shipping_options_are_passed_through(wired):
    _post()
    assert wired["stripe"]["shipping_options"] == [_RATE]
