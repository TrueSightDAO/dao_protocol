"""Order-sync audit log — port of the non-Wix path of Rails `MetaCheckoutOrderSync#sync!`
(PR6b) and of the Apps Script `saveOrderToSheet` (KAN-274).

For a Stripe `checkout.session.completed`, append the **full row** to the **Stripe Social
Media Checkout ID** audit tab — cols A–N built exactly as `agroverse_shop_checkout.js`
`saveOrderToSheet` builds them (all line items, total quantity, shipping address, shipping
cost, Stripe fee, shipping provider) — then stamp the environment in col Q. Send the same
"New order received!" admin notification the Apps Script job sends. Dedup on col C (Stripe
Session ID): both writers honour it.

Scope (per operator decision A): only the **ledger-tagged** path is ported. The
`channel == meta` Wix order-creation path is DEPRECATED and stays on Rails (skipped here).
Rails' shared `/stripe_webhook` delegates `checkout.session.completed` session ids here.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone

from .services import order_notification, stripe_client
from .sheets import stripe_checkout_log

logger = logging.getLogger(__name__)

_ADDRESS_FIELDS = ("line1", "line2", "city", "state", "postal_code", "country")


def _metadata(session) -> dict:
    return getattr(session, "metadata", None) or {}


def _ledger_tagged(metadata: dict) -> bool:
    ledger = str(metadata.get("ledger") or "").strip()
    if ledger and re.fullmatch(r"[A-Z0-9]+", ledger):
        return metadata.get("channel") != "meta"
    return False


# Metadata keys checkout may use to record what the cart was SUPPOSED to total.
_EXPECTED_AMOUNT_KEYS = ("expected_amount_total", "expected_amount", "amount_total")


def _expected_amount_cents(metadata: dict) -> int | None:
    """Expected order total in CENTS, or None when checkout recorded no claim.

    Accepts a cents integer ("2730") or a dollars string ("27.30"). Returns None
    rather than guessing: an unparseable value must never collapse to 0 and block
    every write, and an ABSENT value means there is nothing to assert against.
    """
    for key in _EXPECTED_AMOUNT_KEYS:
        raw = metadata.get(key)
        if raw is None or str(raw).strip() == "":
            continue
        text = str(raw).strip()
        try:
            return int(text)
        except ValueError:
            pass
        try:
            return int(round(float(text) * 100))
        except ValueError:
            logger.warning(
                "[order-sync] unparseable metadata %s=%r; not asserting amount",
                key,
                raw,
            )
            return None
    return None


def _environment_label(session) -> str:
    livemode = getattr(session, "livemode", None)
    if livemode is True:
        return "PRODUCTION"
    if livemode is False:
        return "SANDBOX"
    return (
        "SANDBOX"
        if str(getattr(session, "id", "")).startswith("cs_test_")
        else "PRODUCTION"
    )


def _iso_now() -> str:
    """GAS parity: `new Date().toISOString()` → `2026-12-13T17:01:18.123Z`."""
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _customer(session) -> tuple[str, str]:
    """(name, email) — GAS precedence: customer_details.name → shipping_details.name →
    customer_email → 'Unknown'."""
    details = getattr(session, "customer_details", None) or {}
    shipping_details = getattr(session, "shipping_details", None)
    shipping_name = (
        getattr(shipping_details, "name", None) if shipping_details else None
    )
    email = details.get("email") or getattr(session, "customer_email", None) or ""
    name = (
        details.get("name")
        or shipping_name
        or getattr(session, "customer_email", "")
        or ""
    )
    return str(name or "Unknown"), str(email)


def _item_description(item) -> str:
    description = getattr(item, "description", None)
    if description:
        return str(description)
    price = getattr(item, "price", None)
    product = getattr(price, "product", None) if price else None
    name = getattr(product, "name", None) if product else None
    return str(name or "Product")


def _line_items(session) -> tuple[str, int]:
    """(items_purchased, total_quantity) — `desc (xN)` joined ', ', GAS fallback 'Product'/1."""
    data = getattr(getattr(session, "line_items", None), "data", None) or []
    if not data:
        return "Product", 1
    descriptions: list[str] = []
    total_quantity = 0
    for item in data:
        quantity = int(getattr(item, "quantity", None) or 1)
        descriptions.append(f"{_item_description(item)} (x{quantity})")
        total_quantity += quantity
    return ", ".join(descriptions), total_quantity


def _address(session) -> str:
    """col J — shipping_details.address, else shipping.address, parts joined ', '."""
    for holder in ("shipping_details", "shipping"):
        container = getattr(session, holder, None)
        address = getattr(container, "address", None) if container is not None else None
        if not address:
            continue
        if isinstance(address, dict):
            parts = [address.get(field) for field in _ADDRESS_FIELDS]
        else:
            parts = [getattr(address, field, None) for field in _ADDRESS_FIELDS]
        return ", ".join(str(part) for part in parts if part)
    return ""


def _dollars(session, field: str) -> float:
    return float(getattr(session, field, 0) or 0) / 100.0


def _shipping_cost(session) -> float:
    """col K — (amount_total − amount_subtotal)/100, floored at 0."""
    cost = _dollars(session, "amount_total") - _dollars(session, "amount_subtotal")
    return cost if cost > 0 else 0.0


def _fee_dollars(session) -> float:
    """col L — balance-transaction fee in dollars; GAS falls back to 0 on any failure."""
    try:
        charge = session.payment_intent.charges.data[0]
        transaction = getattr(charge, "balance_transaction", None)
        if isinstance(transaction, str):
            transaction = stripe_client.retrieve_balance_transaction(transaction)
        fee = getattr(transaction, "fee", None) if transaction is not None else None
        if fee is not None:
            return float(fee) / 100.0
    except Exception:  # noqa: BLE001 - GAS parity: a missing fee must not block the write
        logger.info("[order-sync] could not resolve Stripe fee; writing 0.00")
    return 0.0


def _rate_name(rate) -> str:
    """display_name → id → type, fetching the rate when Stripe hands back only an id."""
    if isinstance(rate, str):
        rate = stripe_client.retrieve_shipping_rate(rate)
    if rate is None:
        return ""
    if isinstance(rate, dict):
        return str(rate.get("display_name") or rate.get("id") or rate.get("type") or "")
    return str(
        getattr(rate, "display_name", None)
        or getattr(rate, "id", None)
        or getattr(rate, "type", None)
        or ""
    )


def _shipping_provider(session, shipping_cost: float) -> str:
    """col M — session.shipping_rate → shipping_cost.shipping_rate → match
    shipping_options.shipping_amount within 1 cent (GAS method 3)."""
    provider = _rate_name(getattr(session, "shipping_rate", None))
    if provider:
        return provider

    shipping_cost_obj = getattr(session, "shipping_cost", None)
    if shipping_cost_obj is not None:
        provider = _rate_name(getattr(shipping_cost_obj, "shipping_rate", None))
        if provider:
            return provider

    target_cents = shipping_cost * 100
    for option in getattr(session, "shipping_options", None) or []:
        amount = getattr(option, "shipping_amount", None)
        if amount is None and isinstance(option, dict):
            amount = option.get("shipping_amount")
        if amount is None or abs(float(amount) - target_cents) >= 1:
            continue
        rate = getattr(option, "shipping_rate", None)
        if rate is None and isinstance(option, dict):
            rate = option.get("shipping_rate")
        provider = _rate_name(rate)
        if provider:
            return provider
    return ""


def build_row(session) -> list:
    """Cols A–N exactly as GAS `saveOrderToSheet` writes them, in one list."""
    customer_name, _email = _customer(session)
    items, total_quantity = _line_items(session)
    shipping_cost = _shipping_cost(session)
    return [
        _iso_now(),  # A Timestamp
        customer_name,  # B Customer Name
        str(getattr(session, "id", "") or ""),  # C Stripe Session ID
        "",  # D Wix Order Number (unused — Wix deprecated)
        "",  # E Wix Order ID (unused — Wix deprecated)
        items,  # F Items Purchased
        total_quantity,  # G Total Quantity
        _dollars(session, "amount_total"),  # H Amount
        str(getattr(session, "currency", "") or "usd").upper(),  # I Currency
        _address(session),  # J Shipping Address
        f"{shipping_cost:.2f}",  # K Shipping Cost
        f"{_fee_dollars(session):.2f}",  # L Stripe Transaction Fee
        _shipping_provider(session, shipping_cost),  # M Shipping Provider
        "",  # N Tracking Number (filled by an admin downstream)
    ]


def _notify(session, row: list) -> None:
    """GAS parity: same admin notification. Non-critical — the row is already written."""
    _name, customer_email = _customer(session)
    try:
        order_notification.send_order_notification(
            session=session,
            customer_name=row[1],
            customer_email=customer_email,
            items=row[5],
            total_quantity=row[6],
            amount_total=float(row[7]),
            shipping_cost=float(row[10]),
            shipping_address=row[9],
            stripe_fee=float(row[11]),
            currency=row[8],
        )
    except Exception:  # noqa: BLE001 - never fail the sync on a mail problem
        logger.warning("[order-sync] notification failed for %s", row[2], exc_info=True)


def sync(session_id: str) -> dict:
    """Retrieve the session and, if it's ledger-tagged, append the full row (idempotent)."""
    session = stripe_client.retrieve_session_full(session_id)
    if session is None:
        return {"status": "error", "error": "Stripe not configured"}

    metadata = _metadata(session)
    if metadata.get("channel") == "meta":
        return {
            "status": "skipped",
            "reason": "meta/Wix order path stays on Rails (Wix deprecated)",
        }
    if not _ledger_tagged(metadata):
        return {"status": "skipped", "reason": "not ledger-tagged"}

    if stripe_checkout_log.record_exists(session_id):
        return {"status": "already_exists"}

    # Assert the session is actually PAID before writing. The audit tab is
    # APPEND-ONLY and dedups on col C, so a row written for an unpaid session can
    # never be corrected by a later event: the paid state would be silently lost.
    # `checkout.session.completed` is NOT proof of payment -- with asynchronous
    # payment methods it fires with payment_status "unpaid" and the money arrives
    # later via checkout.session.async_payment_succeeded, which carries the SAME
    # session id. Skipping (not raising) also leaves the col-C slot free, so the
    # paid event still writes the row when it lands.
    payment_status = str(getattr(session, "payment_status", "") or "").strip().lower()
    if payment_status != "paid":
        logger.warning(
            "[order-sync] %s is not paid (payment_status=%r); not writing an "
            "append-only audit row yet",
            session_id,
            payment_status or None,
        )
        return {"status": "skipped", "reason": "unpaid"}

    # Assert the session total matches what checkout INTENDED, when the intent was
    # recorded in metadata. Same reasoning as the paid gate: the audit tab is
    # append-only and dedups on col C, so a wrong-amount row can never be corrected
    # later. This targets the observed failure mode where a session's line items and
    # its expected total disagree (the r6432-r6437 value swap). When metadata carries
    # no expected total there is nothing to assert, so behaviour is unchanged.
    expected_cents = _expected_amount_cents(metadata)
    if expected_cents is not None:
        actual_cents = int(getattr(session, "amount_total", 0) or 0)
        if actual_cents != expected_cents:
            logger.error(
                "[order-sync] %s amount mismatch: expected %d cents, Stripe says %d; "
                "refusing to write an append-only audit row",
                session_id,
                expected_cents,
                actual_cents,
            )
            return {
                "status": "skipped",
                "reason": "amount_mismatch",
                "expected_amount_total": expected_cents,
                "actual_amount_total": actual_cents,
            }

    row = build_row(session)
    environment = _environment_label(session)

    # Re-check immediately before the write: the Apps Script job may have written this
    # session between the first check and here, and both writers dedup on col C.
    if stripe_checkout_log.record_exists(session_id):
        return {"status": "already_exists"}

    if not stripe_checkout_log.append_record(row=row, environment=environment):
        return {"status": "error", "error": "append failed"}

    _notify(session, row)
    return {"status": "created"}
