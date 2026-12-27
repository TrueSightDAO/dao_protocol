"""KAN-341: pull AgroverseCacao Etsy orders into Edgar (port of GAS ``syncEtsyOrders``).

Every paid Etsy receipt is written once to the ``Etsy Orders`` tab of the operations sheet
(the one holding ``QR Code Sales``), deduped on the receipt id in column A, and the admin
gets the same "New Etsy order" email the Apps Script version sent. The shipped flag
(column M) is refreshed for receipts still inside the look-back window.

Deliberately NOT the ``Stripe Social Media Checkout ID`` tab the GAS version wrote to: the
Apps Script ``stripe_sales_sync`` books ledger rows from that tab, and an Etsy row there
could be booked a second time next to its ``[SALES EVENT]``. (The GAS writer also put the
"Etsy" channel marker into column O, which is ``Tracking Notification Sent``.)

The row is the order, not the sale: which QR code went in the parcel is only known when it
ships and the ``[SALES EVENT]`` is recorded. ``jobs/shipped_emails.py`` (KAN-342) matches
that sale back to the order by buyer email and pushes the tracking number to Etsy.

Run every 15 minutes by ``deploy/truesight-dao-etsy-orders.timer`` (console script
``truesight-dao-sync-etsy-orders``). Until the one-time consent (KAN-345) it logs and exits.
"""

from __future__ import annotations

import argparse
import logging
import os
import time
from datetime import datetime, timezone
from email.message import EmailMessage

from ..config import get_settings
from ..native.sales_capture import OPS_SHEET_ID
from ..services import etsy, order_notification
from ..sheets import base as sheets

logger = logging.getLogger("dao_protocol.jobs.etsy_orders")

TAB = "Etsy Orders"
HEADERS = [
    "Receipt ID",
    "Ordered (UTC)",
    "Buyer Name",
    "Buyer Email",
    "Items",
    "Quantity",
    "Item Total",
    "Shipping Charged",
    "Tax",
    "Grand Total",
    "Currency",
    "Ship To",
    "Shipped on Etsy",
    "Tracking Pushed",
    "Etsy Fee",
    "Etsy Net",
    "Synced At",
]
COL_RECEIPT = 0  # A
COL_EMAIL = 3  # D
COL_SHIPPED = 12  # M
COL_TRACKING_PUSHED = 13  # N
LAST_COL = "Q"

LOOKBACK_S = 7 * 24 * 3600
PAGE = 100
MAX_PAGES = 10


def money(m: dict | None) -> float:
    """Etsy Money ``{amount, divisor}`` -> float."""
    if not m:
        return 0.0
    return round(float(m.get("amount") or 0) / float(m.get("divisor") or 100), 2)


