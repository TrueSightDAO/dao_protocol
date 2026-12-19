"""Native event handlers for the Edgar consolidation (epic KAN-280, unit KAN-281).

Every Apps Script flow being ported into Edgar (KAN-282 .. KAN-291) builds on the
foundation in this package. Nothing in here writes to a sheet on its own: the
runner only calls a flow when that flow's mode has been flipped away from
``off``, and in Unit 2 every mode is ``off``.
"""

from __future__ import annotations

from .base import REGISTRY, FlowSpec, NativeContext, flows_for_tags, register
from .runner import RunResult, resolve_mode, run_for_event

__all__ = [
    "REGISTRY",
    "FlowSpec",
    "NativeContext",
    "RunResult",
    "flows_for_tags",
    "register",
    "resolve_mode",
    "run_for_event",
]
