#!/usr/bin/env python3
"""Advisory per-spreadsheet lock for native writes (KAN-281 unit 2).

Why a file lock at all: Edgar runs a single uvicorn worker today, so two native
writes to the same ledger cannot overlap. That is an accident of deployment, not
a guarantee -- KAN-293 adds a durable job queue (RQ + Redis) precisely so flows
can be retried by a *separate* worker. The moment that exists, the read-then-
append pair a handler performs stops being atomic unless it is serialised on
something both processes can see. ``fcntl.flock`` on a lock file per spreadsheet
id is that something, and it needs no new infrastructure on the box.

The lock is advisory and process-reentrant-per-open-fd, so the dedupe re-check
must happen *inside* the context manager -- which is exactly what the runner
does before it calls a handler.
"""

from __future__ import annotations

import fcntl
import os
import re
import tempfile
from contextlib import contextmanager
from pathlib import Path

_DEFAULT_SUBDIR = "dao_protocol_native"


def lock_dir() -> Path:
    """Where lock files live: ``DAO_PROTOCOL_NATIVE_LOCK_DIR`` or a tmp subdir."""
    explicit = os.environ.get("DAO_PROTOCOL_NATIVE_LOCK_DIR", "").strip()
    if explicit:
        return Path(explicit)
    return Path(tempfile.gettempdir()) / _DEFAULT_SUBDIR


def _safe_name(spreadsheet_id: str) -> str:
    """A spreadsheet id is a sheet id, but never trust it as a filename."""
    return re.sub(r"[^A-Za-z0-9_.-]", "_", spreadsheet_id) or "unnamed"


@contextmanager
def spreadsheet_lock(spreadsheet_id: str, *, blocking: bool = True, directory: Path | None = None):
    """Hold an exclusive flock for ``spreadsheet_id`` for the block's duration."""
    target = directory or lock_dir()
    target.mkdir(parents=True, exist_ok=True)
    path = target / f"{_safe_name(spreadsheet_id)}.lock"
    handle = open(path, "a+")  # noqa: SIM115 -- closed in the finally below
    try:
        flags = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
        fcntl.flock(handle.fileno(), flags)
        yield path
    finally:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()
