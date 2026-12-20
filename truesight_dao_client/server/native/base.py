#!/usr/bin/env python3
"""Static description of a native flow, and the registry that holds them.

A :class:`FlowSpec` is everything the runner needs to know about one ported flow
without knowing anything about what the flow *does*:

* ``name``           -- the flow's identifier; its rollout switch is the env key
                        ``DAO_PROTOCOL_NATIVE_<NAME>``.
* ``event_tags``     -- the submission markers that route to it (``"[SALES EVENT]"``).
* ``spreadsheet_id`` -- the ledger it writes to; this is the granularity of the
                        advisory lock in :mod:`locks`.
* ``handler``        -- the callable that performs the write. ``None`` is legal and
                        means "named but not implemented yet", which the runner
                        reports as ``failed`` so it can never look like success.
* ``seen``           -- optional dedupe probe, re-checked *inside* the lock
                        immediately before the handler appends.
* ``dedupe_key``     -- optional ``text -> key`` callable naming the dedupe key
                        for a submission. The shadow log records it so
                        :mod:`parity` can join a shadowed plan to the row Apps
                        Script actually wrote (KAN-281 PR 3). **It must be a
                        stable NON-PII id** (a QR code, a hash): the log masks
                        the key like everything else, and a masked key cannot
                        be joined -- :mod:`parity` reports that entry
                        ``unparifiable`` rather than leaking it.

Unit 2 registers **no** flows, so ``REGISTRY`` is empty and no event can take a
native path. Flows arrive one per ticket in KAN-282 onwards.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

HandlerFn = Callable[["NativeContext"], Any]
SeenFn = Callable[[str], bool]
DedupeKeyFn = Callable[[str], str]


@dataclass(frozen=True)
class NativeContext:
    """The single argument every native handler receives.

    ``dry_run`` is True in ``shadow`` mode: the handler must compute and compare
    but must not append. That is how a flow is proven against production traffic
    before anyone flips it to ``on``.
    """

    text: str
    flow: str
    mode: str
    dry_run: bool


@dataclass(frozen=True)
class FlowSpec:
    """One ported flow: what routes to it, and what it runs."""

    name: str
    event_tags: tuple[str, ...]
    spreadsheet_id: str
    handler: HandlerFn | None = None
    seen: SeenFn | None = None
    dedupe_key: DedupeKeyFn | None = None


REGISTRY: dict[str, FlowSpec] = {}


def register(spec: FlowSpec) -> FlowSpec:
    """Add a flow to the registry. A duplicate name is a bug, not a merge."""
    if spec.name in REGISTRY:
        raise ValueError(f"native flow already registered: {spec.name}")
    REGISTRY[spec.name] = spec
    return spec


def flows_for_tags(text: str) -> list[FlowSpec]:
    """Flows whose event tags appear in ``text``, in registration order."""
    return [s for s in REGISTRY.values() if any(t in text for t in s.event_tags)]
