"""Read-only adapter for the **Agroverse QR codes** tab (Main Ledger).

Returns QR code records filtered by manager, owner, SKU (Currency), and status.
Uses the QR-lookup service-account key (same as `qr_code_lookup.py`).

Columns are resolved from the header row BY LABEL, never by position. The tab has
grown from 22 to 31 columns; a hard-coded positional map silently rots and passes
tests while pointing at the wrong data (a positional `COL_OWNER = 19` was reading
`Product Image` at S instead of `Owner Email` at L, and the `A:V` read range could
not even see `Tree Guardian Name` at AD). Resolving by label fails closed instead.
"""

from __future__ import annotations

from ..config import get_settings
from . import base

SPREADSHEET_ID = "1GE7PUq-UT6x2rBN-Q2ksogbWpgyuh2SaxJyG_uEK6PU"
SHEET = "Agroverse QR codes"

# Read through AJ so `Tree Guardian Name` (AD) and `Tree Guardian Email` (AJ) are
# both reachable. The tab is 36 columns; a narrower range silently returns '' for
# the overflow fields instead of erroring.
READ_RANGE = "A:AJ"

# Canonical field -> accepted header labels (normalised: lower-cased, whitespace
# collapsed). Aliases cover the embedded newlines and casing drift in the live sheet.
LABEL_ALIASES: dict[str, tuple[str, ...]] = {
    "qr_code": ("qr_code",),
    "status": ("status",),
    "currency": ("currency",),
    "owner_email": ("owner email",),
    "manager_name": ("manager name",),
    "ledger_name": ("ledger name",),
    "price": ("price",),
    "farm": ("farm name",),
    "year": ("year",),
    "guardian_name": ("tree guardian name",),
    "guardian_email": ("tree guardian email",),
    "buyer_name": ("buyer name",),
    "linked_plot_id": ("linked plot id",),
    "tree_planted_plot_id": ("tree planted plot id",),
    "tree_planted_plot_name": ("tree planted plot name",),
    "tree_planted_farm_name": ("tree planted farm name",),
}

# Optional columns: the provenance/guardian fields added to the tab over time. An old
# sheet legitimately lacks them, and a missing one must read as '' (callers must not
# guess) rather than fail the whole query. NOTE: owner_email is NOT here -- a missing
# owner column is a security matter, because guessing it silently defeats an
# ownership check.
OPTIONAL = (
    "guardian_name",
    "guardian_email",
    "buyer_name",
    "linked_plot_id",
    "tree_planted_plot_id",
    "tree_planted_plot_name",
    "tree_planted_farm_name",
)

REQUIRED = tuple(f for f in LABEL_ALIASES if f not in OPTIONAL)


def _norm(label: object) -> str:
    return " ".join(str(label or "").replace("\n", " ").split()).lower()


def _opt(row: int, cols: dict[str, int], field: str) -> str:
    """Read an optional column, returning '' when the sheet lacks it."""
    return base.cell(row, cols[field]) if field in cols else ""


def resolve_columns(header_row: list) -> dict[str, int]:
    """Map canonical field -> 1-based column index using header labels.

    Raises ValueError when a required label is absent or ambiguous (two columns
    sharing one label) -- failing closed is the point of this function.
    """
    by_label: dict[str, list[int]] = {}
    for idx0, raw in enumerate(header_row):
        label = _norm(raw)
        if label:
            by_label.setdefault(label, []).append(idx0 + 1)

    resolved: dict[str, int] = {}
    errors: list[str] = []

    for field, aliases in LABEL_ALIASES.items():
        hits: list[int] = []
        for alias in aliases:
            found = by_label.get(alias, [])
            if len(found) > 1:
                errors.append(f"header {alias!r} is ambiguous (columns {found})")
            elif found:
                hits.append(found[0])

        if not hits:
            if field in REQUIRED:
                errors.append(f"required column {field!r} not found in header")
            continue
        resolved[field] = hits[0]

    if errors:
        raise ValueError("; ".join(errors))
    return resolved


def _key() -> str:
    return get_settings().google_sa_json_qr_lookup


