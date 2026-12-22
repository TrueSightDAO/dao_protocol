#!/usr/bin/env python3
"""[KAN-304] Dry-run the native [CURRENCY CONVERSION EVENT] against what GAS actually wrote.

Content-only matching is not evidence. This script takes rows the Apps Script cron ALREADY
resolved (``Currency Conversion`` tab, Status=PROCESSED with recorded Ledger Lines), then:

1. re-runs the REAL native write path -- ``claim()`` then ``handle()`` -- against an
   in-memory fake sheet seeded with that row's real state, capturing every row the module
   would append;
2. diffs each captured leg, field by field, against the row GAS actually appended at the
   line number recorded in the Ledger Lines cell (``CurrencyConversion.js:510-516``);
3. prints one line per case and exits non-zero on any divergence.

So the claim marker, the status flip, the two append legs, the numeric typing and the
order of the pair are all exercised -- and scored against production, not a fixture.

Usage:
    python3 scripts/dryrun_currency_conversion.py                # live, 10 cases
    python3 scripts/dryrun_currency_conversion.py --limit 50
    python3 scripts/dryrun_currency_conversion.py --offline      # built-in sample, no creds
"""

from __future__ import annotations

import argparse
import re
import sys

from truesight_dao_client.server.native import currency_conversion as cc
from truesight_dao_client.server.native.base import IntakeMeta, NativeContext

_A1 = re.compile(r"^([A-Z]+)(\d+)?(?::([A-Z]+)(\d+)?)?$")


def _ci(letters: str) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + (ord(ch) - 64)
    return n


class RecordingSheets:
    """Fake that mirrors the real Sheets API (whitelisted tabs, STRING cells) and records."""

    def __init__(self, tabs: dict):
        self.tabs = {k: [list(r) for r in v] for k, v in tabs.items()}
        self.appends: list[tuple] = []
        self.raws: list[tuple] = []

    def _rows(self, spreadsheet_id: str, rng: str):
        tab, _, a1 = rng.partition("!")
        key = (spreadsheet_id, tab.strip("'"))
        if key not in self.tabs:
            raise KeyError(f"{key} is not a whitelisted tab")
        return self.tabs[key], a1

    def get_values(self, spreadsheet_id: str, rng: str):
        rows, a1 = self._rows(spreadsheet_id, rng)
        m = _A1.match(a1)
        c1 = _ci(m.group(1))
        r1 = int(m.group(2) or 1)
        c2 = _ci(m.group(3)) if m.group(3) else c1
        r2 = int(m.group(4)) if m.group(4) else len(rows)
        width = c2 - c1 + 1
        out = []
        for row in rows[r1 - 1 : r2]:
            cells = [str(c) for c in row[c1 - 1 : c2]]
            cells += [""] * (width - len(cells))
            out.append(cells)
        return out

    def append_row_raw(self, spreadsheet_id: str, rng: str, values: list):
        rows, _ = self._rows(spreadsheet_id, rng)
        self.appends.append((spreadsheet_id, rng, list(values)))
        rows.append(list(values))

    def batch_update(self, spreadsheet_id: str, data: list):
        for item in data:
            rows, a1 = self._rows(spreadsheet_id, item["range"])
            m = _A1.match(a1)
            c1, r1 = _ci(m.group(1)), int(m.group(2) or 1)
            for d_row, vals in enumerate(item["values"]):
                r = r1 + d_row
                while len(rows) < r:
                    rows.append([])
                row = rows[r - 1]
                for d_col, v in enumerate(vals):
                    c = c1 + d_col
                    while len(row) < c:
                        row.append("")
                    row[c - 1] = v

    def update_cell_raw(self, spreadsheet_id: str, a1_range: str, value, key_path=None):
        self.raws.append((spreadsheet_id, a1_range, value))
        self.batch_update(spreadsheet_id, [{"range": a1_range, "values": [[value]]}])


def _intake_header() -> list:
    return [
        "Telegram Update ID",
        "Telegram Message ID",
        "Currency Conversion Log Message",
        "Reporter Name",
        "Warehouse Manager",
        "Ledger Name",
        "Ledger URL",
        "Source Currency",
        "Source Amount",
        "Target Currency",
        "Target Amount",
        "Conversion Date",
        "Description",
        "Status",
        "Ledger Lines Number",
    ]


# The write path now reads the target column's OWN data-validation rule (Envoy review B1),
# so the fake has to answer that read with the REAL rules and carry the allowlist tabs
# those ranges point at -- otherwise every leg is checked against an empty list.
_LIVE_RULES: dict = {}
_LIVE_TABS: dict = {}


def _fake_validation(spreadsheet_id, tab, col_index, key_path=None):
    return _LIVE_RULES.get((spreadsheet_id, tab, col_index))


def _rule(source: str, strict: bool = False) -> dict:
    rule = {"condition": {"type": "ONE_OF_RANGE", "values": [{"userEnteredValue": source}]}}
    if strict:
        rule["strict"] = True
    return rule


