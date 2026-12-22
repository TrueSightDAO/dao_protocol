"""KAN-293: durable background jobs for Edgar -- RQ + a local Redis.

Today a verified submission is dispatched in FastAPI ``BackgroundTasks``: inside the web
process, no persistence, no retries. A restart or a crash mid-dispatch loses the work
(2026-12-22: a SEGV one second after a native QR claim left the event claimed and never
applied -- KAN-312). With the queue ON the same call is enqueued in Redis instead and run
by a separate worker process (``truesight-dao-worker``), so the web process can die
without taking the job with it, and an abandoned or failed job is retried.

Mode flag ``DAO_PROTOCOL_QUEUE`` = ``off`` (default) | ``on``. Off is exactly today's path.
On, every failure to reach Redis falls back to ``BackgroundTasks`` -- an event is never
lost to the queue itself.

Job ids are deterministic (``dispatch-<intake update id>`` or a hash of the text), so the
same submission enqueued twice while the first is still pending or running is ONE job.
Redis runs on the Edgar box only (``deploy/redis-dao-queue.conf``: 127.0.0.1,
appendonly, noeviction).
"""

from __future__ import annotations

import hashlib
import logging
import os
import re

logger = logging.getLogger("dao_protocol.queue")

MODE_ENV = "DAO_PROTOCOL_QUEUE"
REDIS_URL_ENV = "DAO_PROTOCOL_REDIS_URL"
DEFAULT_REDIS_URL = "redis://127.0.0.1:6379/0"

NATIVE_QUEUE = "native"
DEFAULT_QUEUE = "default"
QUEUES = (NATIVE_QUEUE, DEFAULT_QUEUE)

# 5 retries: 10s, 30s, 2m, 10m, 30m (KAN-293).
RETRY_INTERVALS = (10, 30, 120, 600, 1800)
JOB_TIMEOUT_S = 600
RESULT_TTL_S = 24 * 3600
FAILURE_TTL_S = 30 * 24 * 3600

# A job in one of these states is done with; a new submission may reuse its id.
# RQ job ids may hold only letters, digits, underscores and dashes.
_UNSAFE_ID = re.compile(r"[^A-Za-z0-9_-]")

_TERMINAL = {"finished", "failed", "stopped", "canceled"}


def enabled() -> bool:
    return os.environ.get(MODE_ENV, "off").strip().lower() == "on"


def redis_url() -> str:
    return os.environ.get(REDIS_URL_ENV, "").strip() or DEFAULT_REDIS_URL


def connection():
    """A Redis connection to the local queue. Imported lazily: off mode needs no redis."""
    import redis

    return redis.Redis.from_url(redis_url(), socket_connect_timeout=2, socket_timeout=5)


def job_id_for(text: str, intake=None) -> str:
    """Deterministic id: one job per submission, however often it is enqueued."""
    update_id = _UNSAFE_ID.sub("_", str(getattr(intake, "update_id", "") or "").strip())
    if update_id:
        return f"dispatch-{update_id}"
    digest = hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()[:32]
    return f"dispatch-sha256-{digest}"


def on_final_failure(job, connection, exc_type, exc_value, tb) -> None:
    """RQ's failure callback. RQ calls it on EVERY failed attempt, with
    ``job.retries_left`` already counting the attempts still to come (2, 1, 0 for
    ``Retry(max=2)``), so only the last one -- every retry spent -- is reported. That job
    stays in RQ's failed registry (visible in rq-dashboard); a claim it held is reclaimed
    by the stale-claim sweeper (KAN-312), which hands the event back to Apps Script."""
    retries_left = getattr(job, "retries_left", None)
    if isinstance(retries_left, int) and retries_left > 0:
        logger.warning(
            "queue: job %s failed (%s); %d retr%s left",
            getattr(job, "id", "?"),
            exc_value,
            retries_left,
            "y" if retries_left == 1 else "ies",
        )
        return
    logger.error(
        "queue: job %s failed after all retries: %s: %s",
        getattr(job, "id", "?"),
        getattr(exc_type, "__name__", exc_type),
        exc_value,
    )
    try:
        from ..native.runner import report

        report(
            exc_value if isinstance(exc_value, BaseException) else RuntimeError(str(exc_value)),
            "queue",
        )
    except Exception:  # pragma: no cover - reporting must not become the failure
        logger.warning("queue: reporting the failed job itself failed", exc_info=True)


def submit(background, func, *args, job_key: str, **kwargs) -> str:
    """Run ``func(*args, **kwargs)`` in the background, durably when the queue is on.

    Returns ``"queued"``, ``"duplicate"`` (an identical job is still pending/running)
    or ``"background"`` (off, or Redis unreachable -- today's BackgroundTasks path).
    """
    if enabled():
        try:
            from rq import Queue, Retry

            queue = Queue(NATIVE_QUEUE, connection=connection())
            existing = queue.fetch_job(job_key)
            if existing is not None and existing.get_status(refresh=True) not in _TERMINAL:
                logger.info("queue: %s already pending -- not enqueuing twice", job_key)
                return "duplicate"
            queue.enqueue_call(
                func,
                args=args,
                kwargs=kwargs,
                job_id=job_key,
                timeout=JOB_TIMEOUT_S,
                result_ttl=RESULT_TTL_S,
                failure_ttl=FAILURE_TTL_S,
                retry=Retry(max=len(RETRY_INTERVALS), interval=list(RETRY_INTERVALS)),
                on_failure=on_final_failure,
            )
            return "queued"
        except Exception:
            logger.exception("queue: enqueue failed -- falling back to BackgroundTasks")
    background.add_task(func, *args, **kwargs)
    return "background"
