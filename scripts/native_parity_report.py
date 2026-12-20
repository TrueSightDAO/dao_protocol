#!/usr/bin/env python3
"""Gate B evidence: diff a native flow's shadow plans against what Apps Script wrote.

Reads the JSONL shadow log written by :mod:`truesight_dao_client.server.native.shadow`
and, for one flow, compares each shadowed plan with the row Apps Script actually
appended for that submission (via the flow's registered reader). The match rate
this prints is the evidence a flow needs before anyone flips it to ``on``.

Read-only: this script never writes to a sheet.

Usage:
    python3 scripts/native_parity_report.py --flow sales
    python3 scripts/native_parity_report.py --flow sales --since 2026-12-01
    python3 scripts/native_parity_report.py --flow sales --log /tmp/native_shadow.jsonl
    python3 scripts/native_parity_report.py --flow sales --min-events 25

Exit codes: 0 clean, 1 not clean, 2 the log could not be read.

``--min-events`` (default 1) is the evidence floor: a clean verdict needs at
least that many MATCHED events. Without it an empty log -- or one where every
entry was skipped as unparifiable -- would report CLEAN on zero evidence.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from truesight_dao_client.server.native import parity
from truesight_dao_client.server.native.shadow import shadow_log_path


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--flow", required=True, help="flow name, e.g. sales")
    parser.add_argument("--log", default=None, help="shadow log path (default: the host path)")
    parser.add_argument("--since", default=None, help="ISO date/datetime lower bound")
    parser.add_argument(
        "--min-events",
        type=int,
        default=1,
        help="how many matched events a CLEAN verdict needs (default: 1)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        since = parity.parse_since(args.since)
    except ValueError as exc:
        print(f"native_parity_report: {exc}", file=sys.stderr)
        return 2
    path = Path(args.log) if args.log else shadow_log_path()
    if not path.exists():
        print(f"native_parity_report: no shadow log at {path}", file=sys.stderr)
        return 2
    entries = parity.load_entries(path, flow=args.flow, since=since)
    report = parity.compare(args.flow, entries, min_events=args.min_events)
    print(parity.render(report))
    return 0 if report.clean else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
