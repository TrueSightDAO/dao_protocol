"""Service-account Google Sheets v4 client + small read/update helpers.

Supports **multiple** service-account keys (different Edgar sheets use different keys — e.g. the
QR-code tabs use `cypher_defense_gdrive_key.json` / `agroverse_qr_code_gdrive_key.json` while the
tracking/telegram tabs use `edgar_dapp_listener_key.json`). Pass `key_path=` to pick the key;
default is `google_sa_json`. The key directory is resolved per-host by `config.py`
(`google_creds_dir` / `GOOGLE_CREDS_DIR` → built-in dirs → legacy Edgar box), so the same
filenames work on the Edgar box, the autopilot EC2, or the dao_protocol host. Sheet access is
best-effort at the call sites.
"""

from __future__ import annotations

import functools
import re
import threading

from ..config import get_settings

_SCOPES = ("https://www.googleapis.com/auth/spreadsheets",)
_lock = threading.Lock()


@functools.lru_cache(maxsize=None)
def _service_for(key_path: str):
    from google.oauth2 import service_account
    from googleapiclient.discovery import build

    creds = service_account.Credentials.from_service_account_file(key_path, scopes=_SCOPES)
    return build("sheets", "v4", credentials=creds, cache_discovery=False)


def sheets_service(key_path: str | None = None):
    """Cached Sheets v4 service for `key_path` (default = `google_sa_json`). Lazy google imports."""
    return _service_for(key_path or get_settings().google_sa_json)


def quoted_prefix(sheet_name: str) -> str:
    return "'" + sheet_name.replace("'", "''") + "'"


# A value that is unambiguously a number (int/float, optional sign, optional decimals).
_NUMERIC_RE = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$")


def coerce_numeric(value):
    """Return `value` as an int/float when it is a numeric *string*, else unchanged.

    Guards the derived `sum(D)` views on the ledger: those formulas silently DROP
    text-typed cells, so a signed row whose quantity lands as text (`"2"`) vanishes
    from the aggregate (real incident 2026-10-15, Unit D thermic-box reclass). The
    Sheets API *usually* coerces under USER_ENTERED, but an ad-hoc RAW append (gspread
    default) stores the text and the sum ignores it — so we coerce on the way in,
    independent of the caller's valueInputOption.
    """
    if isinstance(value, str):
        stripped = value.strip()
        if _NUMERIC_RE.match(stripped):
            try:
                return int(stripped) if stripped.lstrip("+-").isdigit() else float(stripped)
            except ValueError:
                return value
    return value


def coerce_row_numeric(row_values: list) -> list:
    """Map `coerce_numeric` over a row before append."""
    return [coerce_numeric(v) for v in row_values]


def get_values(
    spreadsheet_id: str,
    a1_range: str,
    key_path: str | None = None,
    value_render_option: str | None = None,
) -> list[list]:
    """Read an A1 range.

    ``value_render_option`` is opt-in and defaults to None (= the Sheets API default,
    FORMATTED_VALUE, i.e. the cell's *displayed* text). Pass ``"UNFORMATTED_VALUE"`` when the
    caller is mirroring Apps Script ``Range.getValue()``, which returns the raw value: a cell
    formatted to 2dp reads '1040396.36' formatted but 1040396.3553 unformatted.
    """
    request = {"spreadsheetId": spreadsheet_id, "range": a1_range}
    if value_render_option is not None:
        request["valueRenderOption"] = value_render_option
    resp = sheets_service(key_path).spreadsheets().values().get(**request).execute()
    return resp.get("values", [])


def batch_get(
    spreadsheet_id: str, ranges: list[str], key_path: str | None = None
) -> list[list[list]]:
    resp = (
        sheets_service(key_path)
        .spreadsheets()
        .values()
        .batchGet(spreadsheetId=spreadsheet_id, ranges=ranges)
        .execute()
    )
    return [vr.get("values", []) for vr in resp.get("valueRanges", [])]


def batch_update(spreadsheet_id: str, data: list[dict], key_path: str | None = None) -> dict:
    """`data` = [{"range": "...", "values": [[...]]}, …]. USER_ENTERED, like the Rails port."""
    body = {"valueInputOption": "USER_ENTERED", "data": data}
    return (
        sheets_service(key_path)
        .spreadsheets()
        .values()
        .batchUpdate(spreadsheetId=spreadsheet_id, body=body)
        .execute()
    )


