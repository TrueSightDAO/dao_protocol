#!/usr/bin/env python3
"""Event dispatch — port of Rails `dao_controller#trigger_immediate_processing`.

After a verified submission is logged, fire the GAS webhook(s) for its event type (immediate
processing; the GAS cron is the fallback when a webhook URL isn't configured — same as Rails).
First-matching tag wins (mirrors the Rails `if/elsif` chain). Webhook URLs come from env
(`DAO_PROTOCOL_WEBHOOK_<KEY>`), provisioned in the box `.env` server-side; missing → skipped + logged.

Runs in a FastAPI BackgroundTask (non-user-visible propagation), so it never blocks/breaks the
synchronous intake response.
"""

from __future__ import annotations

import logging
import os
import re

from .jobs import inventory_snapshot, lineage_sync, webhook_trigger
from .native import base as _native_base
from .native import run_for_event
from .native.runner import DUPLICATE, MODE_ON, SUCCEEDED

logger = logging.getLogger("dao_protocol.dispatch")


def _extract_field(text: str, label: str) -> str | None:
    """Extract a field value from the submission text header (before the first -------- divider)."""
    norm = re.sub(r"\r\n?", "\n", text or "")
    header = norm.split("\n--------", 1)[0]
    m = re.search(rf"(?im)^-\s*{re.escape(label)}:\s*(.+)$", header)
    return m.group(1).strip() if m else None