def query(
    manager: str | None = None,
    owner: str | None = None,
    sku: str | None = None,
    status: str | None = None,
    limit: int = 100,
) -> list[dict]:
    """Return QR code records matching the given filters.

    All string filters are case-insensitive substring matches, except `status`
    which is an exact match (case-insensitive).
    """
    try:
        rows = base.get_values(
            SPREADSHEET_ID,
            f"{base.quoted_prefix(SHEET)}!{READ_RANGE}",
            key_path=_key(),
        )
    except Exception as exc:  # noqa: BLE001 - boundary: surface as structured error
        return [{"error": f"Failed to read sheet: {exc}"}]

    if not rows:
        return [{"error": "Failed to read sheet: no rows returned"}]

    header, data_rows = rows[0], rows[1:]

    try:
        cols = resolve_columns(header)
    except ValueError as exc:
        # Fail closed: report, never guess a column.
        return [{"error": f"Column resolution failed: {exc}"}]

    results: list[dict] = []

    manager_lower = manager.lower().strip() if manager else None
    owner_lower = owner.lower().strip() if owner else None
    sku_lower = sku.lower().strip() if sku else None
    status_lower = status.lower().strip() if status else None

    for offset, row in enumerate(data_rows):
        if not row:
            continue

        row_qr = base.cell(row, cols["qr_code"])
        if not row_qr:
            continue

        row_manager = base.cell(row, cols["manager_name"])
        row_owner = base.cell(row, cols["owner_email"])
        row_sku = base.cell(row, cols["currency"])
        row_status = base.cell(row, cols["status"])

        # Manager filter (substring, case-insensitive)
        if manager_lower and manager_lower not in row_manager.lower():
            continue

        # Owner filter (substring, case-insensitive)
        if owner_lower and owner_lower not in row_owner.lower():
            continue

        # SKU filter (substring, case-insensitive)
        if sku_lower and sku_lower not in row_sku.lower():
            continue

        # Status filter (exact match, case-insensitive)
        if status_lower and row_status.lower().strip() != status_lower:
            continue

        results.append(
            {
                "qr_code": row_qr,
                "sku": row_sku,
                "status": row_status,
                "manager": row_manager,
                "owner": row_owner,
                "price": base.cell(row, cols["price"]),
                "farm": base.cell(row, cols["farm"]),
                "year": base.cell(row, cols["year"]),
                "ledger_name": base.cell(row, cols["ledger_name"]),
                # '' when the column is absent from the sheet -- callers must not guess.
                # guardian_email is the value the ownership gate compares against
                # Owner Email (KAN-239); it must never be defaulted to the owner's own
                # address, or a forged row would pass the check.
                "guardian_name": _opt(row, cols, "guardian_name"),
                "guardian_email": _opt(row, cols, "guardian_email"),
                "buyer_name": _opt(row, cols, "buyer_name"),
                "linked_plot_id": _opt(row, cols, "linked_plot_id"),
                "tree_planted_plot_id": _opt(row, cols, "tree_planted_plot_id"),
                "tree_planted_plot_name": _opt(row, cols, "tree_planted_plot_name"),
                "tree_planted_farm_name": _opt(row, cols, "tree_planted_farm_name"),
                "source_sheet": SHEET,
                # Real sheet row (1-based, header is row 1) -- not the result ordinal,
                # which mislabels provenance as soon as any filter skips a row.
                "source_row": offset + 2,
            }
        )

        if len(results) >= limit:
            break

    return results


def qrs_for_guardian_email(email: str) -> list[str] | None:
    """QR codes whose ``Tree Guardian Email`` (AJ) equals ``email`` (KAN-299).

    Exact match after trim + lower-case, with NO Gmail dot/plus stripping -- the same
    comparison the My Trees ownership check uses. Substring matching (as in ``query``)
    would be wrong here: it would hand ``ann@x.com`` the trees of ``joann@x.com``.

    The guardian email never leaves this server (KAN-251): callers receive only QR
    code ids, and only for an address the caller has already proven they own.

    Returns ``None`` when the sheet cannot be read or the guardian column cannot be
    resolved, so the caller can degrade instead of reporting "no trees".
    """
    needle = (email or "").strip().lower()
    if not needle:
        return []
    try:
        rows = base.get_values(
            SPREADSHEET_ID,
            f"{base.quoted_prefix(SHEET)}!{READ_RANGE}",
            key_path=_key(),
        )
    except Exception:  # noqa: BLE001 - boundary: caller degrades gracefully
        return None
    if not rows:
        return None
    try:
        cols = resolve_columns(rows[0])
    except ValueError:
        return None
    if "guardian_email" not in cols:
        return None
    found: list[str] = []
    for row in rows[1:]:
        qr = base.cell(row, cols["qr_code"]) if row else ""
        if qr and base.cell(row, cols["guardian_email"]).strip().lower() == needle:
            found.append(qr)
    return found
