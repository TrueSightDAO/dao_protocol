"""Ask lineage-assets to rebuild its QR cache right after an event that changes a QR row.

truesight.me/qr/?id=<qr> reads lineage-assets ``qrs/<qr>.json``. The
``sync-lineage-assets.yml`` workflow that writes those files has a 30-minute cron,
but GitHub runs scheduled workflows late or skips them: on 2026-12-26 the gaps were
2-4 hours, so a bar sold at 03:18 UTC was still missing from its provenance page an
hour later. Tree links already request a run (``certificates/tree_certificate.py``);
this does the same after a sale, a QR update or a new QR batch.

``repository_dispatch`` needs only Contents: write on DAO_PROTOCOL_GITHUB_PAT
(``workflow_dispatch`` would need Actions: write, which that PAT lacks). The workflow
runs one at a time (concurrency group) and commits only when the cache changed, so an
extra request costs at most an idle run. Best effort: this never raises.

Gate: ``DAO_PROTOCOL_LINEAGE_SYNC`` (default ``on``; ``off`` disables).
"""

from __future__ import annotations

import logging
import os

import requests

from ..config import get_settings

logger = logging.getLogger("dao_protocol.lineage_sync")

MODE_ENV = "DAO_PROTOCOL_LINEAGE_SYNC"
ASSETS_REPO = "TrueSightDAO/lineage-assets"
SYNC_EVENT = "sync-lineage-assets"
API = "https://api.github.com"

# Events whose processing changes an `Agroverse QR codes` row that qrs/*.json mirrors.
TAGS = ("[SALES EVENT]", "[QR CODE UPDATE EVENT]", "[BATCH QR CODE REQUEST]")


def enabled() -> bool:
    return os.environ.get(MODE_ENV, "on").strip().lower() != "off"


def wants_sync(text: str) -> bool:
    return any(tag in (text or "") for tag in TAGS)


def request_sync() -> bool:
    """Fire the repository_dispatch. True on HTTP 204; False (logged) otherwise."""
    if not enabled():
        logger.info("lineage sync skipped: %s=off", MODE_ENV)
        return False
    try:
        token = (get_settings().github_pat or "").strip()
    except Exception:  # noqa: BLE001 -- a config failure must not break dispatch
        logger.exception("lineage sync: settings unavailable")
        return False
    if not token:
        logger.warning("lineage sync skipped: DAO_PROTOCOL_GITHUB_PAT is not configured")
        return False
    try:
        r = requests.post(
            f"{API}/repos/{ASSETS_REPO}/dispatches",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
            json={"event_type": SYNC_EVENT},
            timeout=30,
        )
    except requests.RequestException as exc:
        logger.warning("lineage sync dispatch failed: %s", exc)
        return False
    if r.status_code != 204:
        logger.warning("lineage sync dispatch HTTP %s", r.status_code)
        return False
    logger.info("lineage sync requested")
    return True