# Ordered: (event-tag or tuple-of-tags, [(env_key, action), …], enqueue_inventory_snapshot).
# First matching entry wins. Mirrors dao_controller#trigger_immediate_processing exactly.
ROUTING: list = [
    # Inventory snapshot fires on these three too — Rails sets enqueue_agroverse_inventory_snapshot:
    # true on SALES_AGL4, SALES_NON_AGL4, INVENTORY_PROCESSING, EXPENSE_PROCESSING (collapsed here
    # to one event-level enqueue, since the snapshot worker is unique:until_and_while_executing
    # so stacked enqueues already coalesce to one publish on Rails).
    (
        "[SALES EVENT]",
        [
            ("SALES_PROCESSING", "parseTelegramChatLogs"),
            ("SALES_AGL4", "processTokenizedTransactions"),
            ("SALES_NON_AGL4", "processNonAgl4Transactions"),
        ],
        True,
    ),
    (
        "[INVENTORY MOVEMENT]",
        [("INVENTORY_PROCESSING", "processTelegramChatLogs")],
        True,
    ),
    (
        "[DAO Inventory Expense Event]",
        [("EXPENSE_PROCESSING", "parseAndProcessTelegramLogs")],
        True,
    ),
    (
        "[QR CODE UPDATE EVENT]",
        [("QR_CODE_UPDATE", "processQrCodeUpdatesFromTelegramChatLogs")],
        False,
    ),
    (
        "[DAPP PERMISSION CHANGE EVENT]",
        [("DAPP_PERMISSION_CHANGE", "apply_permission_change")],
        False,
    ),
    ("[WARMUP SEND EVENT]", [("WARMUP_SEND", "apply_warmup_send")], False),
    (
        "[BATCH QR CODE REQUEST]",
        [("QR_CODE_GENERATION", "processQRCodeGenerationTelegramLogs")],
        False,
    ),
    (
        ("[PROPOSAL CREATION]", "[PROPOSAL VOTE]"),
        [("PROPOSAL_PROCESSING", "process_dapp_payloads")],
        False,
    ),
    (
        "[REPACKAGING BATCH EVENT]",
        [("REPACKAGING_PROCESSING", "processRepackagingBatchesFromTelegramChatLogs")],
        False,
    ),
    (
        "[CURRENCY CONVERSION EVENT]",
        [("CURRENCY_CONVERSION_PROCESSING", "parseAndProcessCurrencyConversionLogs")],
        False,
    ),
    (
        "[RETAIL FIELD REPORT EVENT]",
        [
            (
                "RETAIL_FIELD_REPORT_PROCESSING",
                "processRetailFieldReportsFromTelegramChatLogs",
            )
        ],
        False,
    ),
    (
        "[STORE ADD EVENT]",
        [("STORE_ADD_PROCESSING", "processStoreAddsFromTelegramChatLogs")],
        False,
    ),
    (
        "[DONATION MINT EVENT]",
        [("DONATION_MINT_PROCESSING", "processDonationMintsFromTelegramChatLogs")],
        False,
    ),
    (
        "[PARTNER ADD EVENT]",
        [("PARTNER_ADD_PROCESSING", "processPartnerAddsFromTelegramChatLogs")],
        False,
    ),
    (
        "[CONTRIBUTOR ADD EVENT]",
        [
            (
                "CONTRIBUTOR_ADD_PROCESSING",
                "processContributorAddsFromTelegramChatLogs",
            ),
            ("ONBOARDING_INVITATION", "sendOnboardingInvitation"),
        ],
        False,
    ),
    (
        "[CREDENTIALING ATTESTATION EVENT]",
        [("CREDENTIALING_ATTESTATION", "process_attestation_events")],
        False,
    ),
    (
        "[PARTNER CHECK-IN EVENT]",
        [("PARTNER_CHECK_IN_PROCESSING", "processPartnerCheckInsFromTelegramChatLogs")],
        False,
    ),
    (
        "[REPACKAGING SETTLEMENT EVENT]",
        [
            ("POST_REPACKAGING_CLEANUP", "processPostRepackagingCleanup"),
        ],
        True,
    ),  # depletes/adds inventory via signed rows appended to 'offchain transactions';
    # 'offchain asset location' is a derived view and must never be written directly
    # (see agroverse-inventory#18 — direct writes there broke it to #REF!)
    (
        "[ASSET RECEIPT EVENT]",
        [("ASSET_RECEIPT_PROCESSING", "processAssetReceiptsFromTelegramChatLogs")],
        True,
    ),
    # Self-serve program onboarding (step 1). Scanner appends a PENDING row to the
    # `Program Registrations` tab; a governor approves in step 2 before provisioning.
    # Spec: agentic_ai_context/PROGRAM_PARTNER_ONBOARDING.md.
    (
        "[PROGRAM REGISTRATION REQUEST]",
        [
            (
                "PROGRAM_REGISTRATION_PROCESSING",
                "processProgramRegistrationsFromTelegramChatLogs",
            )
        ],
        False,
    ),
    # Review events — processed by the GAS processApprovalRejections webhook
    (
        "[CONTRIBUTION REVIEW EVENT]",
        [("REVIEW_PROCESSING", "processApprovalRejections")],
        False,
    ),
    # Currency definition — defines a QR-ready serializable currency in the Currencies tab
    (
        "[CURRENCY DEFINITION EVENT]",
        [("CURRENCY_DEFINITION", "processCurrencyDefinitionsFromTelegramChatLogs")],
        False,
    ),
    # White-label design events — deduped via Design Events tab, processed by GAS
    ("[DESIGN UPLOAD EVENT]", [("DESIGN_PROCESSING", "processDesignEvents")], False),
    (
        "[DESIGN ORDER EVENT]",
        [("DESIGN_ORDER_PROCESSING", "processDesignOrderEvents")],
        False,
    ),
    # Governor-only: links a Sunmint [TREE PLANTING EVENT] submission to a sold Agroverse QR code.
    # Handler (tokenomics process_tree_planting_link.js) has its own cron fallback + real governor
    # enforcement — this entry is purely a latency optimization, same as every other row here.
    # Spec: agentic_ai_context/plans/SUNMINT_TREE_QR_LINKING_PLAN.md (PR5).
    (
        "[TREE PLANTING REJECT EVENT]",
        [
            ("TREE_PLANTING_REJECT", "processTreePlantingLinksFromTelegramChatLogs"),
        ],
        False,
    ),
    (
        "[TREE PLANTING LINK EVENT]",
        [
            ("TREE_PLANTING_LINK", "processTreePlantingLinksFromTelegramChatLogs"),
        ],
        False,
    ),
    # Farmer-submitted plain tree planting event (site index page -> [TREE PLANTING EVENT]).
    # GAS handler (tokenomics process_tree_planting_telegram_logs.js) scans Telegram Chat Logs,
    # dedups by message/file ID, appends to the SunMint Tree Planting tab (the tree index
    # builder reads this tab). Same latency-optimization pattern as every other row.
    (
        "[TREE PLANTING EVENT]",
        [
            ("TREE_PLANTING_PROCESSING", "processTreePlantingTelegramLogs"),
            # ADDITIVE (CRF_ANAPU_SUNMINT_COHORT_PROPOSAL.md SS11.5): also mirror CFR-origin
            # plantings into the private `cfr program` sheet. `dispatch_event` fires EVERY
            # target in a matched entry, so this MUST be appended -- never replace the
            # SunMint target above, or the public SunMint Tree Planting tab goes dark.
            (
                "CFR_PROGRAM_REGISTRATION_PROCESSING",
                "processCfrProgramSubmissionsFromTelegramChatLogs",
            ),
        ],
        False,
    ),
    # Farmer-submitted tree growth monitoring measurement (photo + calibration card).
    # GAS handler mirrors photos to TrueSightDAO/sunmint images/growth/, the GitHub Action
    # runs PM002 analysis and commits analysis.json; handler appends the measurement row
    # (Tree Growth Measurements tab), writes per-tree JSON history, logs to Telegram Chat Logs.
    (
        "[TREE GROWTH MONITORING EVENT]",
        [
            (
                "TREE_GROWTH_MONITORING",
                "processTreeGrowthMonitoringFromTelegramChatLogs",
            ),
            # ADDITIVE (SS11.5): mirror CFR-origin measurements into the private sheet too.
            # Keep the SunMint target above -- never replace it.
            (
                "CFR_PROGRAM_REGISTRATION_PROCESSING",
                "processCfrProgramSubmissionsFromTelegramChatLogs",
            ),
        ],
        False,
    ),
    # Farmer-submitted geotagged plot boundary evidence (photos/videos of boundary markers).
    # GAS handler (to be added: process_farm_boundary_telegram_logs) mirrors media to
    # TrueSightDAO/sunmint images/<plot_id>/, the extraction script (sunmint/scripts/extract_plot_gps.py)
    # builds the approx hull polygon, and the backend upserts the farm + plot row in the SunMint
    # Farms sheet (new farm name -> auto-create farm record, per SUNMINT_BOUNDARY_SUBMISSION_PLAN rule 4).
    (
        "[FARM BOUNDARY EVIDENCE EVENT]",
        [
            (
                "FARM_BOUNDARY_EVIDENCE",
                "processFarmBoundaryEvidenceFromTelegramChatLogs",
            ),
            # ADDITIVE (SS11.5): mirror CFR-origin plot-boundary evidence into the private
            # sheet (plot registrations tab). Keep the SunMint target above -- never replace it.
            (
                "CFR_PROGRAM_REGISTRATION_PROCESSING",
                "processCfrProgramSubmissionsFromTelegramChatLogs",
            ),
        ],
        False,
    ),
    # MEDIA RETRACTION EVENT - invalidate boundary media (3-tier: farmer/lead, governor, sentinel).
    # Soft-invalidate: keep the row, set invalidated_at/by/reason/source, drop the item's GPS from
    # the convex hull, recalculate the plot polygon, regenerate plots/index.geojson.
    # See plans/SUNMINT_MEDIA_INVALIDATION_DESIGN.md (agentic_ai_context).
    (
        "[MEDIA RETRACTION EVENT]",
        [
            (
                "MEDIA_RETRACTION",
                "processMediaRetractionFromTelegramChatLogs",
            ),
        ],
        False,
    ),
    # PLOT INVALIDATION EVENT - mark a PLOT invalid (governor/sentinel ONLY, strict allowlist gate
    # enforced server-side in the GAS handler). Sets Plots row Status -> invalid + invalidated_by/
    # reason/at columns, pings plots-index rebuild so the plot vanishes from plots/index.geojson +
    # dropdown. See plans/SUNMINT_PLOT_FIRST_MODEL.md (agentic_ai_context).
    (
        "[PLOT INVALIDATION EVENT]",
        [
            (
                "PLOT_INVALIDATION",
                "processPlotInvalidationFromTelegramChatLogs",
            ),
        ],
        False,
    ),
    # Reservation \u2014 buyer paid cash, goods held. Books the cash leg only + sets QR RESERVED.
    # SETTLEMENT is listed FIRST deliberately: the two tags are distinct strings, but keeping the
    # derived tag ahead of its base tag mirrors the other paired rows and makes precedence obvious.
    # Spec: agentic_ai_context/RESERVATION_EVENT_SPEC.md.
    (
        "[RESERVATION SETTLEMENT EVENT]",
        [
            (
                "RESERVATION_SETTLEMENT_PROCESSING",
                "processReservationSettlementTelegramLogs",
            )
        ],
        True,
    ),  # enqueue inventory snapshot \u2014 settlement books the inventory \u22121 offchain asset location
    (
        "[RESERVATION EVENT]",
        [("RESERVATION_PROCESSING", "processReservationTelegramLogs")],
        False,
    ),
    # Payout disbursement (CRF_ANAPU_SUNMINT_COHORT_PROPOSAL.md SS12.7 Q3a).
    # Books no inventory row (a payout is a liability discharge, not a stock move),
    # so enqueue_inventory is False. The GAS action name is the contract Q3b must
    # implement; until that sink exists + the webhook env var is set, dispatch_event
    # logs "no webhook URL ... GAS cron will process" and degrades gracefully.
    (
        "[PAYOUT EVENT]",
        [("PAYOUT_PROCESSING", "processPayoutEventsFromTelegramChatLogs")],
        False,
    ),
    # Payout REGISTRATION (CRF_ANAPU_SUNMINT_COHORT_PROPOSAL.md SS11): a planter
    # DECLARING the PIX key to be paid at -- the sibling of [PAYOUT EVENT] (the
    # receipt of a transfer, SS12). Books no inventory row (a recipient
    # declaration, not a stock move). The GAS action runs on the shared payout
    # deployment; a dedicated DAO_PROTOCOL_WEBHOOK_PAYOUT_REGISTRATION_PROCESSING
    # env var (see _WEBHOOK_FALLBACK_ENV_KEYS) lets Ops point the two tags at
    # independently-deployed versions later.
    (
        "[PAYOUT REGISTRATION]",
        [
            (
                "PAYOUT_REGISTRATION_PROCESSING",
                "processPayoutRegistrationsFromTelegramChatLogs",
            )
        ],
        False,
    ),
    # Plot financing - a cash ADVANCE from the DAO that finances N trees on a SunMint plot.
    # Mints N 'Cacao Tree Planted - Unassigned' pool units on main and seeds the SunMint Plots
    # 'Contributor Name' registry (col T). Books a pool inventory literal, not a physical stock
    # move, so enqueue_inventory is False (same as [TREE PLANTING EVENT]). Spec:
    # agentic_ai_context/plans/SUNMINT_FARMER_SETTLEMENT_AND_BATCH_LINK_PLAN.md.
    (
        "[PLOT FINANCING EVENT]",
        [
            (
                "PLOT_FINANCING_PROCESSING",
                "processPlotFinancingEventsFromTelegramChatLogs",
            )
        ],
        False,
    ),
]


