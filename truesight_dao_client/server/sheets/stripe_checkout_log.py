"""Port of Rails `Gdrive::StripeCheckoutLog` — the **Stripe Social Media Checkout ID** audit tab
(every Stripe checkout lands here; feeds `stripe_sales_sync.gs` ledger routing). Uses the
agroverse_qr_code key.

KAN-274: Edgar writes the **full row**, exactly as the Apps Script `saveOrderToSheet` does —
cols A–N in a SINGLE append (no append-then-patch), then the environment marker in col Q.
Cols O–P belong to downstream GAS writers and are never touched. Dedup on col C.
"""

from __future__ import annotations

import re

from ..config import get_settings
from . import base

SPREADSHEET_ID = "1GE7PUq-UT6x2rBN-Q2ksogbWpgyuh2SaxJyG_uEK6PU"
SHEET = "Stripe Social Media Checkout ID"
SESSION_COL = 3  # col C (1-based) — Stripe Session ID
LAST_DATA_COL = "N"  # col 14 — last column GAS `saveOrderToSheet` writes
ENVIRONMENT_COL = "Q"  # col 17, PRODUCTION/SANDBOX
ROW_WIDTH = 14  # A..N


def _key() -> str:
    return get_settings().google_sa_json_qr_sales


def record_exists(session_id: str) -> bool:
    if not (session_id or "").strip():
        return False
    rows = base.get_values(
        SPREADSHEET_ID,
        f"{base.quoted_prefix(SHEET)}!A:{LAST_DATA_COL}",
        key_path=_key(),
    )
    target = session_id.strip()
    return any(
        base.cell(r, SESSION_COL).strip() == target for r in (rows[1:] if rows else [])
    )


def append_record(row: list, environment: str | None = None) -> bool:
    """Append cols A–N in ONE write, then stamp col Q. Returns True on success.

    `row` is the 14-value list built by `order_sync.build_row` (cols A–N in GAS order).
    """
    key = _key()
    prefix = base.quoted_prefix(SHEET)
    values = [("" if v is None else v) for v in list(row or [])[:ROW_WIDTH]]
    values += [""] * (ROW_WIDTH - len(values))
    try:
        resp = base.append_row(
            SPREADSHEET_ID, f"{prefix}!A:{LAST_DATA_COL}", values, key_path=key
        )
        if environment:
            updated = (resp.get("updates") or {}).get("updatedRange", "")
            m = re.search(r"![A-Z]+(\d+):", updated)
            if m:
                base.update_cell(
                    SPREADSHEET_ID,
                    f"{prefix}!{ENVIRONMENT_COL}{m.group(1)}",
                    str(environment).upper(),
                    key_path=key,
                )
        return True
    except Exception:  # noqa: BLE001 - caller reports a clean error status
        return False
