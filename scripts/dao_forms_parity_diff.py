#!/usr/bin/env python3
"""KAN-306 / R3 parity evidence: diff native ``/dao/dao-forms`` against live GAS.

R3 is a READ unit, so -- exactly like the R1 ``assetVerify`` diff -- its parity evidence is
a **response diff**: every query form the four ``*.html`` callers send, asked of the live
Apps Script and of Edgar, compared body against body.

Query forms covered (the whole surface of ``web_app.js`` ``doGet``):

    ?                          -> the "Please specify ?list=true ..." error
    ?recipients=true           -> Contributors contact info column A
    ?list=true                 -> managers, main tab first then external ledgers
    ?ledgers=true              -> Shipment Ledger Listing resolved ledger configs
    ?all_currencies=true       -> every currency with total_quantity > 0
    ?currency_fields=true      -> Currencies tab G/H/I
    ?manager=<key>             -> that manager's holdings (the key is url-encoded)
    ?manager=<key>&main_only=true  -> the same, external ledgers skipped
    ?list=0                    -> STILL a list: GAS tests the raw param for truthiness

Manager keys are discovered from the live ``?list`` reply rather than hardcoded, so the
success paths are exercised. ``?all_currencies`` is the form that proves the B1 fix: three
live ledgers (AGL1, AGL3, MAIN) have no ``Balance`` tab, which the Sheets API answers with
HTTP 400 ``Unable to parse range`` -- GAS skips and logs them, and so must Edgar.

Read-only on both sides: these are all GET forms, nothing writes.

No egress to ``script.google.com`` from the autopilot box (a bare curl gets ``code=000``),
so run this from a host that has it; ``--gas-only`` proves the upstream is reachable first.

Usage:
    python3 scripts/dao_forms_parity_diff.py --edgar-url http://127.0.0.1:8010
    python3 scripts/dao_forms_parity_diff.py --edgar-url ... --managers Gary%20Teh
    python3 scripts/dao_forms_parity_diff.py --edgar-url ... --json
    python3 scripts/dao_forms_parity_diff.py --list-forms

Exit codes: 0 every form matched, 1 at least one mismatch, 2 nothing could be compared.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.parse
import urllib.request

from truesight_dao_client.server.gas_upstreams import GAS_UPSTREAMS

GAS_URL = GAS_UPSTREAMS["daoForms"]
EDGAR_PATH = "/dao/dao-forms"
HTTP_TIMEOUT_SECONDS = 60
MANAGER_LIMIT = 2

#: Forms that need no discovery -- the full static surface of ``doGet``.
BASE_FORMS = [
    ("no params", {}),
    ("recipients=true", {"recipients": "true"}),
    ("list=true", {"list": "true"}),
    ("ledgers=true", {"ledgers": "true"}),
    ("all_currencies=true", {"all_currencies": "true"}),
    ("currency_fields=true", {"currency_fields": "true"}),
    ("list=0", {"list": "0"}),
]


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


def discover_managers(fetch_gas, limit: int = MANAGER_LIMIT) -> list:
    """Manager keys from the live ``?list`` reply -- ``{key, name}`` where key is encoded."""
    try:
        body = fetch_gas({"list": "true"})
    except Exception:  # noqa: BLE001 - no discovery just means fewer forms
        return []
    keys = []
    for entry in body.get("data", {}).get("managers", []) if isinstance(body, dict) else []:
        key = entry.get("key") if isinstance(entry, dict) else ""
        if key and key not in keys:
            keys.append(key)
        if len(keys) >= limit:
            break
    return keys


def build_forms(managers: list) -> list:
    """Every query form as ``(label, params)`` pairs."""
    forms = list(BASE_FORMS)
    for key in managers:
        short = urllib.parse.unquote(key)[:24]
        forms.append((f"manager={short}", {"manager": key}))
        forms.append((f"manager={short}&main_only=true", {"manager": key, "main_only": "true"}))
    return forms


def _difference(gas, edgar) -> str:
    if not isinstance(gas, dict) or not isinstance(edgar, dict):
        return f"GAS {gas!r} != Edgar {edgar!r}"
    parts = []
    for key in sorted(set(gas) | set(edgar)):
        if gas.get(key) != edgar.get(key):
            parts.append(f"{key}: GAS={gas.get(key)!r} Edgar={edgar.get(key)!r}")
    return "; ".join(parts) or "bodies differ"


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


def _brief(body) -> str:
    text = json.dumps(body, sort_keys=True)
    return text if len(text) <= 90 else text[:87] + "..."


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
                match="\u2705" if row["match"] else "\u274c",
                note=row["note"],
            )
        )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--edgar-url", default="http://127.0.0.1:8010")
    parser.add_argument("--gas-url", default=GAS_URL)
    parser.add_argument("--managers", default="", help="comma-separated keys, overrides discovery")
    parser.add_argument("--limit", type=int, default=MANAGER_LIMIT)
    parser.add_argument("--json", action="store_true", help="emit the rows as JSON")
    parser.add_argument("--gas-only", action="store_true", help="only prove GAS is reachable")
    parser.add_argument("--list-forms", action="store_true", help="print the forms and exit")
    parser.add_argument("--timeout", type=int, default=HTTP_TIMEOUT_SECONDS)
    return parser


def main(argv: list | None = None) -> int:
    args = build_parser().parse_args(argv)

    def fetch_gas(params):
        return fetch_json(args.gas_url, params, args.timeout)

    def fetch_edgar(params):
        return fetch_json(args.edgar_url.rstrip("/") + EDGAR_PATH, params, args.timeout)

    if args.gas_only:
        try:
            body = fetch_gas({"list": "true"})
        except Exception as exc:  # noqa: BLE001
            print(f"dao_forms_parity_diff: GAS unreachable: {exc}", file=sys.stderr)
            return 2
        print("GAS ok:", _brief(body))
        return 0

    if args.managers:
        managers = [key.strip() for key in args.managers.split(",") if key.strip()]
    else:
        managers = discover_managers(fetch_gas, args.limit)

    forms = build_forms(managers)
    if args.list_forms:
        for label, params in forms:
            print(f"{label}\t{json.dumps(params, sort_keys=True)}")
        return 0

    rows = compare(forms, fetch_gas, fetch_edgar)
    compared = [row for row in rows if row["gas"] is not None and row["edgar"] is not None]
    if args.json:
        print(json.dumps(rows, indent=2, sort_keys=True))
    else:
        print(render_table(rows))
    if not compared:
        print("dao_forms_parity_diff: nothing could be compared", file=sys.stderr)
        return 2
    matched = sum(1 for row in compared if row["match"])
    print(f"\n{matched}/{len(compared)} forms matched", file=sys.stderr)
    return 0 if matched == len(compared) else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
