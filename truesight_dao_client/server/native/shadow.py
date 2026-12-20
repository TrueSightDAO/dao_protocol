#!/usr/bin/env python3
"""JSONL shadow log for native flows (KAN-281 PR 3).

Shadow mode has to be *evidence*, not a feeling. When a flow is armed to
``shadow`` the runner computes its plan but does not append, and the plan is
written here. ``scripts/native_parity_report.py`` then reads this log and diffs
each plan against what Apps Script actually wrote for the same dedupe key --
that diff is the Gate B evidence for every flow in KAN-282 onwards.

Two things this module is strict about:

* **PII never lands in the log.** A submission body can carry a raw PIX key or
  an email -- and so does the *plan*: a sales or payout plan names the
  contributor's email and PIX key in the rows it wants to append. Every string
  leaf of the text, the plan and the dedupe key is masked before the line is
  written (:func:`mask_pii`, :func:`mask_pii_value`); the same fail-closed
  instinct as ``services/ledger_emit.HARD_EXCLUDED_MARKERS``.
* **Logging can never cost an event.** Every filesystem operation is wrapped --
  an unwritable path logs a warning and returns ``False``. The caller's Apps
  Script ping is unaffected either way.

Default location is ``/var/log/dao_protocol/native_shadow.jsonl`` on the Edgar
host, overridable with ``DAO_PROTOCOL_NATIVE_SHADOW_LOG`` (which is how the
tests point it at a tmp dir). DEPLOY: the service runs as ``ubuntu``, which does
not own ``/var/log``, so the directory has to be created once by the deployer --
``sudo install -d -o ubuntu -g ubuntu /var/log/dao_protocol``. Without it
:func:`record` warns and returns False and the shadow evidence is silently
lost. Rotation is in-process and size-based: at
``DAO_PROTOCOL_NATIVE_SHADOW_MAX_BYTES`` (default 10 MiB) the file is renamed to
``<name>.1`` before the next append, so the log cannot fill the root volume.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import is_dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger("dao_protocol.native.shadow")

DEFAULT_SHADOW_LOG = "/var/log/dao_protocol/native_shadow.jsonl"
DEFAULT_MAX_BYTES = 10 * 1024 * 1024

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
# A PIX key can be a CPF (11 digits), a CNPJ (14), a phone (+55 11 9...), or a
# random key. Rather than enumerate the shapes, mask any run of digits that is
# long enough to be one -- 8+ digits with the punctuation PIX keys are written
# with. The last two digits stay so two masked keys can still be told apart.
_DIGITS_RE = re.compile(r"\d[\d.\-/ ]{6,}\d")


def _email_sub(match: re.Match[str]) -> str:
    return "***@" + match.group(1)


def _digits_sub(match: re.Match[str]) -> str:
    return "***" + re.sub(r"\D", "", match.group(0))[-2:]


def mask_pii(text: str) -> str:
    """Mask emails and long digit runs (PIX keys) in ``text``."""
    return _DIGITS_RE.sub(_digits_sub, _EMAIL_RE.sub(_email_sub, text or ""))


def mask_pii_value(value: Any) -> Any:
    """Recursively mask PII in every string leaf of a plan.

    ``record`` used to mask only the submission text, which left the part that
    matters exposed: a sales or payout plan carries the contributor's email and
    PIX key in the very rows it wants to append, so the log was claiming
    "PII never lands here" while landing it. Masking now reaches every string
    leaf -- dict values, list/tuple items, and a dataclass (which JSON would
    otherwise flatten with ``default=str`` and keep verbatim).

    A masked *dedupe key* cannot be joined to the live write, which is the right
    trade: :func:`parity.compare` reports such an entry ``unparifiable`` instead
    of the log holding the raw key. Dedupe keys must be non-PII ids by contract.

    Non-string scalars are returned untouched: a plan built from the shadow log
    has been through JSON, so echoing ``str()`` back into the value would turn
    ``1`` into ``"1"`` and manufacture a mismatch in the parity diff.
    """
    if isinstance(value, str):
        return mask_pii(value)
    if isinstance(value, dict):
        return {key: mask_pii_value(val) for key, val in value.items()}
    if isinstance(value, (list, tuple)):
        return [mask_pii_value(item) for item in value]
    if is_dataclass(value) and not isinstance(value, type):
        return mask_pii(str(value))
    return value


def shadow_log_path() -> Path:
    """Where the shadow log lives: the env override, else the host default."""
    raw = os.environ.get("DAO_PROTOCOL_NATIVE_SHADOW_LOG", "").strip()
    return Path(raw) if raw else Path(DEFAULT_SHADOW_LOG)


def max_bytes() -> int:
    """Rotation threshold: ``DAO_PROTOCOL_NATIVE_SHADOW_MAX_BYTES`` or 10 MiB."""
    raw = os.environ.get("DAO_PROTOCOL_NATIVE_SHADOW_MAX_BYTES", "").strip()
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_MAX_BYTES
    return value if value > 0 else DEFAULT_MAX_BYTES


def rotate_if_needed(path: Path) -> bool:
    """Rename ``path`` to ``<path>.1`` when it has reached the size cap."""
    try:
        size = path.stat().st_size
    except OSError:
        return False
    if size < max_bytes():
        return False
    os.replace(path, path.with_name(path.name + ".1"))
    return True


def record(
    *,
    flow: str,
    mode: str,
    status: str,
    text: str,
    plan: Any = None,
    dedupe_key: str | None = None,
    error: BaseException | None = None,
    path: Path | str | None = None,
) -> bool:
    """Append one shadow entry. Returns False (never raises) if it cannot write."""
    entry: dict[str, Any] = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "flow": flow,
        "mode": mode,
        "status": status,
        "dedupe_key": mask_pii_value(dedupe_key),
        "text_masked": mask_pii(text),
        "plan": mask_pii_value(plan),
        "error": None if error is None else f"{type(error).__name__}: {error}",
    }
    target = Path(path) if path else shadow_log_path()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        rotate_if_needed(target)
        with target.open("a", encoding="utf-8") as handle:
            # default=str: a plan is a dataclass today (WritePlan, KAN-282) and
            # will never be JSON-native; losing structure is better than
            # losing the entry.
            handle.write(json.dumps(entry, default=str) + "\n")
    except OSError as exc:
        logger.warning(
            "native: shadow log unwritable at %s (%s) -- the event is not lost, only unlogged",
            target,
            exc,
        )
        return False
    return True
