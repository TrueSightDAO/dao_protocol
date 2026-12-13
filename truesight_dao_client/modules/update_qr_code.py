#!/usr/bin/env python3
"""Submit [QR CODE UPDATE EVENT] to Edgar.

Browser equivalent: dapp.truesight.me/update_qr_code.html

Run from the dao_client repo root:
    python -m truesight_dao_client.modules.update_qr_code --help

Named flags (each maps to the exact label the GAS parser expects):

    --qr-code VALUE         (label: QR Code)
    --associated-member VALUE  (label: Associated Member \u2014 note the 'd')
    --new-status VALUE      (label: New Status)
    --new-email VALUE       (label: New Email)
    --tree-guardian-name VALUE   (label: Tree Guardian Name \u2014 col AD)
    --tree-guardian-email VALUE  (label: Tree Guardian Email \u2014 col AJ)
    --buyer-name VALUE      (label: Buyer Name \u2014 col AI)
    --stripe-session-id VALUE  (label: Stripe Session ID)
    --shipping-provider VALUE  (label: Shipping Provider)
    --tracking-number VALUE   (label: Tracking Number)

The --attr escape hatch also works.
"""

import sys

from ..edgar_client import build_event_cli
from ..validators import guardian_email_format


def _guardian_email_or_placeholder(value: str) -> None:
    """Validate a Tree Guardian Email, tolerating the two non-values.

    ``""`` (not supplied) and a ``-- ... --`` placeholder both mean "leave the
    stored address alone" -- they are not addresses to validate. Everything
    else goes through the same check Edgar applies, so a malformed address
    fails here at sign time with the identical message rather than travelling
    to Edgar and coming back a 400.
    """
    raw = str(value or "").strip()
    if not raw or raw.startswith("--"):
        return
    guardian_email_format(raw)


main = build_event_cli(
    event_name="QR CODE UPDATE EVENT",
    canonical_labels=[
        "QR Code",
        "Associated Member",
        "New Status",
        "New Email",
        "Tree Guardian Name",
        "Tree Guardian Email",
        "Buyer Name",
        "Stripe Session ID",
        "Shipping Provider",
        "Tracking Number",
    ],
    dapp_page="update_qr_code.html",
    validators={
        # Only the guardian email is format-checked client-side. The KAN-239
        # ownership gate deliberately stays server-side: it needs the verified
        # signer identity and the live registry, neither of which the CLI can
        # know reliably.
        "Tree Guardian Email": _guardian_email_or_placeholder,
    },
)

if __name__ == "__main__":
    sys.exit(main())
