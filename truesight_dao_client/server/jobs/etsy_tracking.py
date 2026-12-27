"""KAN-342: add the tracking number to the Etsy order once its sale ships.

For every row of the ``Etsy Orders`` tab (``jobs/etsy_orders.py``) that Etsy still shows as
unshipped and that has no ``Tracking Pushed`` stamp, look for the matching sale on
``QR Code Sales``: same buyer email (sale column T, else owner email L), a tracking number,
captured, recorded on or after the order date. When exactly one order and one tracking
number match, call Etsy ``createReceiptShipment``. Etsy then marks the order shipped (the
ship-by date and Seller Protection depend on it) and emails the buyer the tracking itself.
The row is stamped ``Shipped on Etsy = Yes`` and ``Tracking Pushed = <ts> <tracking>``.

Matching is by email when the order carries one: the operator records the sale with it as
the owner email (which is also what sends the tree emails), so nothing new has to be typed.
Etsy's API usually withholds the buyer's email, though (``buyer_email`` is null), so an order
without one is matched on the buyer name instead: Etsy Orders column C against the sale's
Buyer Name (column S), case and spacing ignored. Anything ambiguous -- the same email or name
on two open orders, or two different tracking numbers for one order -- is left alone and
logged for a human.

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
COL_NAME = 2  # C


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


def _name_key(name: str) -> str:
    return " ".join(name.split()).casefold()


def _order_key(row: list) -> str:
    """``e:<email>`` when the order has an email, else ``n:<name>``; "" when it has neither."""
    email = _cell(row, eo.COL_EMAIL).lower()
    if email:
        return f"e:{email}"
    name = _name_key(_cell(row, COL_NAME))
    return f"n:{name}" if name else ""


def _sales_by_key(sales: list[list]) -> dict[str, list[tuple[str, str, str]]]:
    """``e:<email>`` / ``n:<name>`` -> [(sales date YYYYMMDD, tracking, provider)] for
    captured sales with tracking."""
    out: dict[str, list[tuple[str, str, str]]] = {}
    for row in sales[1:]:
        tracking = se._cell(row, se.COL_TRACKING)
        if not tracking or not se._captured(se._cell(row, se.COL_STATUS)):
            continue
        date = re.sub(r"\D", "", se._cell(row, se.COL_SALES_DATE))[:8]
        entry = (date, tracking, se._cell(row, se.COL_PROVIDER))
        email = (se._cell(row, se.COL_BUYER_EMAIL) or se._cell(row, se.COL_OWNER_EMAIL)).lower()
        name = _name_key(se._cell(row, se.COL_BUYER_NAME))
        if email:
            out.setdefault(f"e:{email}", []).append(entry)
        if name:
            out.setdefault(f"n:{name}", []).append(entry)
    return out


def plan(orders: list[list], sales: list[list]) -> tuple[list[dict], list[str]]:
    """Pushes to make (one per order) and the receipt ids left for a human."""
    open_orders = [
        (i, r, _order_key(r))
        for i, r in enumerate(orders[1:], start=2)
        if _cell(r, eo.COL_RECEIPT)
        and _cell(r, eo.COL_SHIPPED) != "Yes"
        and not _cell(r, eo.COL_TRACKING_PUSHED)
    ]
    open_orders = [o for o in open_orders if o[2]]
    per_key: dict[str, int] = {}
    for _, _, k in open_orders:
        per_key[k] = per_key.get(k, 0) + 1
    by_key = _sales_by_key(sales)
    pushes, ambiguous = [], []
    for i, r, key in open_orders:
        rid = _cell(r, eo.COL_RECEIPT)
        ordered = re.sub(r"\D", "", _cell(r, COL_ORDERED))[:8]
        matches = {(t.upper(), p) for d, t, p in by_key.get(key, []) if not ordered or d >= ordered}
        if not matches:
            continue  # not shipped yet
        if per_key[key] > 1 or len({t for t, _ in matches}) > 1:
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
