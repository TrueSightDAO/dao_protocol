#!/usr/bin/env python3
"""Dry-run the native [ASSET RECEIPT EVENT] port over recent audit rows.

Read-only evidence for dao_protocol PR #246 (KAN-305). For the last N rows of the
``Asset Receipts`` audit tab it re-derives the native plan from the Telegram Chat
Logs row that produced it and prints the plan side by side with what the Apps
Script cron actually recorded (currency, amount, fund handler, offchain row,
status).

Nothing is written: only ``sheets.get_values`` and ``build_plan`` are called.

    DAO_PROTOCOL_GOOGLE_CREDS_DIR=/home/ubuntu/.config/dao_protocol/google \\
        python3 scripts/dryrun_asset_receipt.py --limit 10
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

from truesight_dao_client.server.native import asset_receipt as ar  # noqa: E402


def _num(raw: object) -> str:
    """Normalise a Sheets numeric cell to a comparable string (5 vs 5.0 vs '5')."""
    text = str(raw if raw is not None else "").strip()
    try:
        return str(float(text))
    except (TypeError, ValueError):
        return text


def _chat_text_by_update_id() -> dict[str, str]:
    out: dict[str, str] = {}
    for i, row in enumerate(ar._chat_log_rows()):
        if not i:
            continue
        key = ar._cell(row, 0)
        if key:
            out[key] = ar._cell(row, 6)
    return out


def _audit_rows(limit: int) -> list[list]:
    rows = [r for r in ar._audit_rows()[1:] if ar._cell(r, 0)]
    return rows[-limit:]


def compare(row: list, text: str, rules: dict, now: str) -> dict:
    """Re-derive the plan for one audit row and list every disagreement."""
    event = ar.parse(text)
    plan = ar.build_plan(event, ar._cell(row, 0), now, rules=rules)
    diffs: list[str] = []
    if plan.currency != ar._cell(row, 2):
        diffs.append(f"currency {plan.currency!r} != audit {ar._cell(row, 2)!r}")
    if _num(plan.amount_raw) != _num(ar._cell(row, 3)):
        diffs.append(f"amount {plan.amount_raw!r} != audit {ar._cell(row, 3)!r}")
    if plan.fund_handler != ar._cell(row, 4):
        diffs.append(f"fund_handler {plan.fund_handler!r} != audit {ar._cell(row, 4)!r}")
    audit_status = ar._cell(row, 6)
    if audit_status and plan.outcome != audit_status.split(":")[0].strip():
        diffs.append(f"outcome {plan.outcome!r} != audit {audit_status!r}")
    return {
        "update_id": ar._cell(row, 0),
        "audit_status": audit_status,
        "outcome": plan.outcome,
        "currency": plan.currency,
        "amount": plan.amount_raw,
        "fund_handler": plan.fund_handler,
        "unit_cost": plan.unit_cost,
        "currency_rate_row": plan.currency_rate_row,
        "currency_fill_row": plan.currency_fill_row,
        "currency_fill_cells": {str(k): v for k, v in plan.currency_fill_cells.items()},
        "offchain_row": plan.offchain_row,
        "notes": plan.notes,
        "refused": plan.refused,
        "diffs": diffs,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=10, help="how many audit rows to replay")
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    args = parser.parse_args()

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    rules = ar.validation_rules()
    chat = _chat_text_by_update_id()
    rows = _audit_rows(args.limit)

    results = []
    for row in rows:
        update_id = ar._cell(row, 0)
        text = chat.get(update_id)
        if not text:
            results.append(
                {"update_id": update_id, "skipped": "no Telegram Chat Logs row", "diffs": []}
            )
            continue
        try:
            results.append(compare(row, text, rules, now))
        except Exception as exc:  # noqa: BLE001 - a dry run must never abort the batch
            results.append({"update_id": update_id, "error": repr(exc), "diffs": []})

    replayed = [r for r in results if "outcome" in r]
    matching = [r for r in replayed if not r["diffs"]]
    if args.json:
        print(json.dumps(results, indent=2, default=str))
    else:
        for r in results:
            if "outcome" not in r:
                print(f"- {r['update_id']}: {r.get('skipped') or r.get('error')}")
                continue
            flag = "MATCH" if not r["diffs"] else "DIFF"
            print(
                f"- {r['update_id']}: {flag}  outcome={r['outcome']}  "
                f"currency={r['currency']!r}  amount={r['amount']}  "
                f"handler={r['fund_handler']!r}  unit_cost={r['unit_cost']}"
            )
            print(
                f"    plan: rate_row={r['currency_rate_row']} "
                f"fill_row={r['currency_fill_row']} cells={r['currency_fill_cells']} "
                f"offchain_leg={len(r['offchain_row'] or [])} legs"
            )
            for diff in r["diffs"]:
                print(f"    DIFF: {diff}")
            for note in r["notes"]:
                print(f"    note: {note}")
        print(
            f"\n{len(matching)}/{len(replayed)} of the last {len(rows)} audit rows replay "
            f"identically under the native plan."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
