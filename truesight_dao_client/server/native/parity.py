#!/usr/bin/env python3
"""Shadow-log parity: diff a flow's computed plan against what Apps Script wrote.

KAN-281 PR 3. ``shadow`` mode records a plan without appending (see
:mod:`shadow`); this module answers the only question that matters before a
flow can be flipped to ``on``:

    for the events this flow shadowed, did it compute exactly what Apps Script
    actually wrote?

Per flow the answer is produced by a *reader* registered in :data:`READERS` --
a callable that, given a shadow entry, fetches what Apps Script wrote for that
event's dedupe key and returns a comparable dict. A flow with no reader yet
(which is every flow until KAN-282 lands) is reported as ``unparifiable`` rather
than counted as a mismatch: absence of evidence is not parity, and it is not
divergence either.

A flow's evidence for Gate B is the match rate this module computes: ``N/N``
plans identical to the live write, with no ``unparifiable`` and no ``mismatch``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

MATCH = "match"
MISMATCH = "mismatch"
UNPARIFIABLE = "unparifiable"

# A dedupe key that already carries a mask was PII in disguise (see shadow.mask_pii).
# It cannot be joined to the live write -- and must not be un-masked to try.
MASK_MARKER = "***"

ReaderFn = Callable[[dict], Any]

# flow name -> reader. Registered by the flow itself (KAN-282 onwards), e.g.
#   READERS["sales"] = reader_for_sales
READERS: dict[str, ReaderFn] = {}


@dataclass(frozen=True)
class ParityRow:
    """One shadowed event, and how its plan compared to the live write."""

    ts: str
    dedupe_key: str | None
    verdict: str
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.verdict == MATCH


@dataclass
class ParityReport:
    """The per-event rows plus the match rate that is the Gate B evidence."""

    flow: str
    rows: list[ParityRow] = field(default_factory=list)

    @property
    def matched(self) -> int:
        return sum(1 for r in self.rows if r.verdict == MATCH)

    @property
    def mismatched(self) -> int:
        return sum(1 for r in self.rows if r.verdict == MISMATCH)

    @property
    def unparifiable(self) -> int:
        return sum(1 for r in self.rows if r.verdict == UNPARIFIABLE)

    @property
    def match_rate(self) -> float:
        """Matched / comparable. 1.0 when nothing was comparable (nothing to fail)."""
        comparable = self.matched + self.mismatched
        if comparable == 0:
            return 1.0
        return self.matched / comparable

    @property
    def clean(self) -> bool:
        """True iff every comparable row matched AND nothing was unparifiable."""
        return self.mismatched == 0 and self.unparifiable == 0


def load_entries(
    path: Path | str,
    *,
    flow: str | None = None,
    since: str | None = None,
) -> list[dict]:
    """Read the JSONL shadow log, newest last. Bad lines are skipped, not fatal.

    ``since`` is an ISO date or datetime prefix compared against the entry's
    ``ts`` -- a plain ``"2026-12-01"`` works because the timestamps are ISO too.
    """
    entries: list[dict] = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if flow and entry.get("flow") != flow:
            continue
        if since and str(entry.get("ts", "")) < since:
            continue
        entries.append(entry)
    return entries


def _diff(expected: Any, actual: Any, prefix: str = "") -> list[str]:
    """Human-readable ``path: expected != actual`` lines for two nested values."""
    if isinstance(expected, dict) and isinstance(actual, dict):
        lines: list[str] = []
        for key in sorted(set(expected) | set(actual)):
            lines.extend(_diff(expected.get(key), actual.get(key), f"{prefix}{key}."))
        return lines
    if expected != actual:
        label = prefix.rstrip(".")
        where = f"{label}: " if label else ""
        return [f"{where}expected {expected!r}, got {actual!r}"]
    return []


def compare(
    flow: str, entries: list[dict], readers: dict[str, ReaderFn] | None = None
) -> ParityReport:
    """Compare every shadowed entry against the live write, one row each."""
    registry = READERS if readers is None else readers
    reader = registry.get(flow)
    report = ParityReport(flow=flow)
    for entry in entries:
        if entry.get("status") != "shadowed":
            continue
        row = {"ts": str(entry.get("ts", "")), "dedupe_key": entry.get("dedupe_key")}
        if reader is None:
            report.rows.append(
                ParityRow(
                    **row, verdict=UNPARIFIABLE, detail=f"no reader registered for flow {flow!r}"
                )
            )
            continue
        if not entry.get("dedupe_key"):
            report.rows.append(
                ParityRow(**row, verdict=UNPARIFIABLE, detail="shadow entry carries no dedupe_key")
            )
            continue
        if MASK_MARKER in str(entry.get("dedupe_key")):
            report.rows.append(
                ParityRow(
                    **row,
                    verdict=UNPARIFIABLE,
                    detail=(
                        "dedupe_key was masked -- a dedupe key must not carry PII; "
                        "use a stable non-PII id (QR code, hash) so parity can join"
                    ),
                )
            )
            continue
        actual = reader(entry)
        if actual is None:
            report.rows.append(
                ParityRow(
                    **row, verdict=UNPARIFIABLE, detail="Apps Script wrote nothing for this key"
                )
            )
            continue
        diffs = _diff(entry.get("plan"), actual)
        if diffs:
            report.rows.append(ParityRow(**row, verdict=MISMATCH, detail="; ".join(diffs)))
        else:
            report.rows.append(ParityRow(**row, verdict=MATCH))
    return report


def render(report: ParityReport) -> str:
    """The report as the text ``scripts/native_parity_report.py`` prints."""
    lines = [f"flow: {report.flow}", f"shadowed events: {len(report.rows)}"]
    lines.append(
        f"match rate: {report.match_rate:.1%} "
        f"({report.matched}/{report.matched + report.mismatched} comparable)"
    )
    if report.unparifiable:
        lines.append(f"unparifiable: {report.unparifiable}")
    for row in report.rows:
        mark = {MATCH: "OK  ", MISMATCH: "DIFF", UNPARIFIABLE: "SKIP"}[row.verdict]
        suffix = f" -- {row.detail}" if row.detail else ""
        lines.append(f"{mark} {row.ts} {row.dedupe_key or '-'}{suffix}")
    lines.append("GATE B EVIDENCE: " + ("CLEAN" if report.clean else "NOT CLEAN"))
    return "\n".join(lines)


def parse_since(raw: str | None) -> str | None:
    """Normalise ``--since`` to an ISO prefix; an unparseable one raises."""
    if not raw:
        return None
    raw = raw.strip()
    try:
        datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(f"--since must be an ISO date or datetime, got {raw!r}") from exc
    return raw
