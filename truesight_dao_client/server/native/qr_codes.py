"""GET /dao/qr-codes -- native port of the ``qrCodes`` GAS web app (KAN-306, R2).

Source of truth: ``qr_code_web_service.js`` (scriptId
``1MnAsIQAxcSfZO_hALOtMFJ4y1k4OnqeXKMwYs6xev600rPNUYepqcXsT``), function ``doGetWebLedger_``.

Read endpoints ported, in the SAME dispatch order as the Apps Script:

    ?list_contributor_names=true
    ?list_unassigned_stripe_sessions=true     [&for_qr_code=<qr>]
    ?list_all=true
    ?list=true
    ?list_with_members=true
    ?lookup=true&qr_code=<qr>

Checked first, as ``doGet`` does: ``?action=getPendingPayoutRegistrations[&status=]`` and
``?action=getTreeRecipientMap`` (R4, ``payout_registrations_read``).

Two deliberate, fail-safe differences from GAS:

* ``?list_sold_pending_tree=true`` is governor-gated, carries owner emails, and its payload
  also reads product-context columns this unit did not port. The dispatcher refuses it BY
  NAME rather than returning a partial row.
* Every other parameter combination falls through, in GAS, to the WRITE path
  (``qr_code`` + ``email_address`` update, and ``subscribe``). This GET port refuses that
  too instead of writing; the write path is its own unit.

Truthiness mirrors the script exactly, because its two helpers disagree:
``isTruthyQueryParam_`` accepts ``true`` / ``1`` / ``yes`` (used by
``list_contributor_names`` and ``list_unassigned_stripe_sessions``), while ``list`` /
``list_all`` / ``list_with_members`` / ``lookup`` compare the RAW parameter to the exact
string ``"true"`` -- so ``list=1`` is NOT a list in GAS and is not one here either.
"""

from __future__ import annotations

from typing import Any, Mapping

from ..sheets import base as sheets
from . import payout_registrations_read

MAIN_LEDGER_ID = "1GE7PUq-UT6x2rBN-Q2ksogbWpgyuh2SaxJyG_uEK6PU"

QR_CODE_TAB = "Agroverse QR codes"
STRIPE_TAB = "Stripe Social Media Checkout ID"
CONTRIBUTORS_TAB = "Contributors Digital Signatures"

#: GAS ``DATA_START_ROW`` -- row 1 is the header.
DATA_START_ROW = 2

#: GAS ``Range.getValues()`` returns raw values, so every read mirrors that.
UNFORMATTED = "UNFORMATTED_VALUE"

QR_CODE_PARAM = "qr_code"
LIST_PARAM = "list"
LIST_ALL_PARAM = "list_all"
LIST_WITH_MEMBERS_PARAM = "list_with_members"
LOOKUP_PARAM = "lookup"
LIST_SOLD_PENDING_TREE_PARAM = "list_sold_pending_tree"
LIST_UNASSIGNED_STRIPE_SESSIONS_PARAM = "list_unassigned_stripe_sessions"
FOR_QR_CODE_PARAM = "for_qr_code"
LIST_CONTRIBUTOR_NAMES_PARAM = "list_contributor_names"
ACTION_PARAM = "action"

#: Statuses hidden from ``list`` / ``list_with_members`` (``list_all`` keeps them).
EXCLUDED_STATUSES = (
    "SOLD",
    "RESERVED",
    "ASSIGNED_TO_TREE",
    "TREE_PLANTING_FUNDS_TRANSFERRED",
)

# Column letters, matching the exact getRange() shapes in the script.
QR_FIRST_COL = "A"
QR_STATUS_LAST_COL = "D"  # getRange(_, 1, n, 4)   -> A..D
QR_MEMBER_LAST_COL = "U"  # getRange(_, 1, n, 21)  -> A..U
QR_SESSION_LAST_COL = "Z"  # getRange(_, 1, n, 26) -> A..Z (col Z, idx 25 = session)
STRIPE_FIRST_COL = "C"  # getRange(_, 3, n, 16)   -> C..R
STRIPE_LAST_COL = "R"


def _a1(tab: str, body: str) -> str:
    return f"'{tab}'!{body}"


