"""KAN-339: "Your Agroverse order has shipped" email for sales recorded outside Stripe.

The Apps Script ``sendTrackingEmails`` (agroverse_shop_checkout) only reads Stripe rows of
the ``Stripe Social Media Checkout ID`` tab, so an Etsy, cash or wholesale sale recorded
with a tracking number never told the buyer it had shipped (Etsy order #4294465664, 2026-12-26,
was emailed by hand). This job covers exactly those sales, from the ``QR Code Sales`` tab
that every ``[SALES EVENT]`` writes:

* tracking number (O) set, a buyer email (T, else owner email L), and **no** Stripe Session
  ID (M) -- Stripe orders stay with the Apps Script job until KAN-344 moves them here, so a
  buyer can never get two emails;
* a captured row (status J is not IGNORED / claimed / released);
* Sales Date (H) on or after ``DAO_PROTOCOL_SHIPPED_EMAIL_SINCE`` (YYYYMMDD). Unset = the job
  does nothing, so a deploy can never mail the whole sales history;
* column U ("Shipped Email Sent") blank.

Rows with the same buyer email and tracking number are one parcel and get ONE email listing
every QR code, each with its tree page. Column U is stamped ``sending <ts>`` BEFORE the send
and ``<ts>`` after, so a crash mid-send leaves the row marked and it is never sent twice
(a stuck ``sending`` row is logged for a human instead).

Run every 15 minutes by ``deploy/truesight-dao-shipped-emails.timer`` (console script
``truesight-dao-send-shipped-emails``; ``--dry-run`` prints what would be sent).
"""

from __future__ import annotations

import argparse
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.message import EmailMessage

from ..config import get_settings
from ..native.sales_capture import CLAIMED_BY, OPS_SHEET_ID, RELEASED_BY, SALES_TAB
from ..services import order_notification
from ..services.tree_planted_notification import record_url
from ..sheets import base as sheets

logger = logging.getLogger("dao_protocol.jobs.shipped_emails")

# QR Code Sales columns (0-based).
COL_QR = 4  # E
COL_SALES_DATE = 7  # H
COL_STATUS = 9  # J
COL_OWNER_EMAIL = 11  # L
COL_STRIPE_SESSION = 12  # M
COL_PROVIDER = 13  # N
COL_TRACKING = 14  # O
COL_BUYER_NAME = 18  # S
COL_BUYER_EMAIL = 19  # T
COL_SENT = 20  # U
SENT_HEADER = "Shipped Email Sent"
SENT_LETTER = "U"

SUBJECT = "Your Agroverse order has shipped!"
DEFAULT_FROM = "Agroverse <admin+edgar@truesight.me>"
REPLY_TO = "community@agroverse.shop"

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def tracking_url(tracking: str, provider: str = "") -> str:
    """Carrier tracking link (port of GAS ``getTrackingUrl``, plus the provider name)."""
    t = tracking.strip().upper().replace(" ", "")
    p = provider.strip().lower()
    if t.startswith("1Z") or "ups" in p:
        return f"https://www.ups.com/track?loc=en_US&tracknum={t}"
    if re.fullmatch(r"\d{12}|\d{15}", t) or "fedex" in p:
        return f"https://www.fedex.com/fedextrack/?trknbr={t}"
    if "dhl" in p:
        return f"https://www.dhl.com/us-en/home/tracking.html?tracking-id={t}"
    return f"https://tools.usps.com/go/TrackConfirmAction?tLabels={t}"


def _cell(row: list, idx: int) -> str:
    return str(row[idx]).strip() if idx < len(row) and row[idx] is not None else ""


@dataclass
class Parcel:
    email: str
    tracking: str
    provider: str
    buyer_name: str
    qr_codes: list[str] = field(default_factory=list)
    rows: list[int] = field(default_factory=list)  # 1-based sheet rows


def _captured(status: str) -> bool:
    s = status.strip()
    return not (s.upper().startswith("IGNORED") or s in (CLAIMED_BY, RELEASED_BY))