def seed_offline() -> None:
    """The Main Ledger's real offchain rules, as measured 2026-12-21 (non-strict)."""
    _LIVE_RULES.clear()
    _LIVE_TABS.clear()
    _LIVE_RULES[(cc.MAIN_LEDGER_ID, cc.OFFCHAIN_TAB, 2)] = _rule(
        "='Contributors contact information'!$A$4:$A$1218"
    )
    _LIVE_RULES[(cc.MAIN_LEDGER_ID, cc.OFFCHAIN_TAB, 4)] = _rule("=Currencies!$A$2:$A$1006")
    _LIVE_TABS[(cc.MAIN_LEDGER_ID, "Currencies")] = [["Currency"], ["USD"], ["BRL"]]
    _LIVE_TABS[(cc.MAIN_LEDGER_ID, "Contributors contact information")] = [
        ["Name"],
        [""],
        [""],
        ["Gary Teh"],
    ]


def seed_from_live() -> None:
    """Read the offchain tab's real rules and the allowlist tabs they point at."""
    seed_offline()  # the allowlist rows are then overwritten with the live ones
    for col in range(6):
        _LIVE_RULES[(cc.MAIN_LEDGER_ID, cc.OFFCHAIN_TAB, col)] = cc.sheets.column_data_validation(
            cc.MAIN_LEDGER_ID, cc.OFFCHAIN_TAB, col
        )
    for tab in ("Currencies", "Contributors contact information"):
        _LIVE_TABS[(cc.MAIN_LEDGER_ID, tab)] = cc.sheets.get_values(
            cc.MAIN_LEDGER_ID, f"'{tab}'!A:A"
        )


def _swap(fake: RecordingSheets):
    """Point the module's sheet layer at the fake; returns the previous bindings."""
    saved = (
        cc.sheets.get_values,
        cc.sheets.append_row_raw,
        cc.sheets.batch_update,
        cc.sheets.update_cell_raw,
        cc.sheets.column_data_validation,
    )
    cc.sheets.get_values = fake.get_values
    cc.sheets.append_row_raw = fake.append_row_raw
    cc.sheets.batch_update = fake.batch_update
    cc.sheets.update_cell_raw = fake.update_cell_raw
    cc.sheets.column_data_validation = _fake_validation
    return saved


def _restore(saved) -> None:
    (
        cc.sheets.get_values,
        cc.sheets.append_row_raw,
        cc.sheets.batch_update,
        cc.sheets.update_cell_raw,
        cc.sheets.column_data_validation,
    ) = saved


def exercise(case: dict) -> tuple[list, list]:
    """Run the real write path for one case; return (planned legs, GAS legs)."""
    update_id, message_id, text = case["update_id"], case["message_id"], case["text"]
    gas_rows = case["gas_rows"]  # the rows GAS actually appended, from Ledger Lines
    seed = [_intake_header()]
    # Start from what the row looked like BEFORE the cron touched it: status 'NEW'.
    seed.append(
        [
            update_id,
            message_id,
            text,
            "",
            cc.parse(text).warehouse_manager,
            cc.parse(text).ledger_name,
            cc.parse(text).ledger_url,
            cc.parse(text).source_currency,
            cc.parse(text).source_amount,
            cc.parse(text).target_currency,
            cc.parse(text).target_amount,
            cc.parse(text).conversion_date,
            cc.parse(text).description,
            cc.STATUS_NEW,
            "",
        ]
    )
    offchain = [["Date", "Description", "Fund Handler", "Amount", "Inventory Type"]]
    # The tab is rewound to its pre-append height, so the appended rows land exactly where
    # GAS's did (line numbers from the Ledger Lines cell) and can be compared positionally.
    tabs = {
        (cc.OPS_SHEET_ID, cc.INTAKE_TAB): seed,
        (cc.OPS_SHEET_ID, cc.CHAT_LOGS_TAB): [["update_id", "", "", "message_id"]],
        (cc.MAIN_LEDGER_ID, cc.OFFCHAIN_TAB): offchain,
    }
    tabs.update(_LIVE_TABS)  # the allowlist tabs the validation ranges point at
    fake = RecordingSheets(tabs)
    saved = _swap(fake)
    try:
        meta = IntakeMeta(text=text, update_id=update_id, message_id=message_id)
        cc.claim(meta)
        cc.handle(NativeContext(text=text, flow=cc.FLOW, mode="on", dry_run=False, intake=meta))
        planned = [v for (_, rng, v) in fake.appends if cc.OFFCHAIN_TAB in rng]
        status = fake.tabs[(cc.OPS_SHEET_ID, cc.INTAKE_TAB)][1][cc.CC_STATUS_COL]
    finally:
        _restore(saved)
    if str(status) != cc.STATUS_PROCESSED:
        return planned, gas_rows + [[f"!! intake status {status!r} != PROCESSED"]]
    return planned, gas_rows