def _s(value: Any) -> str:
    """GAS ``(value || '').toString()``: null, '' and numeric 0 all collapse to ''."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else ""
    if isinstance(value, (int, float)) and value == 0:
        return ""
    return str(value)


def _cell(row: list, index: int) -> str:
    """``row[index] || ''`` -- a ragged Sheets row must not raise IndexError."""
    if index < 0 or index >= len(row):
        return ""
    return _s(row[index])


def _is_truthy(raw: Any) -> bool:
    """Port of ``isTruthyQueryParam_`` (``true`` / ``1`` / ``yes``)."""
    if raw is True:
        return True
    if raw is None or raw == "":
        return False
    if isinstance(raw, (list, tuple)):
        raw = raw[0] if raw else ""
    return str(raw).lower().strip() in ("true", "1", "yes")


def _error_message(exc: Exception) -> str:
    text = str(exc).strip()
    return text if text else type(exc).__name__


def _read_qr_rows(last_col: str) -> list:
    return sheets.get_values(
        MAIN_LEDGER_ID,
        _a1(QR_CODE_TAB, f"{QR_FIRST_COL}{DATA_START_ROW}:{last_col}"),
        value_render_option=UNFORMATTED,
    )


def _read_stripe_rows() -> list:
    return sheets.get_values(
        MAIN_LEDGER_ID,
        _a1(STRIPE_TAB, f"{STRIPE_FIRST_COL}{DATA_START_ROW}:{STRIPE_LAST_COL}"),
        value_render_option=UNFORMATTED,
    )


def _no_data_error() -> dict:
    return {
        "status": "error",
        "message": f"No data found in sheet starting from row {DATA_START_ROW}",
    }


def list_contributor_names() -> dict:
    """``listContributorNamesForBatchQr_`` -- col A names with a non-empty col E pubkey."""
    rows = sheets.get_values(
        MAIN_LEDGER_ID,
        _a1(CONTRIBUTORS_TAB, "A2:E"),
        value_render_option=UNFORMATTED,
    )
    if not rows:
        return {"status": "success", "names": []}
    seen: dict = {}
    names: list = []
    for row in rows:
        name = _cell(row, 0).strip()
        pub = _cell(row, 4).strip()
        if not name or not pub:
            continue
        key = name.lower()
        if seen.get(key):
            continue
        seen[key] = True
        names.append(name)
    names.sort(key=lambda n: n.lower())
    return {"status": "success", "names": names}


def list_unassigned_stripe_sessions(for_qr_code: Any = None) -> dict:
    """``listUnassignedStripeSessions_`` -- sessions not yet linked to a QR code.

    A session counts as assigned when it appears in column Z of any ``Agroverse QR codes``
    row (primary) OR in column P of the Stripe sheet (legacy). ``for_qr_code`` also returns
    the session already linked to that QR, so the DApp can prefill it.
    """
    want_qr = _s(for_qr_code).strip()

    assigned: dict = {}
    for_qr_session = ""
    for row in _read_qr_rows(QR_SESSION_LAST_COL):
        sess = _cell(row, 25).strip()
        if sess:
            assigned[sess] = True
            if want_qr and _cell(row, 0).strip() == want_qr:
                for_qr_session = sess

    stripe_rows = _read_stripe_rows()
    if not stripe_rows:
        return {"status": "success", "items": []}

    seen: dict = {}
    items: list = []
    for row in reversed(stripe_rows):
        session = _cell(row, 0).strip()
        if not session:
            continue
        p_val = _cell(row, 13).strip()
        is_assigned = bool(assigned.get(session)) or bool(p_val)
        is_for_qr = want_qr != "" and (session == for_qr_session or p_val == want_qr)
        if is_assigned and not is_for_qr:
            continue
        if seen.get(session):
            continue
        seen[session] = True
        items.append(
            {
                "stripe_session_id": session,
                "shipping_provider": _cell(row, 10).strip(),
                "tracking_number": _cell(row, 11).strip(),
            }
        )
    return {"status": "success", "items": items}


def lookup_stripe_checkout_by_qr_code(qr_code: Any) -> dict:
    """``lookupStripeCheckoutByQrCode_`` -- session id / provider / tracking for a QR.

    Primary lookup goes through column Z (supports multi-item sessions); the fallback
    scans column P for sessions written before column Z existed. Both scan bottom-up.
    """
    empty = {"stripe_session_id": "", "tracking_number": "", "shipping_provider": ""}
    wanted = _s(qr_code).strip()
    if not wanted:
        return dict(empty)

    # GAS walks the rows top-down and breaks on the first match; the list form
    # is the same "first match wins" with no unreachable break edge.
    qr_rows = _read_qr_rows(QR_SESSION_LAST_COL)
    matched = [row for row in qr_rows if _cell(row, 0).strip() == wanted]
    session_id = _cell(matched[0], 25).strip() if matched else ""

    stripe_rows = _read_stripe_rows()
    if not stripe_rows:
        return dict(empty)

    if session_id:
        for row in reversed(stripe_rows):
            if _cell(row, 0).strip() == session_id:
                return {
                    "stripe_session_id": session_id,
                    "shipping_provider": _cell(row, 10).strip(),
                    "tracking_number": _cell(row, 11).strip(),
                }

    for row in reversed(stripe_rows):
        if _cell(row, 13).strip() == wanted:
            return {
                "stripe_session_id": _cell(row, 0).strip(),
                "shipping_provider": _cell(row, 10).strip(),
                "tracking_number": _cell(row, 11).strip(),
            }
    return dict(empty)


def list_all_qr_codes() -> dict:
    """``list_all=true`` -- every QR code in column A, SOLD included."""
    rows = _read_qr_rows(QR_FIRST_COL)
    if not rows:
        return _no_data_error()
    codes = [_cell(row, 0) for row in rows]
    return {"status": "success", "qr_codes": [c for c in codes if c]}


def list_available_qr_codes() -> dict:
    """``list=true`` -- column A codes whose column D status is not excluded."""
    rows = _read_qr_rows(QR_STATUS_LAST_COL)
    if not rows:
        return _no_data_error()
    codes = []
    for row in rows:
        status = _cell(row, 3).upper().strip()
        if status not in EXCLUDED_STATUSES:
            codes.append(_cell(row, 0))
    return {"status": "success", "qr_codes": codes}


def list_qr_codes_with_members() -> dict:
    """``list_with_members=true`` -- available codes with currency, ledger and manager."""
    rows = _read_qr_rows(QR_MEMBER_LAST_COL)
    if not rows:
        return _no_data_error()
    items = []
    for row in rows:
        status = _cell(row, 3).upper().strip()
        if status in EXCLUDED_STATUSES:
            continue
        items.append(
            {
                "qr_code": _cell(row, 0),
                "status": status,
                "currency": _cell(row, 8),
                "ledger_shortcut": _cell(row, 2),
                "contributor_name": _cell(row, 20),
            }
        )
    return {"status": "success", "items": items}


def lookup_qr_code(qr_code: Any) -> dict:
    """``lookup=true&qr_code=...`` -- one QR code's detail plus its Stripe fulfilment."""
    wanted = _s(qr_code)
    if not wanted:
        return {"status": "error", "message": "Missing required parameter: qr_code"}
    rows = _read_qr_rows(QR_MEMBER_LAST_COL)
    if not rows:
        return _no_data_error()
    for row in rows:
        if _cell(row, 0) == wanted:
            info = lookup_stripe_checkout_by_qr_code(wanted)
            return {
                "status": "success",
                "qr_code": wanted,
                "currency": _cell(row, 8),
                "ledger_shortcut": _cell(row, 2),
                "qr_status": _cell(row, 3),
                "email": _cell(row, 11),
                "manager_name": _cell(row, 20),
                "stripe_session_id": info["stripe_session_id"],
                "shipping_provider": info["shipping_provider"],
                "tracking_number": info["tracking_number"],
            }
    return {"status": "error", "message": f"QR code not found: {wanted}"}


