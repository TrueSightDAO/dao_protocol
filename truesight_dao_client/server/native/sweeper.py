"""KAN-312: hand stale native claims back to Apps Script ("never lose an event").

A native flow claims a submission (writes the cron's own dedupe marker) BEFORE it does
the work, so the Apps Script cron skips it. If Edgar then dies before the work completes
or the claim is released -- 2026-12-22, a SEGV one second after a QR update claim -- the
marker sits there and the cron skips the event forever.

``sweep()`` finds every registered flow's claims still in the CLAIMED state
(``FlowSpec.open_claims``), and releases those older than ``max_age_s`` through the flow's
own ``release`` -- the same undo a failed run performs -- so the cron processes them. It
never releases a claim whose dispatch job is still pending or retrying in the queue
(KAN-293): that job may yet complete it, and releasing it too would double-process.

Age comes from the update id itself (``Edgar_<UTC yyyymmddHHMMSS>_<n>``); an id that does
not carry a timestamp is never swept. Run every 10 minutes by
``deploy/truesight-dao-sweep-claims.timer`` (console script ``truesight-dao-sweep-claims``).
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone

from .base import REGISTRY, IntakeMeta

logger = logging.getLogger("dao_protocol.native.sweeper")

# Longer than the queue's whole retry ladder (10s+30s+2m+10m+30m ~= 43 min).
DEFAULT_MAX_AGE_S = 60 * 60

_EDGAR_ID = re.compile(r"^Edgar_(\d{14})_\d+$")

RELEASED = "released"
PENDING = "pending-job"
FRESH = "fresh"
UNDATED = "undated"
ERROR = "error"


def claimed_at(update_id: str) -> datetime | None:
    """The UTC time Edgar minted this update id, or None when it carries none."""
    m = _EDGAR_ID.match(str(update_id or "").strip())
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def job_pending(update_id: str) -> bool:
    """True when the queue holds a not-yet-finished dispatch job for this submission."""
    from ..jobs import queue

    if not queue.enabled():
        return False
    from rq.job import Job
    from rq.exceptions import NoSuchJobError

    job_id = queue.job_id_for("", IntakeMeta(text="", update_id=update_id, message_id=""))
    try:
        job = Job.fetch(job_id, connection=queue.connection())
    except NoSuchJobError:
        return False
    return job.get_status(refresh=False) not in ("finished", "failed", "stopped", "canceled")


def sweep(
    now: datetime | None = None, max_age_s: int = DEFAULT_MAX_AGE_S, dry_run: bool = False
) -> list[tuple[str, str, str]]:
    """Release every stale claim. Returns ``(flow, update_id, outcome)`` per open claim."""
    now = now or datetime.now(timezone.utc)
    results: list[tuple[str, str, str]] = []
    for spec in list(REGISTRY.values()):
        if spec.open_claims is None or spec.release is None:
            continue
        try:
            open_ids = spec.open_claims()
        except Exception:
            logger.exception("sweeper: could not list open claims for %s", spec.name)
            results.append((spec.name, "", ERROR))
            continue
        for update_id in open_ids:
            stamp = claimed_at(update_id)
            if stamp is None:
                results.append((spec.name, update_id, UNDATED))
                continue
            if (now - stamp).total_seconds() < max_age_s:
                results.append((spec.name, update_id, FRESH))
                continue
            try:
                if job_pending(update_id):
                    results.append((spec.name, update_id, PENDING))
                    continue
                if not dry_run:
                    spec.release(IntakeMeta(text="", update_id=update_id, message_id=""))
                    logger.warning(
                        "sweeper: released stale %s claim %s to Apps Script", spec.name, update_id
                    )
                results.append((spec.name, update_id, RELEASED))
            except Exception:
                logger.exception("sweeper: release failed for %s %s", spec.name, update_id)
                results.append((spec.name, update_id, ERROR))
    return results


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Release stale native claims (KAN-312).")
    parser.add_argument("--max-age-minutes", type=int, default=DEFAULT_MAX_AGE_S // 60)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    results = sweep(max_age_s=args.max_age_minutes * 60, dry_run=args.dry_run)
    for flow, update_id, outcome in results:
        if outcome != FRESH:
            print(f"{flow}\t{update_id}\t{outcome}")
    released = sum(1 for r in results if r[2] == RELEASED)
    errors = sum(1 for r in results if r[2] == ERROR)
    print(f"open={len(results)} released={released} errors={errors} dry_run={args.dry_run}")
    return 1 if errors else 0
