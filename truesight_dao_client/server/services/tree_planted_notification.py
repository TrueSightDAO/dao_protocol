"""The "your tree has been planted" emails sent when a QR is linked to a tree.

Restores the owner email the Apps Script ``sendTreePlantedNotificationEmail_`` sent
(process_tree_planting_link.js), which the native port (KAN-285) had not carried over, and adds
a second email to the **tree guardian** (Agroverse QR codes col AJ, KAN-251) when one is on file.
The guardian is often not the buyer: a buyer gifts the tree, so each person gets their own email.
Neither email ever carries the other person's address.

Mail goes through the same Gmail API path as the admin order notification
(``order_notification._gmail_send``, admin mailbox OAuth token). A missing token, or a failed
send, is logged and reported, never raised: by the time this runs the sheet and ledger writes
are already committed.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from email.message import EmailMessage
from urllib.parse import quote

from ..config import get_settings
from . import order_notification

logger = logging.getLogger(__name__)

DEFAULT_FROM = "TrueSight DAO <admin+edgar@truesight.me>"
CLOSING = (
    "Thank you for helping restore Brazil's rainforests, the Amazon and the Atlantic Forest, "
    "with TrueSight DAO and Agroverse."
)


@dataclass
class Planting:
    qr_code: str
    planting_date: str = ""
    latitude: str = ""
    longitude: str = ""
    photo_url: str = ""


def record_url(qr_code: str) -> str:
    return f"https://truesight.me/qr/?id={quote(qr_code, safe='')}"


def _detail_lines(p: Planting) -> list[str]:
    lines = [f"Planting date: {p.planting_date or 'N/A'}"]
    if p.latitude and p.longitude:
        lines.append(f"Location: {p.latitude}, {p.longitude}")
    if p.photo_url:
        lines.append(f"Photo: {p.photo_url}")
    return lines


def owner_message(p: Planting) -> tuple[str, str]:
    """Subject and body, the Apps Script wording (QR owner = the buyer)."""
    subject = f"Your Sunmint tree ({p.qr_code}) has been planted"
    body = [
        f"Good news - the tree behind your Sunmint pledge (QR code {p.qr_code}) has been planted.",
        "",
        *_detail_lines(p),
        "",
        f"View the full record: {record_url(p.qr_code)}",
        "",
        CLOSING,
    ]
    return subject, "\n".join(body)


def guardian_message(p: Planting, guardian_name: str) -> tuple[str, str]:
    """Subject and body for the tree guardian."""
    name = guardian_name.strip()
    subject = "You are now the guardian of a tree planted in Brazil"
    body = [
        f"Dear {name}," if name else "Hello,",
        "",
        "A cacao tree has been planted in Brazil's rainforest and you have been named its "
        f"tree guardian (QR code {p.qr_code}).",
        "",
        *_detail_lines(p),
        "",
        "Follow your tree, from the farm to the planting, and download your Certificate of "
        f"Tree Guardianship once it is issued: {record_url(p.qr_code)}",
        "",
        CLOSING,
    ]
    return subject, "\n".join(body)


def _send(to: str, subject: str, body: str) -> bool:
    settings = get_settings()
    token_path = (settings.gmail_token_json or "").strip()
    if not token_path or not os.path.isfile(token_path):
        logger.info("[tree-link] tree-planted email skipped: Gmail token not found")
        return False
    msg = EmailMessage()
    msg["To"] = to
    msg["From"] = (settings.tree_notification_from or "").strip() or DEFAULT_FROM
    msg["Subject"] = subject
    msg.set_content(body)
    try:
        order_notification._gmail_send(msg, token_path, float(settings.gmail_timeout_s))
    except Exception:  # noqa: BLE001 - never fail a committed link over an email
        logger.warning("[tree-link] tree-planted email failed (%s)", subject, exc_info=True)
        return False
    logger.info("[tree-link] tree-planted email sent (%s)", subject)
    return True


def notify(
    p: Planting, owner_email: str, guardian_email: str, guardian_name: str
) -> dict[str, str]:
    """Send the owner and guardian emails. Returns {role: 'sent'|'error'|'none'}."""
    owner = owner_email.strip()
    guardian = guardian_email.strip()
    result = {"owner": "none", "guardian": "none"}
    if owner:
        result["owner"] = "sent" if _send(owner, *owner_message(p)) else "error"
    if guardian and guardian.lower() != owner.lower():
        result["guardian"] = (
            "sent" if _send(guardian, *guardian_message(p, guardian_name)) else "error"
        )
    elif guardian:
        result["guardian"] = result["owner"]  # same inbox: the owner email already reached it
    return result
