#!/usr/bin/env python3
"""KAN-306 / R1 parity evidence: diff native ``/dao/asset-verify`` against live GAS.

R1 is a READ unit, so it needs no shadow log -- its parity evidence is a **response diff**:
every query form the DApp can send, asked of the live Apps Script and of Edgar, compared.

Query forms covered (the whole surface of ``web_app.js`` GET):

    ?                                   -> {"error": "Signature parameter missing"}
    ?signature=<unknown>                -> {"error": "No matching signature found in either sheet"}
    ?signature=<real>                   -> {"contributor_name": ...}
    ?signature=<real>&full=1            -> STILL not full (GAS compares ``=== 'true'``)
    ?signature=<real>&full=true         -> the full block

Real signatures are discovered from the two sheets GAS reads (contact column R, then
digital-signatures column E) so the diff exercises the success paths, not just the errors.

Read-only on the ledger *except* for GAS's own quirk: a digital-signatures match stamps
column C of that row, on both sides. The script therefore refuses to use a
digital-signatures-only signature unless ``--allow-stamping`` is passed.

Usage:
    python3 scripts/asset_verify_parity_diff.py --edgar-url http://127.0.0.1:8010
    python3 scripts/asset_verify_parity_diff.py --edgar-url ... --signatures a,b --json
    python3 scripts/asset_verify_parity_diff.py --list-forms

Exit codes: 0 every form matched, 1 at least one mismatch, 2 nothing could be compared.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.parse
import urllib.request

from truesight_dao_client.server.gas_upstreams import GAS_UPSTREAMS
from truesight_dao_client.server.native.asset_verify import (
    CONTACT_SIGNATURE_COL,
    MAIN_LEDGER_ID,
    SIG_SIGNATURE_COL,
    SIG_STATUS_COL,
)
from truesight_dao_client.server.sheets import base as sheets

GAS_URL = GAS_UPSTREAMS["assetVerify"]
EDGAR_PATH = "/dao/asset-verify"
CONTACT_TAB = "Contributors contact information"
SIGNATURES_TAB = "Contributors Digital Signatures"
HTTP_TIMEOUT_SECONDS = 60
UNKNOWN_SIGNATURE = "not-a-real-signature-0000"


def discover_signatures(limit: int = 2) -> list:
    """Real signatures, contact-sheet matches first (they do not stamp a row)."""
    found = []
    contact = sheets.get_values(MAIN_LEDGER_ID, f"'{CONTACT_TAB}'!A2:R")
    for row in contact:
        sig = row[CONTACT_SIGNATURE_COL] if len(row) > CONTACT_SIGNATURE_COL else ""
        if sig and sig not in found:
            found.append(sig)
        if len(found) >= limit:
            return found
    active = sheets.get_values(MAIN_LEDGER_ID, f"'{SIGNATURES_TAB}'!A2:E")
    for row in active:
        status = row[SIG_STATUS_COL] if len(row) > SIG_STATUS_COL else ""
        sig = row[SIG_SIGNATURE_COL] if len(row) > SIG_SIGNATURE_COL else ""
        if status == "ACTIVE" and sig and sig not in found:
            found.append(sig)
        if len(found) >= limit:
            break
    return found


def build_forms(signatures: list) -> list:
    """Every query form, as (label, params) pairs."""
    forms = [
        ("no params", {}),
        ("unknown signature", {"signature": UNKNOWN_SIGNATURE}),
    ]
    for sig in signatures:
        short = sig[:12] + "..."
        forms.append((f"signature={short}", {"signature": sig}))
        forms.append((f"signature={short}&full=1", {"signature": sig, "full": "1"}))
        forms.append((f"signature={short}&full=true", {"signature": sig, "full": "true"}))
    return forms


def normalize(value):
    """Make a JSON body comparable: floats to 5dp, keys in a stable order."""
    if isinstance(value, dict):
        return {key: normalize(value[key]) for key in sorted(value)}
    if isinstance(value, list):
        return [normalize(item) for item in value]
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return round(float(value), 5)
    return value


def fetch_json(base_url: str, params: dict, timeout: int = HTTP_TIMEOUT_SECONDS):
    """GET ``base_url`` + params and return the parsed body (raises on any failure)."""
    query = urllib.parse.urlencode(params)
    url = f"{base_url}?{query}" if query else base_url
    with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310
        return json.loads(response.read().decode("utf-8", "replace"))


def compare(forms: list, fetch_gas, fetch_edgar) -> list:
    """One row per form: both bodies, whether they match, and the difference."""
    rows = []
    for label, params in forms:
        row = {"form": label, "gas": None, "edgar": None, "match": False, "note": ""}
        try:
            row["gas"] = normalize(fetch_gas(params))
        except Exception as exc:  # noqa: BLE001 - a fetch failure IS a finding
            row["note"] = f"GAS fetch failed: {exc}"
        try:
            row["edgar"] = normalize(fetch_edgar(params))
        except Exception as exc:  # noqa: BLE001
            row["note"] = (row["note"] + "; " if row["note"] else "") + (
                f"Edgar fetch failed: {exc}"
            )
        if row["gas"] is not None and row["edgar"] is not None:
            row["match"] = row["gas"] == row["edgar"]
            if not row["match"]:
                row["note"] = _difference(row["gas"], row["edgar"])
        rows.append(row)
    return rows


def _difference(gas, edgar) -> str:
    if not isinstance(gas, dict) or not isinstance(edgar, dict):
        return f"GAS {gas!r} != Edgar {edgar!r}"
    parts = []
    for key in sorted(set(gas) | set(edgar)):
        if gas.get(key) != edgar.get(key):
            parts.append(f"{key}: GAS={gas.get(key)!r} Edgar={edgar.get(key)!r}")
    return "; ".join(parts) or "bodies differ"


def render_table(rows: list) -> str:
    """A markdown pipe table -- paste it straight into the PR body."""
    lines = [
        "| query form | GAS | Edgar | match | note |",
        "|---|---|---|---|---|",
    ]
    for row in rows:
        lines.append(
            "| `{form}` | `{gas}` | `{edgar}` | {match} | {note} |".format(
                form=row["form"],
                gas=_brief(row["gas"]),
                edgar=_brief(row["edgar"]),
                match="✅" if row["match"] else "❌",
                note=row["note"],
            )
        )
    return "\n".join(lines)


def _brief(body) -> str:
    text = json.dumps(body, sort_keys=True)
    return text if len(text) <= 90 else text[:87] + "..."


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--edgar-url", default="http://127.0.0.1:8010")
    parser.add_argument("--gas-url", default=GAS_URL)
    parser.add_argument("--signatures", default="", help="comma-separated, overrides discovery")
    parser.add_argument("--limit", type=int, default=2, help="how many signatures to discover")
    parser.add_argument("--json", action="store_true", help="emit the rows as JSON")
    parser.add_argument(
        "--allow-stamping",
        action="store_true",
        help="let a digital-signatures-only signature be used (both sides stamp column C)",
    )
    parser.add_argument("--list-forms", action="store_true", help="print the forms and exit")
    parser.add_argument("--timeout", type=int, default=HTTP_TIMEOUT_SECONDS)
    return parser


def signature_plan(signatures: list, allow_stamping: bool) -> list:
    """``discover_signatures`` can return a digital-signatures-only match.

    Both sides stamp column C on that path, so the forms that would use such a signature are
    dropped unless the operator explicitly opts in.
    """
    if allow_stamping or not signatures:
        return signatures
    contact = sheets.get_values(MAIN_LEDGER_ID, f"'{CONTACT_TAB}'!A2:R")
    safe = {
        row[CONTACT_SIGNATURE_COL]
        for row in contact
        if len(row) > CONTACT_SIGNATURE_COL and row[CONTACT_SIGNATURE_COL]
    }
    kept = [sig for sig in signatures if sig in safe]
    if not kept:
        print(
            "no contact-sheet signature available; refusing to stamp a digital-signatures "
            "row without --allow-stamping",
            file=sys.stderr,
        )
    return kept


def main(argv: list | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.signatures:
        signatures = [s for s in args.signatures.split(",") if s]
    else:
        signatures = discover_signatures(limit=args.limit)
    signatures = signature_plan(signatures, allow_stamping=args.allow_stamping)
    forms = build_forms(signatures)
    if args.list_forms:
        for label, params in forms:
            print(label, urllib.parse.urlencode(params) or "(none)")
        return 0
    rows = compare(
        forms,
        fetch_gas=lambda params: fetch_json(args.gas_url, params, args.timeout),
        fetch_edgar=lambda params: fetch_json(
            args.edgar_url.rstrip("/") + EDGAR_PATH, params, args.timeout
        ),
    )
    print(json.dumps(rows, indent=2, sort_keys=True) if args.json else render_table(rows))
    compared = [r for r in rows if r["gas"] is not None and r["edgar"] is not None]
    if not compared:
        print("nothing could be compared", file=sys.stderr)
        return 2
    mismatches = [r for r in rows if not r["match"]]
    return 1 if mismatches else 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