def update_cell(spreadsheet_id: str, a1_range: str, value, key_path: str | None = None) -> dict:
    return (
        sheets_service(key_path)
        .spreadsheets()
        .values()
        .update(
            spreadsheetId=spreadsheet_id,
            range=a1_range,
            valueInputOption="USER_ENTERED",
            body={"values": [[value]]},
        )
        .execute()
    )


# "'Tab'!A:F", "Tab!A2:N", "'Tab'!A1:A" -> tab, first column, last column.
_APPEND_RANGE_RE = re.compile(r"^(?P<tab>.+)!(?P<c1>[A-Z]+)\d*:(?P<c2>[A-Z]+)\d*$")


def anchored_append_range(spreadsheet_id: str, a1_range: str, key_path: str | None = None) -> str:
    """Pin a ``values.append`` range to the first empty row after the tab's last row.

    ``values.append`` does NOT append after the sheet's last row: it searches the given
    range for a "table" and writes after THAT table. On a ledger tab with gaps or
    partial rows the first table can end mid-sheet, and INSERT_ROWS then shoves every
    row below it down. Reproduced 2026-12-21 on a copy of AGL13 ``Transactions``
    (last row 240): ``append('Transactions!A:F')`` landed at row 119.

    Anchoring at ``{c1}{last+1}:{c2}{last+1}`` makes the search start on an empty row,
    so the row lands right after the last one. If another writer fills that row between
    our read and the append, INSERT_ROWS inserts above it (it moves down one, nothing
    is overwritten). OVERWRITE was tested and does overwrite in that race, so it is not
    used. ``last`` is the last non-empty cell of the range's first column.
    Ranges that do not look like ``Tab!X:Y`` are returned unchanged.
    """
    match = _APPEND_RANGE_RE.match(a1_range or "")
    if not match:
        return a1_range
    tab, first_col, last_col = match.group("tab"), match.group("c1"), match.group("c2")
    column = get_values(spreadsheet_id, f"{tab}!{first_col}:{first_col}", key_path=key_path)
    row = len(column) + 1
    return f"{tab}!{first_col}{row}:{last_col}{row}"


def append_row(
    spreadsheet_id: str, a1_range: str, row_values: list, key_path: str | None = None
) -> dict:
    """Append one row after the tab's last row (`values.append`, USER_ENTERED, INSERT_ROWS).

    The range is pinned by `anchored_append_range` first: a bare `Tab!A:F` can land
    mid-sheet.

    Numeric strings are coerced to numbers first (`coerce_row_numeric`) so a quantity
    can never land as text and be dropped by a derived `sum()` view.
    """
    return (
        sheets_service(key_path)
        .spreadsheets()
        .values()
        .append(
            spreadsheetId=spreadsheet_id,
            range=anchored_append_range(spreadsheet_id, a1_range, key_path=key_path),
            valueInputOption="USER_ENTERED",
            insertDataOption="INSERT_ROWS",
            body={"values": [coerce_row_numeric(row_values)]},
        )
        .execute()
    )


def update_cell_raw(spreadsheet_id: str, a1_range: str, value, key_path: str | None = None) -> dict:
    """Write one cell as LITERAL TEXT (`valueInputOption=RAW`).

    The Sheets API equivalent of Apps Script ``setNumberFormat('@')``: an audit cell
    holding '7290,7291,7292' written USER_ENTERED is parsed as one large number.
    """
    return (
        sheets_service(key_path)
        .spreadsheets()
        .values()
        .update(
            spreadsheetId=spreadsheet_id,
            range=a1_range,
            valueInputOption="RAW",
            body={"values": [[value]]},
        )
        .execute()
    )


def append_rows(
    spreadsheet_id: str, a1_range: str, rows: list[list], key_path: str | None = None
) -> dict:
    """Append several rows in ONE `values.append` call (anchored, USER_ENTERED, INSERT_ROWS).

    One call means the rows land contiguously and together -- a multi-leg booking can
    never be left half-written by a failure between legs. Numeric strings are coerced as
    in :func:`append_row`. Read the landed rows back with :func:`appended_rows`.
    """
    return (
        sheets_service(key_path)
        .spreadsheets()
        .values()
        .append(
            spreadsheetId=spreadsheet_id,
            range=anchored_append_range(spreadsheet_id, a1_range, key_path=key_path),
            valueInputOption="USER_ENTERED",
            insertDataOption="INSERT_ROWS",
            body={"values": [coerce_row_numeric(r) for r in rows]},
        )
        .execute()
    )


