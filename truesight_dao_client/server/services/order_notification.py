"""Admin "New order received!" notification — parity with the Apps Script
`sendOrderNotificationEmail` in `agroverse_shop_checkout.js` (KAN-274).

The Apps Script hard-codes its `to:` header to the admin address hard-coded in the Apps
Script. Nothing is hard-coded here: the recipient and the SMTP credentials come from config
(`DAO_PROTOCOL_ORDER_NOTIFICATION_EMAIL`, `DAO_PROTOCOL_SMTP_*`). When they are unset the
notification is SKIPPED and logged — by then the audit row is already written, so a missing
mailer must never fail the sync (the Apps Script wraps the same call in try/catch for exactly
that reason).
"""

from __future__ import annotations

import logging
import smtplib
from datetime import datetime, timezone
from email.message import EmailMessage

from ..config import get_settings

logger = logging.getLogger(__name__)


def currency_symbol(currency: str) -> str:
    """GAS: `currency === 'USD' ? '$' : (currency + ' ')`."""
    code = str(currency or "").upper()
    return "$" if code == "USD" else f"{code} "


def build_subject(customer_name: str, amount_total: float, currency: str) -> str:
    return f"New Order: {customer_name} - {currency_symbol(currency)}{float(amount_total):.2f}"


def build_body(
    *,
    session_id: str,
    order_date: str,
    payment_status: str,
    customer_name: str,
    customer_email: str,
    shipping_address: str,
    items: str,
    total_quantity,
    amount_total: float,
    shipping_cost: float,
    stripe_fee: float,
    currency: str,
) -> str:
    """Byte-for-byte the Apps Script body (same sections, same order)."""
    sym = currency_symbol(currency)
    total = float(amount_total)
    cost = float(shipping_cost)
    fee = float(stripe_fee)
    return (
        "New order received!\n\n"
        "=== ORDER DETAILS ===\n"
        f"Order Date: {order_date}\n"
        f"Stripe Session ID: {session_id}\n"
        f"Payment Status: {payment_status or 'N/A'}\n\n"
        "=== CUSTOMER INFORMATION ===\n"
        f"Name: {customer_name}\n"
        f"Email: {customer_email}\n\n"
        "=== SHIPPING ADDRESS ===\n"
        f"{shipping_address or 'No shipping address provided'}\n\n"
        "=== ORDER ITEMS ===\n"
        f"{items}\n"
        f"Total Quantity: {total_quantity}\n\n"
        "=== PRICING BREAKDOWN ===\n"
        f"Subtotal: {sym}{total - cost:.2f}\n"
        f"Shipping: {sym}{cost:.2f}\n"
        f"Total: {sym}{total:.2f}\n"
        f"Stripe Fee: {sym}{fee:.2f}\n"
        f"Net Amount: {sym}{total - fee:.2f}\n\n"
        "=== LINKS ===\n"
        "View in Stripe Dashboard: "
        "https://dashboard.stripe.com/payments?status%5B%5D=successful\n"
        f"Search for Session ID: {session_id}\n\n"
        "---\n"
        "This is an automated notification from Agroverse Shop."
    )


def send_order_notification(
    *,
    session,
    customer_name: str,
    customer_email: str,
    items: str,
    total_quantity,
    amount_total: float,
    shipping_cost: float,
    shipping_address: str,
    stripe_fee: float,
    currency: str,
) -> str:
    """Send the admin notification. Returns 'sent' | 'skipped' | 'error' — never raises."""
    settings = get_settings()
    recipient = (settings.order_notification_email or "").strip()
    if not recipient or not (settings.smtp_host or "").strip():
        logger.info(
            "[order-sync] order notification skipped: DAO_PROTOCOL_ORDER_NOTIFICATION_EMAIL "
            "and/or DAO_PROTOCOL_SMTP_HOST not configured"
        )
        return "skipped"

    session_id = str(getattr(session, "id", "") or "")
    created = getattr(session, "created", None)
    if created:
        order_date = datetime.fromtimestamp(int(created), timezone.utc).strftime(
            "%Y-%m-%d %H:%M:%S UTC"
        )
    else:
        order_date = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    msg = EmailMessage()
    msg["To"] = recipient
    msg["From"] = settings.smtp_from or settings.smtp_user or recipient
    msg["Subject"] = build_subject(customer_name, amount_total, currency)
    msg.set_content(
        build_body(
            session_id=session_id,
            order_date=order_date,
            payment_status=str(getattr(session, "payment_status", "") or ""),
            customer_name=customer_name,
            customer_email=customer_email,
            shipping_address=shipping_address,
            items=items,
            total_quantity=total_quantity,
            amount_total=amount_total,
            shipping_cost=shipping_cost,
            stripe_fee=stripe_fee,
            currency=currency,
        )
    )

    try:
        with smtplib.SMTP(
            settings.smtp_host,
            int(settings.smtp_port),
            timeout=float(settings.smtp_timeout_s),
        ) as smtp:
            if settings.smtp_starttls:
                smtp.starttls()
            if settings.smtp_user:
                smtp.login(settings.smtp_user, settings.smtp_password)
            smtp.send_message(msg)
        logger.info("[order-sync] order notification sent to %s", recipient)
        return "sent"
    except Exception:  # noqa: BLE001 - notification is non-critical, never fail the sync
        logger.warning("[order-sync] order notification failed", exc_info=True)
        return "error"
