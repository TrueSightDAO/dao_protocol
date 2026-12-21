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


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--limit", type=int, default=12, help="how many recent marker rows")
    ap.add_argument("--json", default="", help="optional path to dump the table as JSON")
    args = ap.parse_args()

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    gas = gas_outcomes()
    rows = candidates()
    print(f"chat-log marker rows: {len(rows)} | tracking rows keyed: {len(gas)}")
    print("=" * 96)

    table: list[dict[str, object]] = []
    matches = 0
    for row_number, update_id, text in rows[-args.limit :]:
        event = tpl.parse(text)
        tag = "REJECT" if event.is_reject else "LINK"
        try:
            plan = tpl.build_plan(event, now)
            outcome, reason = plan.outcome, plan.reason
            cells = len(plan.cells) + len(plan.sunmint_cells)
            legs = len(plan.legs)
        except Exception as exc:  # noqa: BLE001 - evidence script, must not stop the run
            outcome, reason, cells, legs = "EXCEPTION", f"{type(exc).__name__}: {exc}", 0, 0
        gas_outcome, gas_reason = gas.get(row_key(row_number), ("(no tracking row)", ""))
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

    print("=" * 96)
    print(f"outcome matches: {matches} / {len(table)}")
    if args.json:
        Path(args.json).write_text(json.dumps(table, indent=1), encoding="utf-8")
        print(f"wrote {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
