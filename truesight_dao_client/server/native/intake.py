#!/usr/bin/env python3
"""Claim a submission for a native flow before the Apps Script cron can see it.

Why this exists (governor decision, 2026-12-21): native flows go ``on`` while the
Apps Script time-driven triggers stay enabled for a 7-day observation window.
Those crons scan ``Telegram Chat Logs`` and skip a row only when their own dedupe
marker (a tracking-tab row carrying the update id, a hash key, ...) is present.
If Edgar appended the intake row first and wrote the marker afterwards, a cron
run starting in between would process the submission a second time.

So the order on ``POST /dao/submit_contribution`` is:

1. Edgar generates the intake row's ``update_id``/``message_id``.
2. :func:`claim` -- every matching ``on`` flow writes its cron's dedupe marker.
3. The intake row is appended.
4. The background dispatch runs the native handler, which completes the marker.

A failed claim simply leaves that flow to Apps Script (the runner defers it).
A failed native run, or a failed intake append, calls :func:`release`, so the
marker is removed and the cron processes the event: an event is never claimed
and then dropped. With every flow ``off`` nothing here is called.
"""

from __future__ import annotations

import logging

from .base import REGISTRY, FlowSpec, IntakeMeta, NotApplicable, flows_for_tags
from .runner import MODE_ON, report, resolve_mode

logger = logging.getLogger("dao_protocol.native.intake")


def flows_to_claim(text: str) -> list[FlowSpec]:
    """``on`` flows matching ``text`` that declare a claim. Never raises."""
    try:
        specs = flows_for_tags(text or "")
    except Exception as exc:
        report(exc, "<registry>")
        return []
    return [s for s in specs if s.claim is not None and resolve_mode(s.name) == MODE_ON]


def claim(meta: IntakeMeta) -> tuple[str, ...]:
    """Claim ``meta`` for every eligible flow; return the names that succeeded."""
    claimed: list[str] = []
    for spec in flows_to_claim(meta.text):
        try:
            spec.claim(meta)
        except NotApplicable as why:
            # Not this flow's event (e.g. the tag is only mentioned): no claim, no alarm.
            logger.info("native: %s declined the claim -- %s", spec.name, why)
            continue
        except Exception as exc:
            report(exc, spec.name)
            logger.warning("native: claim failed for %s -- Apps Script keeps this event", spec.name)
            continue
        claimed.append(spec.name)
    return tuple(claimed)


def intake_marker(names: tuple[str, ...]) -> str | None:
    """KAN-288: the col R value the intake row must carry for the claims in ``names``.

    None when no claimed flow declares one. Never raises.
    """
    for name in names:
        spec = REGISTRY.get(name)
        if spec is not None and spec.intake_marker:
            return spec.intake_marker
    return None


def intake_status(names: tuple[str, ...]) -> str | None:
    """KAN-315: the col J value the intake row must carry for the claims in ``names``.

    None when no claimed flow declares one. Never raises.
    """
    for name in names:
        spec = REGISTRY.get(name)
        if spec is not None and spec.intake_status:
            return spec.intake_status
    return None


def release(meta: IntakeMeta, names: tuple[str, ...]) -> None:
    """Undo the claims in ``names`` so Apps Script processes ``meta``. Never raises."""
    if not names:
        return
    by_name = {s.name: s for s in flows_for_tags(meta.text or "")}
    for name in names:
        spec = by_name.get(name)
        if spec is None or spec.release is None:
            logger.error("native: cannot release claim for %s -- no release hook", name)
            continue
        try:
            spec.release(meta)
        except Exception as exc:
            report(exc, name)
            logger.error("native: release FAILED for %s -- event needs manual reprocessing", name)