def pending_parcels(rows: list[list], since: str) -> tuple[list[Parcel], list[int]]:
    """Group eligible rows (``rows[0]`` = header) into parcels. Also returns stuck rows."""
    parcels: dict[tuple[str, str], Parcel] = {}
    stuck: list[int] = []
    for i, row in enumerate(rows[1:], start=2):
        sent = _cell(row, COL_SENT)
        if sent:
            if sent.startswith("sending"):
                stuck.append(i)
            continue
        tracking = _cell(row, COL_TRACKING)
        email = _cell(row, COL_BUYER_EMAIL) or _cell(row, COL_OWNER_EMAIL)
        if not tracking or not _EMAIL.match(email) or _cell(row, COL_STRIPE_SESSION):
            continue
        if not _captured(_cell(row, COL_STATUS)):
            continue
        sales_date = re.sub(r"\D", "", _cell(row, COL_SALES_DATE))[:8]
        if len(sales_date) != 8 or sales_date < since:
            continue
        key = (email.lower(), tracking.upper())
        parcel = parcels.get(key)
        if parcel is None:
            parcel = parcels[key] = Parcel(
                email=email,
                tracking=tracking,
                provider=_cell(row, COL_PROVIDER),
                buyer_name=_cell(row, COL_BUYER_NAME),
            )
        qr = _cell(row, COL_QR)
        if qr and qr not in parcel.qr_codes:
            parcel.qr_codes.append(qr)
        parcel.rows.append(i)
    return list(parcels.values()), stuck


def build_message(p: Parcel) -> tuple[str, str]:
    first = p.buyer_name.split()[0] if p.buyer_name.strip() else ""
    carrier = p.provider.strip() or "the carrier"
    lines = [
        f"Hi {first}," if first else "Hello,",
        "",
        f"Good news: your Agroverse order has shipped with {carrier}.",
        "",
        f"Tracking number: {p.tracking}",
        f"Track your package: {tracking_url(p.tracking, p.provider)}",
        "",
    ]
    if p.qr_codes:
        lines.append(
            "Every item carries a QR code. Its page shows the farm your cacao came from and "
            "the tree your purchase is funding, with your certificate once the tree is planted:"
        )
        lines += [f"  - {qr}: {record_url(qr)}" for qr in p.qr_codes]
        lines.append("")
    lines += [
        "Thank you for supporting regenerative cacao farmers in Brazil. If you have any "
        f"questions, just reply to this email or write to {REPLY_TO}.",
        "",
        "Warmly,",
        "The Agroverse team",
    ]
    return SUBJECT, "\n".join(lines)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _stamp(rows: list[int], value: str) -> None:
    sheets.batch_update(
        OPS_SHEET_ID,
        [
            {"range": f"{sheets.quoted_prefix(SALES_TAB)}!{SENT_LETTER}{r}", "values": [[value]]}
            for r in rows
        ],
    )


def _send(p: Parcel) -> None:
    settings = get_settings()
    token_path = (settings.gmail_token_json or "").strip()
    if not token_path or not os.path.isfile(token_path):
        raise RuntimeError("Gmail token not found")
    subject, body = build_message(p)
    msg = EmailMessage()
    msg["To"] = p.email
    msg["From"] = (settings.shipped_email_from or "").strip() or DEFAULT_FROM
    msg["Reply-To"] = REPLY_TO
    msg["Subject"] = subject
    msg.set_content(body)
    order_notification._gmail_send(msg, token_path, float(settings.gmail_timeout_s))


def run(dry_run: bool = False) -> dict:
    since = (get_settings().shipped_email_since or "").strip()
    result = {"sent": 0, "failed": 0, "stuck": [], "would_send": []}
    if not re.fullmatch(r"\d{8}", since):
        logger.info("shipped emails: DAO_PROTOCOL_SHIPPED_EMAIL_SINCE unset -- nothing to do")
        return result
    rows = sheets.get_values(OPS_SHEET_ID, f"{sheets.quoted_prefix(SALES_TAB)}!A:U")
    if not rows:
        return result
    parcels, stuck = pending_parcels(rows, since)
    result["stuck"] = stuck
    if stuck:
        logger.warning("shipped emails: rows stuck mid-send, check by hand: %s", stuck)
    if dry_run:
        result["would_send"] = [
            {"rows": p.rows, "qr_codes": p.qr_codes, "tracking": p.tracking} for p in parcels
        ]
        return result
    if parcels and _cell(rows[0], COL_SENT) != SENT_HEADER:
        sheets.batch_update(
            OPS_SHEET_ID,
            [
                {
                    "range": f"{sheets.quoted_prefix(SALES_TAB)}!{SENT_LETTER}1",
                    "values": [[SENT_HEADER]],
                }
            ],
        )
    for p in parcels:
        _stamp(p.rows, f"sending {_now()}")
        try:
            _send(p)
        except Exception:  # noqa: BLE001 - one bad parcel must not stop the rest
            logger.exception("shipped emails: send failed for rows %s", p.rows)
            _stamp(p.rows, "")  # not sent: let the next run retry it
            result["failed"] += 1
            continue
        _stamp(p.rows, _now())
        result["sent"] += 1
        logger.info("shipped emails: sent for rows %s (%s)", p.rows, ", ".join(p.qr_codes))
    return result


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--dry-run", action="store_true", help="print what would be sent")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    print(run(dry_run=args.dry_run))
