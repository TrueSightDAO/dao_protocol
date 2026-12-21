#!/usr/bin/env python3
"""Dry-run the native [TREE PLANTING LINK EVENT] / [TREE PLANTING REJECT EVENT] port.

Read-only evidence for dao_protocol PR #232 (KAN-285, lane W5). For the most
recent rows of ``Telegram Chat Logs`` that carry a tree-planting marker, this
prints what the native port would do side by side with what the Apps Script
cron actually recorded in the ``Tree Planting Link`` tracking tab.

Nothing is written: only ``sheets.get_values`` and ``build_plan`` are called.

    DAO_PROTOCOL_GOOGLE_CREDS_DIR=/home/ubuntu/dao_protocol/config/google \
        python scripts/dryrun_tree_planting_link.py --limit 12
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from truesight_dao_client.server.native import tree_planting_link as tpl  # noqa: E402
from truesight_dao_client.server.sheets import base as sheets  # noqa: E402


def row_key(raw: object) -> str:
    """Normalise a tracking-tab ``Row Number`` cell to a comparable string.

    Sheets returns these as strings (``"16267"``) or floats (``16267.0``)
    depending on how the cell was written. Keying the GAS look-up on the raw
    value while looking it up with an int silently misses every row and reports
    a fake 0/N match, so both sides go through here.
    """
    text = str(raw).strip()
    try:
        return str(int(float(text)))
    except (TypeError, ValueError):
        return text


def gas_outcomes() -> dict[str, tuple[str, str]]:
    """Row number -> (outcome, reason) as the Apps Script cron recorded it."""
    track = sheets.get_values(tpl.OPS_SHEET_ID, f"{tpl._q(tpl.TRACKING_TAB)}!A:H") or []
    out: dict[str, tuple[str, str]] = {}
    for i, row in enumerate(track):
        if not i or not row:
            continue
        key = row_key(row[0] if len(row) else "")
        if key:
            out[key] = (tpl._cell(row, 4), tpl._cell(row, 5))
    return out


def candidates() -> list[tuple[int, str, str]]:
    """(chat-log row number, telegram update id, event text) for marker rows."""
    rows = sheets.get_values(tpl.OPS_SHEET_ID, f"{tpl._q(tpl.CHAT_LOGS_TAB)}!A:Z") or []
    out: list[tuple[int, str, str]] = []
    for i, row in enumerate(rows):
        if not i:
            continue
        text = ""
        for cell in row:
            value = str(cell)
            if tpl.LINK_TAG in value or tpl.REJECT_TAG in value:
                text = value
                break
        if text:
            out.append((i + 1, tpl._cell(row, 0).strip(), text))
    return out


def _norm(text: object) -> str:
    """Collapse whitespace so a description match survives newline/space drift."""
    return " ".join(str(text or "").split())


def _num(value: object) -> float:
    try:
        return round(float(str(value).strip()), 6)
    except (TypeError, ValueError):
        return 0.0


def _set(row: list, col: int, value: object) -> None:
    """Write a cell by index, growing the row when Sheets returned a short one."""
    while len(row) <= col:
        row.append("")
    row[col] = value


class AsOfBeforeLink:
    """Replay one event as the sheets looked BEFORE the cron linked it.

    The link destroys its own preconditions: it sets the QR status to
    ASSIGNED_TO_TREE and the SunMint submission status to LINKED, so a naive
    replay refuses every historical event ("QR status is ASSIGNED_TO_TREE") and
    proves nothing about the legs. For the duration of one ``build_plan`` this
    patches ``sheets.get_values`` and rewinds the cells the link wrote:

    * QR tab: status -> ``qr_status``, and tree-planting date / latitude /
      longitude / photo / linked plot id -> blank
    * SunMint tab: status -> NEW, linked QR, linked-at -> blank

    Read-only: only the in-memory copy returned to ``build_plan`` changes.
    """

    def __init__(
        self,
        qr_code: str,
        sunmint_message_id: str = "",
        sunmint_txid: str = "",
        qr_status: str = "SOLD",
        plot_id: str = "",
    ) -> None:
        self.qr_code = qr_code
        self.sunmint_message_id = sunmint_message_id
        self.sunmint_txid = sunmint_txid
        self.qr_status = qr_status
        self.plot_id = plot_id
        self.rewound: list[str] = []
        self._get: object = None

    def __enter__(self) -> "AsOfBeforeLink":
        self._get = sheets.get_values
        sheets.get_values = self._patched  # type: ignore[assignment]
        return self

    def __exit__(self, *exc: object) -> bool:
        sheets.get_values = self._get  # type: ignore[assignment]
        return False

    def _patched(self, spreadsheet_id: str, rng: str, *a: object, **kw: object) -> object:
        rows = self._get(spreadsheet_id, rng, *a, **kw)  # type: ignore[operator]
        if not rows:
            return rows
        if spreadsheet_id == tpl.MAIN_LEDGER_ID and tpl.QR_TAB in str(rng):
            return self._rewind_qr(rows)
        if spreadsheet_id == tpl.OPS_SHEET_ID and tpl.SUNMINT_TAB in str(rng):
            return self._rewind_sunmint(rows)
        return rows

    def _rewind_qr(self, rows: list) -> list:
        out = [list(r) for r in rows]
        for i, row in enumerate(out):
            if i and tpl._cell(row, tpl.QR_CODE_COL) == self.qr_code:
                for col in (
                    tpl.TREE_PLANTING_DATE_COL,
                    tpl.LATITUDE_COL,
                    tpl.LONGITUDE_COL,
                    tpl.PHOTO_COL,
                    tpl.LINKED_PLOT_ID_COL,
                ):
                    _set(row, col, "")
                _set(row, tpl.STATUS_COL_DEST, self.qr_status)
                self.rewound.append(f"qr row {i + 1} status -> {self.qr_status}")
                break
        return out

    def _rewind_sunmint(self, rows: list) -> list:
        out = [list(r) for r in rows]
        for i, row in enumerate(out):
            if not i:
                continue
            by_id = bool(self.sunmint_message_id) and (
                tpl._cell(row, tpl.SM_MESSAGE_ID_COL) == self.sunmint_message_id
                or tpl._cell(row, tpl.SM_UPDATE_ID_COL) == self.sunmint_message_id
            )
            by_txid = bool(self.sunmint_txid) and (
                tpl._cell(row, tpl.SM_TXID_COL) == self.sunmint_txid
            )
            if not (by_id or by_txid):
                continue
            _set(row, tpl.SM_STATUS_COL, "NEW")
            _set(row, tpl.SM_LINKED_QR_COL, "")
            _set(row, tpl.SM_LINKED_AT_COL, "")
            self.rewound.append(f"sunmint row {i + 1} status -> NEW")
        return out


def planned_leg_tuples(plan: "tpl.Plan") -> dict[str, list[tuple]]:
    """Planned legs as (contributor, amount, literal, tail-column) per target."""
    out: dict[str, list[tuple]] = {"main": [], "qr": []}
    for leg in plan.legs:
        tail = (
            ("N" if leg.kind == "inventory" else "")
            if leg.target == "main"
            else (leg.category or "Assets")
        )
        out[leg.target].append((leg.contributor, _num(leg.amount), leg.literal, tail))
    return out


def actual_leg_tuples(markers: list[str], qr_ledger_id: str) -> dict[str, list[tuple]]:
    """The rows the Apps Script cron actually appended for this event."""
    out: dict[str, list[tuple]] = {"main": [], "qr": []}
    specs = (
        ("main", tpl.MAIN_LEDGER_ID, tpl.OFFCHAIN_TAB, "A:G", 6),
        ("qr", qr_ledger_id, tpl.TRANSACTIONS_TAB, "A:F", 5),
    )
    for target, ss_id, tab, span, tail_col in specs:
        if not ss_id:
            continue
        rows = sheets.get_values(ss_id, f"{tpl._q(tab)}!{span}") or []
        for i, row in enumerate(rows):
            if not i:
                continue
            desc = _norm(tpl._cell(row, 1))
            if all(m in desc for m in markers):
                out[target].append(
                    (
                        tpl._cell(row, 2),
                        _num(tpl._cell(row, 3)),
                        tpl._cell(row, 4),
                        tpl._cell(row, tail_col),
                    )
                )
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--limit", type=int, default=12, help="how many recent marker rows")
    ap.add_argument("--json", default="", help="optional path to dump the table as JSON")
    ap.add_argument(
        "--as-of-before-link",
        action="store_true",
        help="replay LINKED events with the cells the link wrote rewound, and diff the "
        "planned legs against the ledger rows Apps Script actually appended",
    )
    ap.add_argument(
        "--qr-status",
        default="SOLD",
        help="pre-link QR status to assume with --as-of-before-link "
        "(SOLD or TREE_PLANTING_FUNDS_TRANSFERRED)",
    )
    args = ap.parse_args()

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    gas = gas_outcomes()
    rows = candidates()
    print(f"chat-log marker rows: {len(rows)} | tracking rows keyed: {len(gas)}")
    print("=" * 96)

    table: list[dict[str, object]] = []
    matches = 0
    leg_rows: list[dict[str, object]] = []
    for row_number, update_id, text in rows[-args.limit :]:
        event = tpl.parse(text)
        tag = "REJECT" if event.is_reject else "LINK"
        gas_outcome, gas_reason = gas.get(row_key(row_number), ("(no tracking row)", ""))
        rewind = AsOfBeforeLink(
            event.qr_code,
            sunmint_message_id=event.sunmint_message_id,
            sunmint_txid=event.sunmint_txid,
            qr_status=args.qr_status,
        )
        try:
            if args.as_of_before_link and gas_outcome.strip().upper() == "LINKED":
                with rewind:
                    plan = tpl.build_plan(event, now)
            else:
                plan = tpl.build_plan(event, now)
            plan.description = text
            outcome, reason = plan.outcome, plan.reason
            cells = len(plan.cells) + len(plan.sunmint_cells)
            legs = len(plan.legs)
        except Exception as exc:  # noqa: BLE001 - evidence script, must not stop the run
            outcome, reason, cells, legs = "EXCEPTION", f"{type(exc).__name__}: {exc}", 0, 0
            plan = None
        same = gas_outcome.strip().upper() == outcome.strip().upper()
        matches += int(same)
        table.append(
            {
                "row": row_number,
                "update_id": update_id,
                "tag": tag,
                "qr_code": event.qr_code,
                "gas_outcome": gas_outcome,
                "gas_reason": gas_reason,
                "native_outcome": outcome,
                "native_reason": reason,
                "cells": cells,
                "legs": legs,
                "match": same,
            }
        )
        print(f"row {row_number}  {update_id}  [{tag}]  qr={event.qr_code or '(none)'}")
        print(f"   GAS    : {gas_outcome!r} {gas_reason[:88]!r}")
        print(f"   native : {outcome!r} {reason[:88]!r}  cells={cells} legs={legs}")
        print(f"   -> {'MATCH' if same else 'DIFF'}")
        if args.as_of_before_link and gas_outcome.strip().upper() == "LINKED":
            markers = [
                m
                for m in (
                    f"- QR Code: {event.qr_code}",
                    f"- SunMint Submission Message ID: {event.sunmint_message_id}",
                )
                if m.split(": ", 1)[1].strip()
            ]
            planned = planned_leg_tuples(plan) if plan else {"main": [], "qr": []}
            actual = actual_leg_tuples(markers, (plan.qr_ledger_id if plan else "") or "")
            legs_same = all(
                sorted(planned[t], key=str) == sorted(actual[t], key=str) for t in ("main", "qr")
            )
            leg_rows.append(
                {
                    "qr_code": event.qr_code,
                    "sunmint_message_id": event.sunmint_message_id,
                    "gas_outcome": gas_outcome,
                    "native_outcome": outcome,
                    "planned": planned,
                    "actual": actual,
                    "legs_match": legs_same,
                    "rewound": list(rewind.rewound),
                }
            )
            print(f"   legs planned={planned['main']} {planned['qr']}")
            print(f"   legs actual ={actual['main']} {actual['qr']}")
            print(f"   -> LEGS {'MATCH' if legs_same else 'DIFF'}  rewound={rewind.rewound}")

    print("=" * 96)
    print(f"outcome matches: {matches} / {len(table)}")
    if leg_rows:
        ok = sum(1 for r in leg_rows if r["legs_match"])
        print(
            f"legs matches: {ok} / {len(leg_rows)}  (replayed as-of-before-link, qr_status={args.qr_status})"
        )
        print()
        print(
            "| QR Code | SunMint Msg ID | GAS | native (replayed) | planned legs | actual ledger rows | verdict |"
        )
        print("|---|---|---|---|---|---|---|")
        for r in leg_rows:
            planned = r["planned"]
            actual = r["actual"]
            print(
                "| {qr} | {mid} | {gas} | {nat} | {p} | {a} | {v} |".format(
                    qr=r["qr_code"],
                    mid=r["sunmint_message_id"] or "—",
                    gas=r["gas_outcome"],
                    nat=r["native_outcome"],
                    p=f"main {len(planned['main'])}, qr {len(planned['qr'])}",
                    a=f"main {len(actual['main'])}, qr {len(actual['qr'])}",
                    v="MATCH" if r["legs_match"] else "DIFF",
                )
            )
        if args.json:
            Path(args.json + ".legs").write_text(json.dumps(leg_rows, indent=1), encoding="utf-8")
            print(f"wrote {args.json}.legs")
    if args.json:
        Path(args.json).write_text(json.dumps(table, indent=1), encoding="utf-8")
        print(f"wrote {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