def _run(fn, *args) -> dict:
    """Call a reader, turning a raised Sheets error into the script's error shape."""
    try:
        return fn(*args)
    except Exception as exc:  # noqa: BLE001 -- mirrors the script's catch-all
        return {"status": "error", "message": _error_message(exc)}


def handle_query(params: Mapping[str, Any] | None = None) -> dict:
    """Dispatch a GET query exactly as ``doGetWebLedger_`` does."""
    p = params or {}
    # doGet() routes `?action=` before doGetWebLedger_ (KAN-306 R4).
    action = str(p.get(ACTION_PARAM) or "").strip()
    if action in payout_registrations_read.ACTIONS:
        return payout_registrations_read.handle_action(action, p)
    if _is_truthy(p.get(LIST_CONTRIBUTOR_NAMES_PARAM)):
        return _run(list_contributor_names)
    if _is_truthy(p.get(LIST_UNASSIGNED_STRIPE_SESSIONS_PARAM)):
        return _run(list_unassigned_stripe_sessions, p.get(FOR_QR_CODE_PARAM))
    if p.get(LIST_ALL_PARAM) == "true":
        return _run(list_all_qr_codes)
    if p.get(LIST_PARAM) == "true":
        return _run(list_available_qr_codes)
    if p.get(LIST_WITH_MEMBERS_PARAM) == "true":
        return _run(list_qr_codes_with_members)
    if _is_truthy(p.get(LIST_SOLD_PENDING_TREE_PARAM)):
        return {
            "status": "error",
            "message": (
                "list_sold_pending_tree is governor-gated and not ported yet "
                "(KAN-306 R2): it carries owner emails."
            ),
        }
    if p.get(LOOKUP_PARAM) == "true":
        return _run(lookup_qr_code, p.get(QR_CODE_PARAM))
    return {
        "status": "error",
        "message": (
            "No supported read parameter supplied. The GAS write paths "
            "(qr_code+email_address update, subscribe) are not part of this GET port."
        ),
    }