_UPDATED_RANGE_RE = re.compile(r"![A-Z]+(?P<r1>\d+)(?::[A-Z]+(?P<r2>\d+))?$")


def appended_rows(response: dict) -> list[int]:
    """1-based row numbers a `values.append` response says it wrote (`updates.updatedRange`).

    Exact even when another writer appends at the same moment -- unlike re-reading the
    tab's height afterwards. Empty when the response carries no range.
    """
    rng = ((response or {}).get("updates") or {}).get("updatedRange") or ""
    match = _UPDATED_RANGE_RE.search(rng)
    if not match:
        return []
    first = int(match.group("r1"))
    last = int(match.group("r2") or first)
    return list(range(first, last + 1))


def append_row_raw(
    spreadsheet_id: str, a1_range: str, row_values: list, key_path: str | None = None
) -> dict:
    """Append one row WITHOUT numeric coercion — for genuinely-textual ledgers only.

    Prefer `append_row`; use this only when a numeric-looking string must stay text.
    """
    return (
        sheets_service(key_path)
        .spreadsheets()
        .values()
        .append(
            spreadsheetId=spreadsheet_id,
            range=anchored_append_range(spreadsheet_id, a1_range, key_path=key_path),
            valueInputOption="USER_ENTERED",
            insertDataOption="INSERT_ROWS",
            body={"values": [row_values]},
        )
        .execute()
    )


def find_row_by_col_a(
    spreadsheet_id: str, sheet_name: str, value: str, key_path: str | None = None
) -> int | None:
    """1-based row whose column A equals `value` (header is row 1), or None."""
    value = (value or "").strip()
    if not value:
        return None
    rows = get_values(spreadsheet_id, f"{quoted_prefix(sheet_name)}!A2:A", key_path=key_path)
    for i, row in enumerate(rows):
        if row and str(row[0]).strip() == value:
            return i + 2
    return None


def cell(row: list, one_based_idx: int) -> str:
    """Column value (1-based) from a row list, '' if short (Sheets omits trailing blanks)."""
    return str(row[one_based_idx - 1]) if len(row) >= one_based_idx else ""


def to_int(s) -> int:
    try:
        return int(str(s).strip() or 0)
    except (TypeError, ValueError):
        return 0


def column_data_validation(
    spreadsheet_id: str, tab: str, col_index: int, key_path: str | None = None
) -> dict | None:
    """The data-validation rule on one column of a tab, or ``None`` when it has none.

    Data validation is stored PER CELL, so this reads the column with ``includeGridData``
    and returns the first ``dataValidation`` block it finds (a governor applies the rule to
    the whole column, so the blocks are uniform). ``strict`` is the difference that matters:
    ``strict`` means Sheets REJECTS a value outside the list, unset means it only WARNS and
    stores the value anyway.
    """
    letter = ""
    n = col_index + 1
    while n:
        n, rem = divmod(n - 1, 26)
        letter = chr(ord("A") + rem) + letter
    resp = (
        sheets_service(key_path)
        .spreadsheets()
        .get(
            spreadsheetId=spreadsheet_id,
            ranges=[f"{quoted_prefix(tab)}!{letter}:{letter}"],
            includeGridData=True,
            fields="sheets(data(rowData(values(dataValidation))))",
        )
        .execute()
    )
    for sheet in resp.get("sheets", []):
        for data in sheet.get("data", []):
            for row in data.get("rowData", []):
                for cell in row.get("values", []):
                    dv = cell.get("dataValidation")
                    if dv:
                        return dv
    return None


def sheet_id(spreadsheet_id: str, sheet_name: str, key_path: str | None = None) -> int:
    """Numeric `sheetId` (gid) of `sheet_name`, from the spreadsheet metadata."""
    meta = (
        sheets_service(key_path)
        .spreadsheets()
        .get(spreadsheetId=spreadsheet_id, fields="sheets(properties(sheetId,title))")
        .execute()
    )
    for sheet in meta.get("sheets") or []:
        props = sheet.get("properties") or {}
        if str(props.get("title") or "") == sheet_name:
            return int(props.get("sheetId", 0))
    raise KeyError(f"no sheet named {sheet_name!r} in {spreadsheet_id}")


