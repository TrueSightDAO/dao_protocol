#!/usr/bin/env python3
"""Run native flows for a submission, or decline to (KAN-281 unit 2).

``run_for_event`` is called by :func:`dispatch.dispatch_event` BEFORE the Apps
Script webhook targets, and it is deliberately incapable of failing the request:

* A flow whose mode is ``off`` is not touched at all. With every mode off this
  module reads one env var per registered flow, finds the registry empty, and
  returns -- ``dispatch_event`` then executes exactly as it did before.
* A flow in ``shadow`` mode is called with ``dry_run=True`` so its output can be
  diffed against what Apps Script writes, with no append.
* A flow in ``on`` mode is called for real, under a per-spreadsheet flock, after
  a dedupe re-check.
* **Any** exception -- a handler raising, a lock that cannot be taken, an
  unreadable setting -- is logged, reported to Bugsnag when configured, and
  swallowed. The caller's Apps Script ping is the fallback and always still
  fires, so an event is never lost to a broken port.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass

from ..config import get_settings
from .base import FlowSpec, IntakeMeta, NativeContext, NotApplicable, Submitter, flows_for_tags
from .locks import spreadsheet_lock
from .shadow import record as record_shadow

logger = logging.getLogger("dao_protocol.native")

MODE_OFF = "off"
MODE_SHADOW = "shadow"
MODE_ON = "on"
VALID_MODES = (MODE_OFF, MODE_SHADOW, MODE_ON)

# RunResult.status values.
SKIPPED = "skipped"
SHADOWED = "shadowed"
SUCCEEDED = "succeeded"
DUPLICATE = "duplicate"
FAILED = "failed"
# An ``on`` flow that declares a claim but did not get one for this submission
# (no intake meta, or its claim failed): Apps Script handles the event instead.
DEFERRED = "deferred"


@dataclass(frozen=True)
class RunResult:
    """What happened to one flow for one submission."""

    flow: str
    mode: str
    status: str
    error: BaseException | None = None

    @property
    def ok(self) -> bool:
        """True when the flow did not fail (duplicate/shadow/skip all count)."""
        return self.status != FAILED


def _env_key(flow: str) -> str:
    return f"DAO_PROTOCOL_NATIVE_{flow.upper()}"


def _bulk_modes() -> dict[str, str]:
    """Parse ``DAO_PROTOCOL_NATIVE_MODES`` -- ``"sales=shadow,inventory=on"``."""
    raw = os.environ.get("DAO_PROTOCOL_NATIVE_MODES", "").strip()
    if not raw:
        return {}
    parsed: dict[str, str] = {}
    for chunk in raw.split(","):
        name, _, mode = chunk.partition("=")
        name = name.strip().lower()
        mode = mode.strip().lower()
        if name and mode:
            parsed[name] = mode
    return parsed


def resolve_mode(flow: str) -> str:
    """The rollout mode for ``flow``. Default ``off``; unknown values mean off.

    Per-flow ``DAO_PROTOCOL_NATIVE_<FLOW>`` wins over the bulk
    ``DAO_PROTOCOL_NATIVE_MODES`` map, so a single flow can be singled out on the
    box without editing the whole list. Anything that is not an exact
    ``off``/``shadow``/``on`` is treated as ``off`` and logged -- a typo must
    fail closed, never arm a flow by accident.
    """
    raw = os.environ.get(_env_key(flow), "").strip().lower()
    if not raw:
        raw = _bulk_modes().get(flow.lower(), "")
    if not raw:
        return MODE_OFF
    if raw not in VALID_MODES:
        logger.warning("native: ignoring unknown mode %r for flow %s -- treating as off", raw, flow)
        return MODE_OFF
    return raw


def report(exc: BaseException, flow: str) -> None:
    """Log, and hand to Bugsnag when a key is configured. Never raises."""
    logger.exception("native: flow %s raised -- falling back to the Apps Script ping", flow)
    try:
        if not get_settings().bugsnag_api_key:
            return
        import bugsnag  # imported lazily: only required when a key is set

        bugsnag.notify(exc)
    except Exception:  # pragma: no cover - reporting must not become the failure
        logger.warning("native: Bugsnag reporting itself failed for flow %s", flow, exc_info=True)


_report = report  # the PR 2 name; tests and callers predating KAN-280 use it


def _dedupe_key(spec: FlowSpec, text: str) -> str | None:
    """The submission's dedupe key, or None when the flow cannot name one.

    A flow that has not declared one is not a failure -- the shadow entry is
    still written, and the parity report reports it as ``unparifiable``.
    """
    if spec.dedupe_key is None:
        return None
    return spec.dedupe_key(text)


def _run_one(
    spec: FlowSpec,
    text: str,
    mode: str,
    intake: IntakeMeta | None = None,
    submitter: Submitter | None = None,
) -> RunResult:
    """Run (or shadow, or duplicate-check) one flow. Raises on handler failure."""
    if spec.handler is None:
        raise RuntimeError(f"native flow {spec.name} has no handler")
    if spec.seen is not None and spec.seen(text):
        logger.info("native: flow %s duplicate for this submission -- not appending", spec.name)
        return RunResult(spec.name, mode, DUPLICATE)
    ctx = NativeContext(
        text=text,
        flow=spec.name,
        mode=mode,
        dry_run=(mode == MODE_SHADOW),
        intake=intake,
        submitter=submitter,
    )
    with spreadsheet_lock(spec.spreadsheet_id):
        # Re-check inside the lock: the probe above was outside it, so another
        # worker may have appended in between.
        if spec.seen is not None and spec.seen(text):
            return RunResult(spec.name, mode, DUPLICATE)
        try:
            plan = spec.handler(ctx)
        except NotApplicable as why:
            logger.info("native: %s not applicable to this event -- %s", spec.name, why)
            return RunResult(spec.name, mode, SKIPPED)
        if mode == MODE_SHADOW:
            # KAN-281 PR 3: the plan a shadowed handler computed is the evidence
            # Gate B is decided on -- log it so parity can diff it against what
            # Apps Script wrote for the same submission. Never appends.
            record_shadow(
                flow=spec.name,
                mode=mode,
                status=SHADOWED,
                text=text,
                plan=plan,
                dedupe_key=_dedupe_key(spec, text),
            )
    return RunResult(spec.name, mode, SHADOWED if mode == MODE_SHADOW else SUCCEEDED)


def run_for_event(
    text: str,
    intake: IntakeMeta | None = None,
    claimed: tuple[str, ...] = (),
    submitter: Submitter | None = None,
) -> list[RunResult]:
    """Attempt every native flow matching ``text``. Always returns; never raises.

    ``intake``/``claimed`` come from :mod:`intake`: an ``on`` flow that declares a
    claim runs only when it holds one for this submission, and a failed run
    releases it so the Apps Script cron processes the event instead.
    """
    text = text or ""
    results: list[RunResult] = []
    try:
        specs = flows_for_tags(text)
    except Exception as exc:
        report(exc, "<registry>")
        return results
    for spec in specs:
        mode = resolve_mode(spec.name)
        if mode == MODE_OFF:
            results.append(RunResult(spec.name, mode, SKIPPED))
            continue
        if mode == MODE_ON and spec.claim is not None and spec.name not in claimed:
            logger.info("native: %s is on but unclaimed for this event -- deferring", spec.name)
            results.append(RunResult(spec.name, mode, DEFERRED))
            continue
        try:
            result = _run_one(spec, text, mode, intake, submitter)
            results.append(result)
            if result.status == SKIPPED and spec.name in claimed and intake is not None:
                _release(spec, intake)
            if result.status == DUPLICATE and spec.name in claimed and intake is not None:
                # The submission was already recorded, so nothing was written -- but the
                # claim marker WAS. Left behind it is a second marker for an event that
                # already has a real row (for tree planting, a stub sharing the tree's
                # txid, which locks the tree out of linking). Hand it back: the cron's
                # own dedupe then skips the duplicate exactly as it does today.
                _release(spec, intake)
        except Exception as exc:
            report(exc, spec.name)
            results.append(RunResult(spec.name, mode, FAILED, error=exc))
            if spec.name in claimed and intake is not None:
                _release(spec, intake)
    return results


def _release(spec: FlowSpec, intake: IntakeMeta) -> None:
    """Hand a failed claimed event back to Apps Script. Never raises."""
    if spec.release is None:
        logger.error(
            "native: %s failed with no release hook -- event needs reprocessing", spec.name
        )
        return
    try:
        spec.release(intake)
    except Exception as exc:
        report(exc, spec.name)
        logger.error("native: release FAILED for %s -- event needs manual reprocessing", spec.name)
