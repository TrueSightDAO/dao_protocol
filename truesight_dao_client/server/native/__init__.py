"""Native event handlers for the Edgar consolidation (epic KAN-280, unit KAN-281).

Every Apps Script flow being ported into Edgar (KAN-282 .. KAN-291) builds on the
foundation in this package. Nothing in here writes to a sheet on its own: the
runner only calls a flow when that flow's mode has been flipped away from
``off``, and in Unit 2 every mode is ``off``.
"""

from __future__ import annotations

from .base import REGISTRY, FlowSpec, NativeContext, flows_for_tags, register
from .runner import RunResult, resolve_mode, run_for_event

# Ported flows register themselves on import. Each defaults to mode ``off`` until
# DAO_PROTOCOL_NATIVE_<FLOW> (or DAO_PROTOCOL_NATIVE_MODES) arms it on the box.
from . import program_registration  # noqa: F401
from . import qr_code_update  # noqa: E402,F401  KAN-282
from . import currency_definition  # noqa: E402,F401  KAN-315
from . import inventory_movement  # noqa: E402,F401  KAN-283
from . import tree_planting  # noqa: E402,F401  KAN-284
from . import tree_planting_link  # noqa: E402,F401  KAN-285
from . import asset_receipt  # noqa: E402,F401  KAN-305
from . import currency_conversion  # noqa: E402,F401  KAN-304
from . import sales_capture  # noqa: E402,F401  KAN-289
from . import sales_main_ledger  # noqa: E402,F401  KAN-290
from . import sales_managed_ledger  # noqa: E402,F401  KAN-291
from . import payout_registration  # noqa: E402,F401  KAN-286
from . import plot_financing  # noqa: E402,F401  KAN-288
from . import payout_event  # noqa: E402,F401  KAN-287
from . import repackaging_settlement  # noqa: E402,F401  KAN-303
from . import repackaging_batch  # noqa: E402,F401  KAN-302
from . import inventory_expense  # noqa: E402,F401  KAN-300 W-exp
from . import contributor_add  # noqa: E402,F401  KAN-314
from . import donation_mint  # noqa: E402,F401  KAN-313
from . import batch_qr  # noqa: F401  # KAN-316 [BATCH QR CODE REQUEST]
from . import farm_boundary  # noqa: E402,F401  KAN-318 [FARM BOUNDARY EVIDENCE EVENT]
from . import store_add  # noqa: F401  # KAN-317 [STORE ADD EVENT]
from . import partner_add  # noqa: F401  # KAN-317 [PARTNER ADD EVENT]
from . import design_events  # noqa: E402,F401  KAN-319 [DESIGN UPLOAD/ORDER EVENT]
from . import media_retraction  # noqa: F401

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

from . import retail_field_report  # noqa: E402,F401  KAN-317
from . import reservation  # noqa: E402,F401  KAN-320 [RESERVATION EVENT]
from . import reservation_settlement  # noqa: E402,F401  KAN-320 [RESERVATION SETTLEMENT EVENT]
from . import partner_check_in  # noqa: F401
from . import plot_invalidation  # noqa: F401  # KAN-318 [PLOT INVALIDATION EVENT]
from . import tree_growth  # noqa: F401  # KAN-318 [TREE GROWTH MONITORING EVENT]