def sort_range(
    spreadsheet_id: str,
    sheet_name: str,
    end_row_index: int,
    end_column_index: int,
    start_row_index: int = 1,
    column_index: int = 0,
    ascending: bool = True,
    key_path: str | None = None,
) -> dict:
    """Sort a block IN PLACE with the Sheets grid `sortRange` request.

    `sortRange` moves the CELLS, so a `=...` formula inside the block keeps pointing
    at its own neighbours -- which is exactly what Apps Script's `range.sort(1)` does.
    A `values.batchUpdate` cannot do that: it reads back rendered values and writes
    them with USER_ENTERED, freezing every formula it touches into a number (the
    Currencies tab carries 53 of them in col B). Indexes are 0-based with the `end_*`
    bound exclusive -- the Sheets grid convention, NOT A1.
    """
    request = {
        "sortRange": {
            "range": {
                "sheetId": sheet_id(spreadsheet_id, sheet_name, key_path=key_path),
                "startRowIndex": start_row_index,
                "endRowIndex": end_row_index,
                "startColumnIndex": 0,
                "endColumnIndex": end_column_index,
            },
            "sortSpecs": [
                {
                    "dimensionIndex": column_index,
                    "sortOrder": "ASCENDING" if ascending else "DESCENDING",
                }
            ],
        }
    }
    return (
        sheets_service(key_path)
        .spreadsheets()
        .batchUpdate(spreadsheetId=spreadsheet_id, body={"requests": [request]})
        .execute()
    )


def _grid_to_a1(title: str, grid: dict) -> str:
    """A1 range for a Sheets API GridRange (0-based, end-exclusive indexes)."""

    def col(i: int) -> str:
        letters = ""
        i += 1
        while i:
            i, rem = divmod(i - 1, 26)
            letters = chr(65 + rem) + letters
        return letters

    start_row = int(grid.get("startRowIndex") or 0) + 1
    end_row = int(grid.get("endRowIndex") or start_row)
    start_col = col(int(grid.get("startColumnIndex") or 0))
    end_col = col(int(grid.get("endColumnIndex") or 1) - 1)
    return f"{quoted_prefix(title)}!{start_col}{start_row}:{end_col}{end_row}"


def data_validations(
    spreadsheet_id: str, sheet_name: str, a1_suffix: str = "A1:F2", key_path: str | None = None
) -> dict[int, dict]:
    """1-based column index -> the data-validation rule on that column ({} = none).

    ``spreadsheets.get`` with grid data is the only way to see a column's data
    validation: ``values.get`` never returns it. Both the current
    ``dataValidationRule`` and the older ``dataValidation`` key are read, and the
    first row that carries a rule for a column wins (row 1 is the header, row 2 the
    first data row). A tab whose values a strict rule forbids will make the Sheets
    API reject a USER_ENTERED write, which is why callers want to know first.
    """
    resp = (
        sheets_service(key_path)
        .spreadsheets()
        .get(
            spreadsheetId=spreadsheet_id,
            ranges=[f"{quoted_prefix(sheet_name)}!{a1_suffix}"],
            includeGridData=True,
            fields=(
                "sheets.data.rowData.values.dataValidation,"
                "sheets.data.rowData.values.dataValidationRule"
            ),
        )
        .execute()
    )
    rules: dict[int, dict] = {}
    for grid in resp.get("sheets", []):
        for data in grid.get("data", []):
            for row in data.get("rowData", []):
                for index, cell in enumerate(row.get("values", []), start=1):
                    rule = cell.get("dataValidationRule") or cell.get("dataValidation")
                    if rule and index not in rules:
                        rules[index] = rule
    return rules


def named_range_values(spreadsheet_id: str, name: str, key_path: str | None = None) -> list[str]:
    """The values inside the named range ``name`` (flattened), [] when it is absent.

    A ONE_OF_RANGE data validation stores the range's NAME, not its values, so the
    allowed list can only be read by resolving the named range to an A1 range first.
    """
    wanted = (name or "").lstrip("=").strip().strip("'")
    resp = (
        sheets_service(key_path)
        .spreadsheets()
        .get(spreadsheetId=spreadsheet_id, fields="namedRanges,sheets.properties")
        .execute()
    )
    for named in resp.get("namedRanges", []):
        if (named.get("name") or "").strip() != wanted:
            continue
        grid = named.get("range") or {}
        title = ""
        for sheet in resp.get("sheets", []):
            props = sheet.get("properties") or {}
            if props.get("sheetId") == grid.get("sheetId"):
                title = props.get("title") or ""
        if not title:
            return []
        rows = get_values(spreadsheet_id, _grid_to_a1(title, grid), key_path=key_path)
        return [str(v).strip() for row in rows for v in row if str(v).strip()]
    return []