def compare_case(case: dict) -> tuple[bool, str]:
    planned, gas_rows = exercise(case)
    if not planned:
        return False, "no legs appended (the write path produced nothing)"
    if len(planned) != len(gas_rows):
        return False, f"leg count {len(planned)} vs gas {len(gas_rows)}"
    diffs = []
    for i, (want, got) in enumerate(zip(planned, gas_rows)):
        diffs += [f"leg{i + 1} {d}" for d in cc.compare_leg(want, got)]
    return (not diffs), ("; ".join(diffs) if diffs else "match")


def live_cases(limit: int) -> list:
    rows = cc.sheets.get_values(cc.OPS_SHEET_ID, f"'{cc.INTAKE_TAB}'!A:O") or []
    out = []
    for i, row in enumerate(rows):
        if not i or len(row) <= cc.CC_LEDGER_LINES_COL:
            continue
        if str(row[cc.CC_STATUS_COL]).strip() != cc.STATUS_PROCESSED:
            continue
        # Locate the rows GAS wrote the way GAS itself does -- by this event's Request
        # Transaction ID in the Description column (CurrencyConversion.js:149-164). The
        # Ledger Lines cell cannot be trusted here: on rows written before GAS's
        # setNumberFormat('@') fix the pair is NUMBER-collapsed ('3291,3292' -> 32913292),
        # and splitting that back is a guess.
        req_id = cc.extract_request_transaction_id(str(row[cc.CC_LOG_MESSAGE_COL]))
        lines = []
        if req_id:
            hits = cc.find_existing_ledger_lines(cc.MAIN_LEDGER_ID, cc.OFFCHAIN_TAB, req_id)
            lines = [n for n in hits.split(",") if n.strip().isdigit()]
        if not lines:
            continue
        # Read the row GAS wrote by its EXPLICIT row number. values.get trims trailing
        # empty rows, so a list index is not a sheet row -- indexing a whole-tab read
        # silently compares against the wrong event.
        gas_rows = []
        for ln in lines:
            n = int(ln)
            got = cc.sheets.get_values(cc.MAIN_LEDGER_ID, f"'{cc.OFFCHAIN_TAB}'!A{n}:F{n}") or []
            gas_rows.append(got[0] if got else [])
        out.append(
            {
                "row": i + 1,
                "update_id": str(row[cc.CC_UPDATE_ID_COL]).strip(),
                "message_id": str(row[cc.CC_MESSAGE_ID_COL]).strip(),
                "text": str(row[cc.CC_LOG_MESSAGE_COL]),
                "gas_rows": gas_rows,
            }
        )
        if len(out) >= limit:
            break
    return out


SAMPLE_TEXT = """[CURRENCY CONVERSION EVENT]
- Ledger: offchain
- Ledger URL: 
- Warehouse Manager: Gary Teh
- Source Currency: USD
- Source Amount: 100.00
- Target Currency: BRL
- Target Amount: 520.00
- Implied Rate: 5.2
- Conversion Date: 20261221
- Description: USD to BRL conversion
- Attached Filename: receipt.pdf
- Destination Currency Conversion File Location: https://example.com/r.pdf
My Digital Signature: AQID-sample
Request Transaction ID: 0xabc123
"""


def offline_cases() -> list:
    text = SAMPLE_TEXT
    msg = "USD to BRL conversion"
    return [
        {
            "row": 0,
            "update_id": "910001",
            "message_id": "4242",
            "text": text,
            "gas_rows": [
                ["20261221", msg, "Gary Teh", "-100", "USD"],
                ["20261221", msg, "Gary Teh", "520", "BRL"],
            ],
        }
    ]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=10)
    ap.add_argument("--offline", action="store_true", help="use the built-in sample case")
    args = ap.parse_args()

    if args.offline:
        seed_offline()
        cases = offline_cases()
    else:
        try:
            seed_from_live()
            cases = live_cases(args.limit)
        except Exception as exc:  # noqa: BLE001 - report, never traceback at the operator
            print(f"could not read the ledgers ({exc}); re-run with --offline", file=sys.stderr)
            return 2
    if not cases:
        print("no PROCESSED currency-conversion rows with Ledger Lines found", file=sys.stderr)
        return 2

    print("| intake row | telegram update | verdict | detail |")
    print("| --- | --- | --- | --- |")
    bad = 0
    for case in cases:
        try:
            ok, detail = compare_case(case)
        except Exception as exc:  # noqa: BLE001
            ok, detail = False, f"raised: {type(exc).__name__}: {exc}"
        bad += 0 if ok else 1
        print(f"| {case['row']} | {case['update_id']} | {'PASS' if ok else 'FAIL'} | {detail} |")
    print(f"\n{len(cases) - bad}/{len(cases)} cases match what Apps Script wrote")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
