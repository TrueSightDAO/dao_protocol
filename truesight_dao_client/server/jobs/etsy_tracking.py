"""KAN-342: add the tracking number to the Etsy order once its sale ships.

For every row of the ``Etsy Orders`` tab (``jobs/etsy_orders.py``) that Etsy still shows as
unshipped and that has no ``Tracking Pushed`` stamp, look for the matching sale on
``QR Code Sales``: same buyer email (sale column T, else owner email L), a tracking number,
captured, recorded on or after the order date. When exactly one order and one tracking
number match, call Etsy ``createReceiptShipment``. Etsy then marks the order shipped (the
ship-by date and Seller Protection depend on it) and emails the buyer the tracking itself.
The row is stamped ``Shipped on Etsy = Yes`` and ``Tracking Pushed = <ts> <tracking>``.

Matching by email is deliberate: the order carries the buyer's email and the operator
records the sale with it as the owner email (which is also what sends the tree emails), so
nothing new has to be typed. Anything ambiguous -- the same email on two open orders, or two
different tracking numbers for one order -- is left alone and logged for a human.

Runs inside the Etsy order timer, right after the sync (``etsy_orders.main``).
"""

from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timezone

from ..native.sales_capture import OPS_SHEET_ID, SALES_TAB
from ..services import etsy
from ..sheets import base as sheets
from . import etsy_orders as eo
from . import shipped_emails as se

logger = logging.getLogger("dao_protocol.jobs.etsy_tracking")

COL_ORDERED = 1  # B


def carrier_name(provider: str, tracking: str) -> str:
    """Etsy carrier name for ``createReceiptShipment``."""
    p = provider.strip().lower()
    t = tracking.strip().upper()
    for name in ("usps", "fedex", "dhl", "ups"):
        if name in p:
            return name
    if t.startswith("1Z"):
        return "ups"
    return "usps" if not p else p


def _cell(row: list, idx: int) -> str:
    return str(row[idx]).strip() if idx < len(row) and row[idx] is not None else ""


def _sales_by_email(sales: list[list]) -> dict[str, list[tuple[str, str, str]]]:
    """email -> [(sales date YYYYMMDD, tracking, provider)] for captured sales with tracking."""
    out: dict[str, list[tuple[str, str, str]]] = {}
    for row in sales[1:]:
        tracking = se._cell(row, se.COL_TRACKING)
        email = (se._cell(row, se.COL_BUYER_EMAIL) or se._cell(row, se.COL_OWNER_EMAIL)).lower()
        if not tracking or not email or not se._captured(se._cell(row, se.COL_STATUS)):
            continue
        date = re.sub(r"\D", "", se._cell(row, se.COL_SALES_DATE))[:8]
        out.setdefault(email, []).append((date, tracking, se._cell(row, se.COL_PROVIDER)))
    return out


def plan(orders: list[list], sales: list[list]) -> tuple[list[dict], list[str]]:
    """Pushes to make (one per order) and the receipt ids left for a human."""
    open_orders = [
        (i, r)
        for i, r in enumerate(orders[1:], start=2)
        if _cell(r, eo.COL_RECEIPT)
        and _cell(r, eo.COL_SHIPPED) != "Yes"
        and not _cell(r, eo.COL_TRACKING_PUSHED)
        and _cell(r, eo.COL_EMAIL)
    ]
    per_email: dict[str, int] = {}
    for _, r in open_orders:
        e = _cell(r, eo.COL_EMAIL).lower()
        per_email[e] = per_email.get(e, 0) + 1
    by_email = _sales_by_email(sales)
    pushes, ambiguous = [], []
    for i, r in open_orders:
        rid, email = _cell(r, eo.COL_RECEIPT), _cell(r, eo.COL_EMAIL).lower()
        ordered = re.sub(r"\D", "", _cell(r, COL_ORDERED))[:8]
        matches = {
            (t.upper(), p) for d, t, p in by_email.get(email, []) if not ordered or d >= ordered
        }
        if not matches:
            continue  # not shipped yet
        if per_email[email] > 1 or len({t for t, _ in matches}) > 1:
            ambiguous.append(rid)
            continue
        tracking, provider = next(iter(matches))
        pushes.append({"row": i, "receipt_id": rid, "tracking": tracking, "provider": provider})
    return pushes, ambiguous


def run(now: float | None = None) -> dict:
    now = time.time() if now is None else now
    result = {"pushed": 0, "failed": 0, "ambiguous": [], "skipped": ""}
    if not etsy.status()["connected"]:
        result["skipped"] = "not connected to Etsy (KAN-345)"
        return result
    orders = sheets.get_values(OPS_SHEET_ID, f"{sheets.quoted_prefix(eo.TAB)}!A:{eo.LAST_COL}")
    if len(orders) < 2:
        return result
    sales = sheets.get_values(OPS_SHEET_ID, f"{sheets.quoted_prefix(SALES_TAB)}!A:U")
    pushes, result["ambiguous"] = plan(orders, sales)
    if result["ambiguous"]:
        logger.warning("etsy tracking: ambiguous, check by hand: %s", result["ambiguous"])
    stamp = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    prefix = sheets.quoted_prefix(eo.TAB)
    for p in pushes:
        try:
            etsy.post(
                f"/application/shops/{etsy.shop_id()}/receipts/{p['receipt_id']}/tracking",
                {
                    "tracking_code": p["tracking"],
                    "carrier_name": carrier_name(p["provider"], p["tracking"]),
                    "send_bcc": "true",
                },
            )
        except etsy.EtsyError:
            logger.exception("etsy tracking: push failed for receipt %s", p["receipt_id"])
            result["failed"] += 1
            continue
        sheets.batch_update(
            OPS_SHEET_ID,
            [
                {"range": f"{prefix}!M{p['row']}", "values": [["Yes"]]},
                {"range": f"{prefix}!N{p['row']}", "values": [[f"{stamp} {p['tracking']}"]]},
            ],
        )
        result["pushed"] += 1
        logger.info("etsy tracking: receipt %s marked shipped (%s)", p["receipt_id"], p["tracking"])
    return result