def _ordered(receipt: dict) -> str:
    ts = receipt.get("created_timestamp") or receipt.get("create_timestamp")
    if not ts:
        return ""
    return datetime.fromtimestamp(int(ts), timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _items(receipt: dict) -> tuple[str, int]:
    parts, qty = [], 0
    for tx in receipt.get("transactions") or []:
        q = int(tx.get("quantity") or 1)
        qty += q
        variations = ", ".join(
            f"{v.get('formatted_name')}: {v.get('formatted_value')}"
            for v in tx.get("variations") or []
            if v.get("formatted_name")
        )
        title = (tx.get("title") or "Etsy item").strip()
        parts.append(f"{title}{f' ({variations})' if variations else ''} (x{q})")
    return "; ".join(parts), qty


def _ship_to(receipt: dict) -> str:
    if receipt.get("formatted_address"):
        return " ".join(str(receipt["formatted_address"]).split())
    fields = ("name", "first_line", "second_line", "city", "state", "zip", "country_iso")
    return ", ".join(str(receipt[f]) for f in fields if receipt.get(f))


def build_row(receipt: dict, synced_at: str) -> list:
    items, qty = _items(receipt)
    return [
        str(receipt.get("receipt_id")),
        _ordered(receipt),
        (receipt.get("name") or "").strip(),
        (receipt.get("buyer_email") or "").strip(),
        items,
        qty,
        money(receipt.get("subtotal")),
        money(receipt.get("total_shipping_cost")),
        money(receipt.get("total_tax_cost")),
        money(receipt.get("grandtotal")),
        (receipt.get("grandtotal") or {}).get("currency_code") or "USD",
        _ship_to(receipt),
        "Yes" if receipt.get("is_shipped") else "No",
        "",
        "",
        "",
        synced_at,
    ]


def fetch_receipts(min_created: int) -> list[dict]:
    out: list[dict] = []
    for page in range(MAX_PAGES):
        data = etsy.get(
            f"/application/shops/{etsy.shop_id()}/receipts",
            {
                "min_created": min_created,
                "limit": PAGE,
                "offset": page * PAGE,
                "sort_on": "created",
                "sort_order": "desc",
            },
        )
        results = data.get("results") or []
        out += results
        if len(results) < PAGE:
            break
    return out


def ensure_tab() -> list[list]:
    """Rows of the tab (header first), creating it with the header if missing."""
    prefix = sheets.quoted_prefix(TAB)
    try:
        rows = sheets.get_values(OPS_SHEET_ID, f"{prefix}!A:{LAST_COL}")
    except Exception:  # noqa: BLE001 - the Sheets API 400s on a missing tab
        sheets.sheets_service().spreadsheets().batchUpdate(
            spreadsheetId=OPS_SHEET_ID,
            body={"requests": [{"addSheet": {"properties": {"title": TAB}}}]},
        ).execute()
        rows = []
    if not rows:
        sheets.batch_update(OPS_SHEET_ID, [{"range": f"{prefix}!A1", "values": [HEADERS]}])
        rows = [HEADERS]
    return rows


def notification(row: list) -> tuple[str, str]:
    (rid, ordered, name, email, items, qty, item_total, shipping, tax, total, cur, ship_to) = row[
        :12
    ]
    sym = "$" if cur == "USD" else f"{cur} "
    subject = f"[Etsy] New Order: {name or 'Unknown'} - {sym}{total:.2f}"
    body = "\n".join(
        [
            "New Etsy order received!",
            "",
            f"Ordered: {ordered} UTC",
            f"Etsy receipt: {rid}",
            f"Buyer: {name}  <{email or 'no email'}>",
            f"Ship to: {ship_to}",
            "",
            f"Items: {items}",
            f"Quantity: {qty}",
            "",
            f"Item total: {sym}{item_total:.2f}",
            f"Shipping charged: {sym}{shipping:.2f}",
            f"Tax: {sym}{tax:.2f}",
            f"Order total: {sym}{total:.2f}",
            "",
            f"Etsy: https://www.etsy.com/your/orders/sold?order_id={rid}",
            "",
            "Record the [SALES EVENT] with the QR code, the buyer's email as Owner email and "
            "the tracking number when it ships: Edgar then emails the buyer and adds the "
            "tracking to the Etsy order.",
            "",
            "---",
            "Automated notification from Edgar (KAN-341).",
        ]
    )
    return subject, body


def _notify(row: list) -> None:
    settings = get_settings()
    to = (settings.order_notification_email or "").strip()
    token = (settings.gmail_token_json or "").strip()
    if not to or not token or not os.path.isfile(token):
        logger.info("etsy orders: admin notification skipped (no recipient or Gmail token)")
        return
    subject, body = notification(row)
    msg = EmailMessage()
    msg["To"] = to
    msg["From"] = settings.order_notification_from or to
    msg["Subject"] = subject
    msg.set_content(body)
    try:
        order_notification._gmail_send(msg, token, float(settings.gmail_timeout_s))
    except Exception:  # noqa: BLE001 - the row is written; the email is best-effort
        logger.warning("etsy orders: admin notification failed", exc_info=True)


def run(now: float | None = None) -> dict:
    now = time.time() if now is None else now
    result = {"new": 0, "shipped_updates": 0, "skipped": ""}
    try:
        receipts = fetch_receipts(int(now - LOOKBACK_S))
    except etsy.NotConnected:
        result["skipped"] = "not connected to Etsy (KAN-345)"
        logger.info("etsy orders: %s", result["skipped"])
        return result
    rows = ensure_tab()
    known = {
        str(r[COL_RECEIPT]).strip(): i
        for i, r in enumerate(rows[1:], start=2)
        if r and str(r[COL_RECEIPT]).strip()
    }
    synced_at = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    prefix = sheets.quoted_prefix(TAB)
    updates = []
    for receipt in sorted(receipts, key=lambda r: r.get("created_timestamp") or 0):
        rid = str(receipt.get("receipt_id") or "")
        if not rid:
            continue
        if rid in known:
            r = known[rid]
            if r < 0:
                continue  # appended earlier in this run
            shipped = "Yes" if receipt.get("is_shipped") else "No"
            current = rows[r - 1]
            if (current[COL_SHIPPED] if len(current) > COL_SHIPPED else "") != shipped:
                updates.append({"range": f"{prefix}!M{r}", "values": [[shipped]]})
            continue
        if not (receipt.get("is_paid") or receipt.get("was_paid")):
            continue  # picked up on a later run once Etsy marks it paid
        row = build_row(receipt, synced_at)
        sheets.append_row(OPS_SHEET_ID, f"{prefix}!A:{LAST_COL}", row)
        known[rid] = -1
        result["new"] += 1
        logger.info("etsy orders: new receipt %s", rid)
        _notify(row)
    if updates:
        sheets.batch_update(OPS_SHEET_ID, updates)
        result["shipped_updates"] = len(updates)
    return result


def main(argv: list[str] | None = None) -> None:
    argparse.ArgumentParser(description=__doc__.split("\n", 1)[0]).parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    print(run())
    from . import etsy_tracking  # KAN-342: push tracking for orders whose sale has shipped

    print(etsy_tracking.run())
