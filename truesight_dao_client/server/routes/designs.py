"""KAN-327 -- serve customer label designs privately through Edgar.

TrueSightDAO/agroverse-designs became a PRIVATE repo (Gary, 2026-12-26), so the
``raw.githubusercontent.com`` image URLs stored inside each design JSON no longer load
and the folder listing is no longer world-readable. These two routes restore exactly
what the white-label page needs, scoped to the signed-in customer:

* ``POST /dao/designs/list`` -- the CALLER's own designs, from a signed request body.
* ``GET  /dao/designs/image/{eh}/{design_id}.png`` -- the PNG itself, reachable only
  through a short-lived HMAC-signed URL (so ``<img src>`` works without a signature
  header, but the URL cannot be guessed or shared forever).

The list returns ``image_path`` RELATIVE to Edgar (``/dao/designs/image/...``): Edgar sits
behind the krake_ng2 front door, so ``request.base_url`` is an internal address. The page
prefixes its own Edgar base URL.

Authority comes ONLY from the signature: the folder hash is derived from the signer's
ACTIVE Contributors Digital Signatures row (``dao._resolve_submitter``), never from an
email typed into the request. Both routes fail closed (503) when
``designs_url_secret`` is unset -- without it no URL can be signed, and an unsigned
image route would be a public read of a private repo.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import time
from datetime import datetime, timezone

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from ..config import get_settings
from ..crypto import verify
from ..services import github_upload
from .dao import _ACAO, _extract_field, _resolve_submitter

logger = logging.getLogger("dao_protocol.designs")

router = APIRouter()

_DESIGNS_OWNER = "TrueSightDAO"
_DESIGNS_REPO = "agroverse-designs"

# Lifetime of a minted image URL (seconds) and the accepted clock skew for the
# signed request Timestamp (replay window).
_URL_TTL_S = 3600
_TIMESTAMP_SKEW_S = 600

# `eh` is sha256(lowercase email) as lowercase hex; `design_id` is a filename stem.
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_DESIGN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")


def _secret() -> str:
    """The HMAC secret for signed design URLs. Empty -> both routes 503."""
    return (get_settings().designs_url_secret or "").strip()


def _error(status_code: int, message: str) -> JSONResponse:
    """Error shape shared by both routes (always carries the CORS header)."""
    return JSONResponse(
        {"status": "error", "error": message},
        status_code=status_code,
        headers=_ACAO,
    )


def _sign(eh: str, design_id: str, exp: int, secret: str) -> str:
    """HMAC-SHA256(secret, "<eh>/<design_id>:<exp>") as hex."""
    payload = f"{eh}/{design_id}:{exp}".encode()
    return hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()


def signed_image_path(eh: str, design_id: str, secret: str, now: float | None = None) -> str:
    """Site-relative signed URL path for one design PNG."""
    exp = int(now if now is not None else time.time()) + _URL_TTL_S
    return (
        f"/dao/designs/image/{eh}/{design_id}.png?exp={exp}&sig={_sign(eh, design_id, exp, secret)}"
    )


def _parse_timestamp(value: str | None) -> float | None:
    """ISO-8601 -> epoch seconds. Returns None when unparseable or missing."""
    if not value:
        return None
    raw = value.strip()
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _shape_design(meta: dict, design_id: str, eh: str, secret: str) -> dict:
    """Project one stored design JSON onto the list response row.

    Legacy JSON may carry only ``image_url`` (a raw.githubusercontent URL that cannot
    load from a private repo); we ignore whatever URL it stored and ALWAYS mint a fresh
    signed one, so old and new rows are served identically.
    """
    orders = meta.get("orders")
    return {
        "design_id": str(meta.get("design_id") or design_id),
        "filename": str(meta.get("filename") or ""),
        "created_at": str(meta.get("created_at") or ""),
        "dimensions": str(meta.get("dimensions") or ""),
        "orders": orders if isinstance(orders, list) else [],
        "image_path": signed_image_path(eh, design_id, secret),
    }


@router.post("/dao/designs/list")
async def list_designs(request: Request) -> JSONResponse:
    """The signed-in customer's own designs, newest first.

    Body is a dao-client signed block whose payload is ``[DESIGNS LIST REQUEST]`` with a
    ``Timestamp``. The customer's identity is taken from the signature only -- the email
    is never read from, echoed in, or logged by this route.
    """
    secret = _secret()
    if not secret:
        return _error(503, "designs listing is not configured")

    try:
        form = await request.form()
    except Exception:  # noqa: BLE001 -- non-form body
        form = {}
    text = str(form.get("text") or "").strip()

    try:
        result = verify.verify(text)
    except verify.VerificationError as exc:
        return _error(401, str(exc) or "signature verification failed")
    except Exception:  # noqa: BLE001 -- any malformed signed block
        return _error(401, "signature verification failed")
    if not result or not result.get("success"):
        return _error(401, "signature verification failed")

    sent_at = _parse_timestamp(_extract_field(text, "Timestamp"))
    if sent_at is None or abs(time.time() - sent_at) > _TIMESTAMP_SKEW_S:
        return _error(401, "request timestamp is missing or too old")

    submitter = _resolve_submitter(result)
    if submitter is None or not submitter.email:
        return _error(403, "no ACTIVE digital signature for this request")

    eh = hashlib.sha256(submitter.email.encode()).hexdigest()
    designs = await run_in_threadpool(_load_designs, eh, secret)
    return JSONResponse({"status": "ok", "designs": designs}, headers=_ACAO)


def _load_designs(eh: str, secret: str) -> list[dict]:
    """Read every design JSON in designs/<eh>/ (blocking GitHub calls; run in a thread)."""
    entries = github_upload.list_design_directory(_DESIGNS_OWNER, _DESIGNS_REPO, f"designs/{eh}")
    designs: list[dict] = []
    for entry in entries if isinstance(entries, list) else []:
        name = str(entry.get("name") or "") if isinstance(entry, dict) else ""
        if not name.endswith(".json"):
            continue
        design_id = name[: -len(".json")]
        if not _DESIGN_ID_RE.match(design_id):
            continue
        raw = github_upload.get_file_content(_DESIGNS_OWNER, _DESIGNS_REPO, f"designs/{eh}/{name}")
        if not raw:
            continue
        try:
            meta = json.loads(raw.decode("utf-8"))
        except Exception:  # noqa: BLE001 -- an unreadable row must not break the list
            logger.warning("designs: unparseable design JSON for %s", design_id)
            continue
        if not isinstance(meta, dict):
            continue
        designs.append(_shape_design(meta, design_id, eh, secret))

    # Newest first. created_at is ISO-8601 UTC, so lexical order is chronological;
    # design_id breaks ties so the response is stable across requests.
    designs.sort(key=lambda d: (d["created_at"], d["design_id"]), reverse=True)
    return designs


@router.get("/dao/designs/image/{eh}/{design_id}.png")
async def design_image(eh: str, design_id: str, exp: str = "", sig: str = "") -> Response:
    """Stream one design PNG, authorised solely by the signed query string."""
    secret = _secret()
    if not secret:
        return _error(503, "design images are not configured")

    if not _HEX64_RE.match(eh or ""):
        return _error(403, "forbidden")
    if not _DESIGN_ID_RE.match(design_id or ""):
        return _error(403, "forbidden")
    try:
        expiry = int(exp)
    except (TypeError, ValueError):
        return _error(403, "forbidden")
    if expiry < int(time.time()):
        return _error(403, "link expired")
    expected = _sign(eh, design_id, expiry, secret)
    if not sig or not hmac.compare_digest(sig, expected):
        return _error(403, "forbidden")

    data = await run_in_threadpool(
        github_upload.get_raw_file, _DESIGNS_OWNER, _DESIGNS_REPO, f"designs/{eh}/{design_id}.png"
    )
    if not data:
        return _error(404, "design image not found")

    return Response(
        content=data,
        media_type="image/png",
        headers={"Cache-Control": "private, max-age=3600", **_ACAO},
    )