# A brand-new event tag should work the moment it ships, even before Ops sets a
# dedicated webhook env var: several tags share ONE GAS deployment (`?action=`
# selects the job), so allow an ordered fallback. The first key with a URL wins.
# Set the dedicated key to decouple the deployments later.
_WEBHOOK_FALLBACK_ENV_KEYS: dict = {
    "PAYOUT_REGISTRATION_PROCESSING": ("PAYOUT_PROCESSING",),
}


def _webhook_env_keys(env_key: str) -> list:
    """Ordered candidate env keys for a route: the primary, then any fallbacks."""
    return [env_key, *_WEBHOOK_FALLBACK_ENV_KEYS.get(env_key, ())]


def _webhook_url(env_key: str) -> str:
    for key in _webhook_env_keys(env_key):
        url = os.environ.get(f"DAO_PROTOCOL_WEBHOOK_{key}", "").strip()
        if url:
            return url
    return ""


def _natively_handled(results) -> set[str]:
    """GAS actions performed natively for this event (an ``on`` flow that succeeded)."""
    handled: set[str] = set()
    for r in results or []:
        if getattr(r, "mode", None) == MODE_ON and getattr(r, "status", None) in (
            SUCCEEDED,
            DUPLICATE,
        ):
            spec = _native_base.REGISTRY.get(r.flow)
            if spec is not None:
                handled.update(spec.replaces_actions)
    return handled


