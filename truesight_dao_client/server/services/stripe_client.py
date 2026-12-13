"""Thin Stripe wrapper for the QR-code / meta-checkout flows (PR6). Lazy `stripe` import; key from
settings (`DAO_PROTOCOL_STRIPE_SECRET_KEY`). Returns None when no key is set (gate-off safe)."""

from __future__ import annotations

from ..config import get_settings


def _stripe():
    key = get_settings().stripe_secret_key
    if not key:
        return None
    import stripe

    stripe.api_key = key
    return stripe


def create_qr_checkout_session(qr_code: str, product_data: dict, unit_amount_cents: int,
                               success_url: str, cancel_url: str):
    """Create a `mode=payment` Checkout Session for a MINTED QR. Returns the session (with `.url`)
    or None if Stripe isn't configured."""
    s = _stripe()
    if s is None:
        return None
    return s.checkout.Session.create(
        payment_method_types=["card"],
        customer_creation="always",
        line_items=[{
            "price_data": {
                "currency": "usd",
                "product_data": product_data,
                "unit_amount": unit_amount_cents,
            },
            "quantity": 1,
        }],
        mode="payment",
        success_url=success_url,
        cancel_url=cancel_url,
        metadata={"qr_code": qr_code, "product": product_data.get("name", "Product")},
    )


def create_shop_checkout_session(
    line_items: list,
    shipping_options: list,
    success_url: str,
    cancel_url: str,
    metadata: dict,
):
    """Create a `mode=payment` Checkout Session for an Agroverse shop cart.

    Port of the GAS `createCheckoutSession`. Returns the session (with `.url`) or
    None when Stripe isn't configured (gate-off safe, same as the QR flow).

    `shipping_options` is required here, not optional: the caller refuses to build a
    session without freight, because Stripe treats an absent option list as free
    shipping and the DAO silently absorbs the cost.
    """
    s = _stripe()
    if s is None:
        return None
    return s.checkout.Session.create(
        payment_method_types=["card"],
        customer_creation="always",
        line_items=line_items,
        mode="payment",
        success_url=success_url,
        cancel_url=cancel_url,
        metadata=metadata,
        shipping_address_collection={"allowed_countries": ["US"]},
        billing_address_collection="required",
        phone_number_collection={"enabled": True},
        shipping_options=shipping_options,
    )


def retrieve_session_with_charges(session_id: str):
    s = _stripe()
    if s is None:
        return None
    # Expand latest_charge + its balance_transaction so _reconcile gets charge & fee
    # in one round-trip (stripe>=7 charges.data may not be populated otherwise).
    return s.checkout.Session.retrieve(
        session_id,
        expand=[
            "payment_intent",
            "payment_intent.latest_charge",
            "payment_intent.latest_charge.balance_transaction",
            "payment_intent.charges",
        ],
    )


def retrieve_balance_transaction(bt_id: str):
    s = _stripe()
    if s is None:
        return None
    return s.BalanceTransaction.retrieve(bt_id)


def retrieve_shipping_rate(rate_id: str):
    """One shipping rate, for col M (shipping provider). None when Stripe is unconfigured."""
    s = _stripe()
    if s is None:
        return None
    return s.ShippingRate.retrieve(rate_id)


def retrieve_session_full(session_id: str):
    """For the order-sync audit log: expand line items + payment intent/charges (for fee)."""
    s = _stripe()
    if s is None:
        return None
    return s.checkout.Session.retrieve(
        session_id,
        expand=["line_items", "line_items.data.price.product", "payment_intent", "payment_intent.charges"],
    )


def retrieve_subscription(subscription_id: str):
    """Retrieve a subscription with expanded items + product data."""
    s = _stripe()
    if s is None:
        return None
    return s.Subscription.retrieve(
        subscription_id,
        expand=["items.data.price.product", "latest_invoice"],
    )


def retrieve_customer(customer_id: str):
    """Retrieve a customer."""
    s = _stripe()
    if s is None:
        return None
    return s.Customer.retrieve(customer_id)
