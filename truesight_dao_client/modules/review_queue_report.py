"""Produce a proposed-decisions report for the contribution review queue.

Phase 2 / PR1 of ``SOPHIA_CONTRIBUTION_SCORING_PLAN.md``. This module is
**read-only**: it pages ``GET /dao/review_queue``, applies the plan's §5 review
policy to every row, and writes a ``{row, contributor, provisioned, decision,
reason}`` table for the governor to review at GATE-1. It never submits a
``[CONTRIBUTION REVIEW EVENT]`` and never issues TDG.

Policy mapping (§5), applied in this order per row:

===========================  ==========================================
explicit duplicate/test/spam  Reject  (one-line reason)
provisioned amount == 0       Skip    (transfer ignores 0 anyway)
contributor resolved == TRUE  Approve at Grok's provisioned amount
unresolved, unique match      Approve with the resolved roster name
unresolved, no unique match   Skip + flag for a human (never guess)
amount anomalous vs contributor norm  Skip + flag (never silently adjust)
===========================  ==========================================

"Never re-score" is enforced structurally: ``tdgs`` is copied from
``tdgs_provisioned`` and is never computed.
"""

from __future__ import annotations

import argparse
import csv
import json
import statistics
import sys
import urllib.parse
import urllib.request

DEFAULT_EDGAR_BASE = "https://edgar.truesight.me"
REVIEW_QUEUE_ENDPOINT = "/dao/review_queue"

APPROVE = "Approve"
REJECT = "Reject"
SKIP = "Skip"

#: Marker substrings that make a row an obvious non-contribution (§5 row 4).
OBVIOUS_REJECT_MARKERS = (
    "[test]",
    "[TEST]",
    "test event",
    "duplicate submission",
    "ignore this",
)

#: A provisioned amount this many times the contributor's median is flagged,
#: never adjusted. 8x is deliberately loose: the goal is to catch decimals in
#: the wrong place, not to second-guess Grok.
ANOMALY_FACTOR = 8.0


def normalize_name(raw: str) -> str:
    """Strip a trailing ``<email>`` and collapse whitespace (no fuzzy logic)."""
    text = (raw or "").strip()
    if "<" in text and text.endswith(">"):
        text = text[: text.index("<")]
    return " ".join(text.split())


def fetch_review_queue(
    base_url: str = DEFAULT_EDGAR_BASE,
    limit: int = 100,
    timeout: float = 60.0,
) -> list[dict]:
    """Page the whole review queue using the ``after_filename`` cursor."""
    items: list[dict] = []
    after: str | None = None
    while True:
        query = {"limit": str(limit)}
        if after:
            query["after_filename"] = after
        url = f"{base_url}{REVIEW_QUEUE_ENDPOINT}?{urllib.parse.urlencode(query)}"
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            page = json.loads(resp.read().decode("utf-8"))
        items.extend(page.get("items", []))
        after = page.get("next_filename")
        if not page.get("has_more") or not after:
            return items


def provisioned(item: dict) -> float:
    try:
        return float(item.get("tdgs_provisioned") or 0)
    except (TypeError, ValueError):
        return 0.0


def build_roster(items: list[dict]) -> set[str]:
    """Roster names evidenced by rows that already resolved (Col I ``TRUE``)."""
    return {
        normalize_name(item.get("contributor_name", ""))
        for item in items
        if str(item.get("found_in_contributors")).strip().upper() == "TRUE"
        and normalize_name(item.get("contributor_name", ""))
    }


def resolve_contributor(item: dict, roster: set[str]) -> str | None:
    """Map an unresolved row name onto exactly one roster name, else ``None``."""
    candidate = normalize_name(item.get("contributor_name", ""))
    if not candidate:
        return None
    wanted = candidate.casefold()
    matches = {name for name in roster if name.casefold() == wanted}
    return matches.pop() if len(matches) == 1 else None


def flag_reason(item: dict, contributor_median: float | None) -> str | None:
    """Return a reason to Skip+flag, or ``None`` when the amount looks sane."""
    amount = provisioned(item)
    if (
        contributor_median
        and contributor_median > 0
        and amount > ANOMALY_FACTOR * contributor_median
    ):
        return (
            f"provisioned {amount:g} is >{ANOMALY_FACTOR:g}x this contributor's "
            f"median {contributor_median:g} — flagged, not adjusted"
        )
    return None


def obvious_reject_reason(item: dict) -> str | None:
    """Return a one-line reason when the row is an obvious non-contribution."""
    haystack = " ".join(
        str(item.get(key) or "")
        for key in ("contribution_description", "contribution_type", "project_name")
    ).casefold()
    for marker in OBVIOUS_REJECT_MARKERS:
        if marker.casefold() in haystack:
            return f"obvious test/duplicate/spam marker in row ({marker!r})"
    return None