def dispatch_event(text: str, intake=None, claimed: tuple = (), submitter=None) -> None:
    text = text or ""
    # KAN-281 unit 2: give a natively-ported flow first refusal on this event.
    # `run_for_event` returns an empty list when the flow registry is empty or
    # every flow's mode is `off`, and it swallows+reports anything a handler
    # raises -- so every line below is reached exactly as it was before this
    # call existed. The Apps Script ping remains the fallback, never the victim.
    # KAN-280: an `on` flow that succeeded replaces its GAS webhook targets, which
    # are then skipped below; a failed or deferred flow leaves them firing.
    handled: set[str] = set()
    try:
        kwargs: dict = {}
        if intake is not None:
            kwargs.update(intake=intake, claimed=tuple(claimed))
        if submitter is not None:
            # KAN-311: the signature-VERIFIED signer, for flows whose authority
            # checks must never trust a name or email typed into the message.
            kwargs["submitter"] = submitter
        results = run_for_event(text, **kwargs)
        handled = _natively_handled(results)
    except Exception:
        # The runner swallows its own failures (and reports them); this is the
        # belt-and-braces boundary so a broken native path can never cost the
        # Apps Script ping. An event is never lost to a broken port.
        logger.exception("dispatch: native runner raised -- continuing to the Apps Script ping")
    for tags, targets, enqueue_inventory in ROUTING:
        tag_tuple = tags if isinstance(tags, tuple) else (tags,)
        if any(tag in text for tag in tag_tuple):
            for env_key, action in targets:
                if action in handled:
                    logger.info("dispatch: %s handled natively -- not pinging Apps Script", action)
                    continue
                url = _webhook_url(env_key)
                if not url:
                    logger.warning(
                        "no webhook URL for %s (set DAO_PROTOCOL_WEBHOOK_%s) — GAS cron will process",
                        action,
                        env_key,
                    )
                    continue
                # Onboarding invitation needs extra params beyond just ?action=
                if env_key == "ONBOARDING_INVITATION":
                    secret = os.environ.get(
                        "DAO_PROTOCOL_WEBHOOK_EMAIL_VERIFICATION_SECRET", ""
                    ).strip()
                    params = {
                        "action": action,
                        "secret": secret,
                        "email": _extract_field(text, "Contributor Email") or "",
                        "contributor_name": _extract_field(text, "Contributor Name") or "",
                        "inviter_name": _extract_field(text, "Governor Name") or "",
                        "inviter_email": _extract_field(text, "Governor Email") or "",
                    }
                    webhook_trigger.trigger_with_params(url, params, description=action)
                else:
                    webhook_trigger.trigger(url, action)
            if enqueue_inventory:
                # Rails enqueues AgroverseInventorySnapshotPublishWorker after a ledger webhook
                # succeeds (refresh the public inventory JSON). It's a GET ?action=&token=.
                inventory_snapshot.publish()
            if lineage_sync.wants_sync(text):
                # The webhooks above have returned, so the QR rows are updated; rebuild
                # lineage-assets qrs/ now instead of waiting for its (late) cron.
                lineage_sync.request_sync()
            return  # first-match-wins (Rails if/elsif)
    logger.info("dispatch: no event-tag routing matched")
