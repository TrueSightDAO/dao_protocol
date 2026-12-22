#!/usr/bin/env python3
"""KAN-306 / R4 parity evidence: diff native payout-registration reads against live GAS.

Every query form ``report_payout_event.html`` (and the review page) sends to the
``payoutRegistrations`` Apps Script deployment, asked of the live script and of Edgar's
``/dao/qr-code-lookup``, compared body against body:

    ?action=getTreeRecipientMap
    ?action=getPendingPayoutRegistrations             (status defaults to ALL)
    ?action=getPendingPayoutRegistrations&status=ALL
    ?action=getPendingPayoutRegistrations&status=ACTIVE
    ?action=getPendingPayoutRegistrations&status=superseded   (case-insensitive filter)

The bodies carry pk_hashes and masked PIX keys, so this script NEVER prints them: the
report is the form, both statuses and counts, whether the bodies match, and -- on a
mismatch -- only the positions of the first differing items.

Read-only on both sides. Exit codes: 0 every form matched, 1 a mismatch, 2 nothing compared.

Usage:
    python3 scripts/payout_registrations_parity_diff.py --edgar-url http://127.0.0.1:8010
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.parse
import urllib.request

GAS_URL = (
    "https://script.google.com/macros/s/"
    "AKfycbxQDdGnwS7G6iJhNj9japW-9sFA7EUvrnznmJCu44S5ZHqOoIks2be4FXbIVpuaOHVW/exec"
)
EDGAR_PATH = "/dao/qr-code-lookup"
HTTP_TIMEOUT_SECONDS = 90

FORMS = [
    ("getTreeRecipientMap", {"action": "getTreeRecipientMap"}),
    ("getPendingPayoutRegistrations", {"action": "getPendingPayoutRegistrations"}),
    ("status=ALL", {"action": "getPendingPayoutRegistrations", "status": "ALL"}),
    ("status=ACTIVE", {"action": "getPendingPayoutRegistrations", "status": "ACTIVE"}),
    ("status=superseded", {"action": "getPendingPayoutRegistrations", "status": "superseded"}),
]


def fetch_json(base_url: str, params: dict, timeout: int = HTTP_TIMEOUT_SECONDS):
    url = f"{base_url}?{urllib.parse.urlencode(params)}"
    with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310
        return json.loads(response.read().decode("utf-8", "replace"))


def _summary(body) -> str:
    """Status and count only -- never an item."""
    if not isinstance(body, dict):
        return type(body).__name__
    data = body.get("data")
    count = data.get("count") if isinstance(data, dict) else None
    return f"{body.get('status')}/{count}"


def _items(body) -> list:
    data = body.get("data") if isinstance(body, dict) else None
    items = data.get("items") if isinstance(data, dict) else None
    return items if isinstance(items, list) else []


def _difference(gas, edgar) -> str:
    a, b = _items(gas), _items(edgar)
    bad = [i for i in range(max(len(a), len(b))) if a[i : i + 1] != b[i : i + 1]]
    if not bad:
        return "envelope differs (status/message/count)"
    return f"{len(bad)} item(s) differ, first at index {bad[:5]}"


def compare(fetch_gas, fetch_edgar) -> list:
    rows = []
    for label, params in FORMS:
        row = {"form": label, "gas": "", "edgar": "", "match": False, "note": "", "ok": True}
        gas = edgar = None
        try:
            gas = fetch_gas(params)
            row["gas"] = _summary(gas)
        except Exception as exc:  # noqa: BLE001 - a fetch failure IS a finding
            row["note"], row["ok"] = f"GAS fetch failed: {type(exc).__name__}", False
        try:
            edgar = fetch_edgar(params)
            row["edgar"] = _summary(edgar)
        except Exception as exc:  # noqa: BLE001
            row["note"] = (row["note"] + "; " if row["note"] else "") + (
                f"Edgar fetch failed: {type(exc).__name__}"
            )
            row["ok"] = False
        if row["ok"]:
            row["match"] = gas == edgar
            if not row["match"]:
                row["note"] = _difference(gas, edgar)
        rows.append(row)
    return rows


def render_table(rows: list) -> str:
    lines = ["| query form | GAS | Edgar | match | note |", "|---|---|---|---|---|"]
    for row in rows:
        mark = "✅" if row["match"] else "❌"
        lines.append(
            f"| `{row['form']}` | {row['gas']} | {row['edgar']} | {mark} | {row['note']} |"
        )
    return "\n".join(lines)


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--edgar-url", default="http://127.0.0.1:8010")
    parser.add_argument("--gas-url", default=GAS_URL)
    parser.add_argument("--timeout", type=int, default=HTTP_TIMEOUT_SECONDS)
    args = parser.parse_args(argv)

    rows = compare(
        lambda p: fetch_json(args.gas_url, p, args.timeout),
        lambda p: fetch_json(args.edgar_url.rstrip("/") + EDGAR_PATH, p, args.timeout),
    )
    print(render_table(rows))
    compared = [row for row in rows if row["ok"]]
    if not compared:
        print("payout_registrations_parity_diff: nothing could be compared", file=sys.stderr)
        return 2
    matched = sum(1 for row in compared if row["match"])
    print(f"\n{matched}/{len(compared)} forms matched", file=sys.stderr)
    return 0 if matched == len(compared) else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
