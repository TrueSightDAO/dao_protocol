"""Native port of the ``payoutRegistrations`` GAS reads (KAN-306, R4).

Source of truth: ``process_payout_registration_telegram_logs.js`` (scriptId
``1MnAsIQAxcSfZO_hALOtMFJ4y1k4OnqeXKMwYs6xev600rPNUYepqcXsT``), functions
``getPendingPayoutRegistrations`` and ``getTreeRecipientMap``. ``doGet`` in
``qr_code_web_service.js`` dispatches them by ``?action=`` BEFORE any other query
parameter, so ``qr_codes.handle_query`` calls :func:`handle_action` first.

Both read the private, governor-only ``cfr program`` workbook
(``CFR_PROGRAM_SPREADSHEET_ID``), which is shared with the ledger-manager SA only.
Neither ever returns the raw ``pix_key`` column: the pending list carries the masked
key, and the tree map carries ``tree_id`` / ``pk_hash`` only.

One known, documented difference: a cell holding a real Sheets DATE would stringify in
GAS as a JavaScript ``Date.toString()``; this port reads unformatted values, so it would
show the serial number. Every value in both tabs is text today (``created_at_utc`` is an
ISO string written by both writers), so the payloads are identical.
"""

from __future__ import annotations

import os
from typing import Any, Mapping

from ..sheets import base as sheets
from .base import managed_ledger_key

PRIVATE_SHEET_ENV = "CFR_PROGRAM_SPREADSHEET_ID"
PAYOUT_REG_TAB = "payout registrations"  # PAYOUT_REG_SHEET
TREE_TAB = "tree planting"  # CFRSUB_TREE_TAB

ACTION_PENDING = "getPendingPayoutRegistrations"
ACTION_TREE_MAP = "getTreeRecipientMap"
ACTIONS = (ACTION_PENDING, ACTION_TREE_MAP)

UNFORMATTED = "UNFORMATTED_VALUE"


def _empty() -> dict:
    return {"status": "success", "data": {"count": 0, "items": []}}


def _js_string(value: Any) -> str:
    """``String(v)`` for the scalar types the Sheets API returns."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else repr(value)
    return str(value)


def _js_or_blank(value: Any) -> str:
    """``String(v || '')``: every falsy value becomes the empty string."""
    return _js_string(value) if value else ""


def _private_sheet_id() -> str:
    sheet_id = os.environ.get(PRIVATE_SHEET_ENV, "").strip()
    if not sheet_id:
        raise RuntimeError(
            "The private `cfr program` spreadsheet id is not set (SS11.8). "
            f"Set {PRIVATE_SHEET_ENV} to the governor-created sheet id."
        )
    return sheet_id


def _tab_values(tab: str) -> list[list] | None:
    """``getDataRange().getValues()`` of a tab, padded to full width; None if no tab."""
    sheet_id = _private_sheet_id()
    key = managed_ledger_key()
    meta = (
        sheets.sheets_service(key)
        .spreadsheets()
        .get(spreadsheetId=sheet_id, fields="sheets(properties(title))")
        .execute()
    )
    titles = {str((s.get("properties") or {}).get("title") or "") for s in meta.get("sheets") or []}
    if tab not in titles:
        return None
    rows = (
        sheets.get_values(sheet_id, f"'{tab}'!A1:ZZ", key_path=key, value_render_option=UNFORMATTED)
        or []
    )
    width = max((len(r) for r in rows), default=0)
    return [list(r) + [""] * (width - len(r)) for r in rows]


def _header_index(header_row: list, skip_blank: bool) -> dict[str, int]:
    """``header.forEach((h, i) => idx[h] = i)`` -- the LAST column with a name wins."""
    idx: dict[str, int] = {}
    for i, h in enumerate(header_row):
        name = _js_or_blank(h).strip()
        if skip_blank and not name:
            continue
        idx[name] = i
    return idx


def _cell(row: list, idx: dict[str, int], name: str) -> Any:
    i = idx.get(name)
    return row[i] if i is not None and i < len(row) else None


def get_pending_payout_registrations(status_filter: Any = None) -> dict:
    """Port of ``getPendingPayoutRegistrations``: masked fields only, newest first."""
    wanted = (_js_string(status_filter) if status_filter else "ALL").strip().upper()
    values = _tab_values(PAYOUT_REG_TAB)
    if values is None or len(values) < 2:
        return _empty()
    idx = _header_index(values[0], skip_blank=False)
    items = []
    for r in range(1, len(values)):
        row = values[r]
        status = _js_or_blank(_cell(row, idx, "status"))
        if wanted != "ALL" and status.strip().upper() != wanted:
            continue
        items.append(
            {
                "row": r + 1,
                "status": status,
                "submitted_date": _js_or_blank(_cell(row, idx, "created_at_utc")),
                "program_slug": _js_or_blank(_cell(row, idx, "program_slug")),
                "pk_hash": _js_or_blank(_cell(row, idx, "pk_hash")),
                "pix_key_type": _js_or_blank(_cell(row, idx, "pix_key_type")),
                "pix_key_masked": _js_or_blank(_cell(row, idx, "pix_key_masked")),
                # The raw `pix_key` column is deliberately never read into the payload.
            }
        )
    # GAS sorts with `(a < b) ? 1 : -1`, which never returns 0: V8's TimSort then
    # places later-equal rows first. Reversing before a stable descending sort keeps
    # that tie order.
    items = sorted(reversed(items), key=lambda item: item["submitted_date"], reverse=True)
    return {"status": "success", "data": {"count": len(items), "items": items}}


def get_tree_recipient_map() -> dict:
    """Port of ``getTreeRecipientMap``: ``{tree_id, pk_hash}`` pairs, first row per tree."""
    values = _tab_values(TREE_TAB)
    if values is None or len(values) < 2:
        return _empty()
    idx = _header_index(values[0], skip_blank=True)
    t_col, p_col = idx.get("tree_id"), idx.get("pk_hash")
    if t_col is None or p_col is None:
        return _empty()
    items = []
    seen: set[str] = set()
    for row in values[1:]:
        tree_id = _js_string(row[t_col]).strip()
        pk_hash = _js_string(row[p_col]).strip()
        if not tree_id or not pk_hash or tree_id in seen:
            continue
        seen.add(tree_id)
        items.append({"tree_id": tree_id, "pk_hash": pk_hash})
    return {"status": "success", "data": {"count": len(items), "items": items}}


def _error_message(exc: Exception) -> str:
    text = str(exc).strip()
    return text if text else type(exc).__name__


def handle_action(action: str, params: Mapping[str, Any]) -> dict:
    """Run one of :data:`ACTIONS`, turning any error into the script's error shape."""
    try:
        if action == ACTION_PENDING:
            return get_pending_payout_registrations(params.get("status"))
        return get_tree_recipient_map()
    except Exception as exc:  # noqa: BLE001 -- mirrors the script's catch-all
        return {"status": "error", "message": _error_message(exc)}