def decide(
    item: dict, roster: set[str], contributor_median: float | None = None
) -> dict:
    """Apply §5 to one queue row and return the proposed decision."""
    amount = provisioned(item)
    resolved = str(item.get("found_in_contributors")).strip().upper() == "TRUE"
    row = {
        "scoring_hash_key": item.get("scoring_hash_key"),
        "scored_chatlogs_row": item.get("scored_chatlogs_row"),
        "row_contributor_name": item.get("contributor_name"),
        "found_in_contributors": item.get("found_in_contributors"),
        "provisioned": amount,
    }

    reject_reason = obvious_reject_reason(item)
    if reject_reason:
        return {
            **row,
            "decision": REJECT,
            "tdgs": 0.0,
            "contributor": None,
            "reason": reject_reason,
        }

    if amount <= 0:
        return {
            **row,
            "decision": SKIP,
            "tdgs": 0.0,
            "contributor": None,
            "reason": "provisioned amount is 0 — nothing to transfer",
        }

    flag = flag_reason(item, contributor_median)
    if flag:
        return {
            **row,
            "decision": SKIP,
            "tdgs": 0.0,
            "contributor": None,
            "reason": f"NEEDS HUMAN: {flag}",
        }

    if resolved:
        return {
            **row,
            "decision": APPROVE,
            "tdgs": amount,
            "contributor": normalize_name(item.get("contributor_name", "")),
            "reason": "resolved by the queue (Col I TRUE); approving Grok's amount",
        }

    unique = resolve_contributor(item, roster)
    if unique:
        return {
            **row,
            "decision": APPROVE,
            "tdgs": amount,
            "contributor": unique,
            "reason": f"unresolved in queue; mapped to exactly one roster name "
            f"{unique!r} (Edgar re-validates)",
        }

    return {
        **row,
        "decision": SKIP,
        "tdgs": 0.0,
        "contributor": None,
        "reason": "NEEDS HUMAN: contributor unresolved and no confident single "
        "roster match — never guess a name",
    }


def contributors_medians(decisions: list[dict]) -> dict[str, float]:
    """Median provisioned amount per *resolved* contributor name."""
    buckets: dict[str, list[float]] = {}
    for decision in decisions:
        if decision["decision"] == SKIP and decision["provisioned"] <= 0:
            continue
        name = decision["contributor"] or normalize_name(
            decision["row_contributor_name"] or ""
        )
        if name:
            buckets.setdefault(name, []).append(decision["provisioned"])
    return {
        name: statistics.median(values) for name, values in buckets.items() if values
    }


def build_decisions(items: list[dict]) -> list[dict]:
    """Decide every row, then re-run the anomaly check with per-contributor medians."""
    roster = build_roster(items)
    first_pass = [decide(item, roster) for item in items]
    medians = contributors_medians(first_pass)
    final: list[dict] = []
    for item in items:
        name = normalize_name(item.get("contributor_name", ""))
        final.append(decide(item, roster, medians.get(name)))
    return final


def summarize(decisions: list[dict]) -> dict:
    approved = [d for d in decisions if d["decision"] == APPROVE]
    skipped = [d for d in decisions if d["decision"] == SKIP]
    rejected = [d for d in decisions if d["decision"] == REJECT]
    return {
        "total_rows": len(decisions),
        "approve_count": len(approved),
        "reject_count": len(rejected),
        "skip_count": len(skipped),
        "tdgs_to_issue": round(sum(d["tdgs"] for d in approved), 2),
        "tdgs_provisioned_total": round(sum(d["provisioned"] for d in decisions), 2),
        "needs_human_count": sum(
            1 for d in skipped if d["reason"].startswith("NEEDS HUMAN")
        ),
    }


def write_csv(decisions: list[dict], path: str) -> None:
    fields = [
        "scoring_hash_key",
        "scored_chatlogs_row",
        "row_contributor_name",
        "found_in_contributors",
        "provisioned",
        "decision",
        "tdgs",
        "contributor",
        "reason",
    ]
    with open(path, "w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for decision in decisions:
            writer.writerow({key: decision.get(key) for key in fields})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Apply the §5 scoring policy to the contribution review queue and emit a "
            "proposed-decisions report. READ-ONLY: submits nothing, issues no TDG."
        )
    )
    parser.add_argument(
        "--base-url", default=DEFAULT_EDGAR_BASE, help="Edgar base URL."
    )
    parser.add_argument(
        "--csv", default=None, help="Write the full decision table here."
    )
    parser.add_argument(
        "--json-out", default=None, help="Write the summary + table as JSON."
    )
    parser.add_argument(
        "--limit", type=int, default=None, help="Only the first N rows (smoke test)."
    )
    args = parser.parse_args(argv)

    items = fetch_review_queue(args.base_url)
    if args.limit is not None:
        items = items[: args.limit]
    decisions = build_decisions(items)
    summary = summarize(decisions)

    if args.csv:
        write_csv(decisions, args.csv)
    if args.json_out:
        with open(args.json_out, "w") as handle:
            json.dump({"summary": summary, "decisions": decisions}, handle, indent=2)

    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
