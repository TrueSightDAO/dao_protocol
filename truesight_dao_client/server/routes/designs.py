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

import base64
import hashlib
import hmac
import io
import json
import logging
import os
import re
import time
from datetime import datetime, timezone

import requests
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from ..config import get_settings
from ..crypto import verify
from ..jobs import queue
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


# KAN-329: companion files saved by the studio next to <id>.png, for re-editing:
# <id>.bg.png (the clean background) and <id>.layers.json (editor layers + cacao).
_FILE_RE = re.compile(r"^([A-Za-z0-9_-]{1,80})\.(bg\.png|layers\.json)$")
_CACAO = ("70%", "81%")


def _sign_file(eh: str, name: str, exp: int, secret: str) -> str:
    """HMAC-SHA256(secret, "file:<eh>/<name>:<exp>") as hex (distinct from image sigs)."""
    payload = f"file:{eh}/{name}:{exp}".encode()
    return hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()


def signed_file_path(eh: str, name: str, secret: str, now: float | None = None) -> str:
    """Site-relative signed URL path for one companion file."""
    exp = int(now if now is not None else time.time()) + _URL_TTL_S
    return f"/dao/designs/file/{eh}/{name}?exp={exp}&sig={_sign_file(eh, name, exp, secret)}"


def _shape_design(
    meta: dict, design_id: str, eh: str, secret: str, names: frozenset = frozenset()
) -> dict:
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
        "cacao": meta.get("cacao") if meta.get("cacao") in _CACAO else "",
        "background_path": (
            signed_file_path(eh, f"{design_id}.bg.png", secret)
            if f"{design_id}.bg.png" in names
            else None
        ),
        "layers_path": (
            signed_file_path(eh, f"{design_id}.layers.json", secret)
            if f"{design_id}.layers.json" in names
            else None
        ),
    }


async def _form_text(request: Request) -> str:
    """The signed block from the form field ``text`` ('' for a non-form body)."""
    try:
        form = await request.form()
    except Exception:  # noqa: BLE001 -- non-form body
        form = {}
    return str(form.get("text") or "").strip()


def _authenticate(text: str):
    """(submitter, None) for a valid, fresh, ACTIVE-signer request; else (None, error)."""
    try:
        result = verify.verify(text)
    except verify.VerificationError as exc:
        return None, _error(401, str(exc) or "signature verification failed")
    except Exception:  # noqa: BLE001 -- any malformed signed block
        return None, _error(401, "signature verification failed")
    if not result or not result.get("success"):
        return None, _error(401, "signature verification failed")

    sent_at = _parse_timestamp(_extract_field(text, "Timestamp"))
    if sent_at is None or abs(time.time() - sent_at) > _TIMESTAMP_SKEW_S:
        return None, _error(401, "request timestamp is missing or too old")

    submitter = _resolve_submitter(result)
    if submitter is None or not submitter.email:
        return None, _error(403, "no ACTIVE digital signature for this request")
    return submitter, None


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

    text = await _form_text(request)
    submitter, err = _authenticate(text)
    if err is not None:
        return err

    eh = hashlib.sha256(submitter.email.encode()).hexdigest()
    designs = await run_in_threadpool(_load_designs, eh, secret)
    return JSONResponse({"status": "ok", "designs": designs}, headers=_ACAO)


def _load_designs(eh: str, secret: str) -> list[dict]:
    """Read every design JSON in designs/<eh>/ (blocking GitHub calls; run in a thread)."""
    entries = github_upload.list_design_directory(_DESIGNS_OWNER, _DESIGNS_REPO, f"designs/{eh}")
    designs: list[dict] = []
    entries = entries if isinstance(entries, list) else []
    from .design_gallery import publications_for  # noqa: PLC0415 -- avoids an import cycle

    publications = publications_for(eh) if entries else {}
    names = frozenset(str(e.get("name") or "") for e in entries if isinstance(e, dict))
    for entry in entries:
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
        row = _shape_design(meta, design_id, eh, secret, names)
        row["publication"] = publications.get(row["design_id"])
        designs.append(row)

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


@router.get("/dao/designs/file/{eh}/{name}")
async def design_file(eh: str, name: str, exp: str = "", sig: str = "") -> Response:
    """Stream a studio companion file (<id>.bg.png / <id>.layers.json), signed URL only."""
    secret = _secret()
    if not secret:
        return _error(503, "design files are not configured")
    match = _FILE_RE.match(name or "")
    if not _HEX64_RE.match(eh or "") or not match:
        return _error(403, "forbidden")
    try:
        expiry = int(exp)
    except (TypeError, ValueError):
        return _error(403, "forbidden")
    if expiry < int(time.time()):
        return _error(403, "link expired")
    if not sig or not hmac.compare_digest(sig, _sign_file(eh, name, expiry, secret)):
        return _error(403, "forbidden")

    data = await run_in_threadpool(
        github_upload.get_raw_file, _DESIGNS_OWNER, _DESIGNS_REPO, f"designs/{eh}/{name}"
    )
    if not data:
        return _error(404, "design file not found")
    media = "image/png" if match.group(2) == "bg.png" else "application/json"
    return Response(
        content=data,
        media_type=media,
        headers={"Cache-Control": "private, max-age=3600", **_ACAO},
    )


# --------------------------------------------------------------------------- generate
# KAN-330: "Describe it" -- the customer describes a background and Nano Banana
# (gemini-2.5-flash-image) paints it. The image comes back as a data URL for the
# studio editor; nothing is stored until the customer saves their design through
# the normal signed upload. Text and logos are never drawn by the model: the
# wrapper forbids them, and the editor adds them on top.

_GEN_TAG = "[DESIGN GENERATE REQUEST]"
_GEN_MODEL = "gemini-2.5-flash-image"
_GEN_URL = f"https://generativelanguage.googleapis.com/v1beta/models/{_GEN_MODEL}:generateContent"
_GEN_WRAP = (
    " Flat artwork for a 2 x 4 inch portrait chocolate bar label, filling the whole frame"
    " edge to edge, print-ready, no text, no letters, no logos, no borders, no mockup,"
    " no product, just the artwork itself."
)
_PROMPT_MAX = 500
_BASE_MAX_BYTES = 6 * 1024 * 1024
_EDIT_WRAP = (
    "Edit this chocolate bar label artwork: {change}. Keep everything else the same:"
    " the composition, layout, colours, style and subject, unless the change asks"
    " otherwise. Keep it flat artwork filling the whole frame edge to edge, no text,"
    " no letters, no logos, no borders, no mockup, no product."
)
_QUOTA_TTL_S = 2 * 24 * 3600


class GenerationFailed(Exception):
    """A customer-facing reason the image could not be made."""


def _gemini_key() -> str:
    settings = get_settings()
    return (getattr(settings, "gemini_api_key", "") or os.environ.get("GEMINI_API_KEY", "")).strip()


def _limits() -> tuple[int, int]:
    settings = get_settings()
    return (
        int(getattr(settings, "designs_gen_daily_per_signer", 20)),
        int(getattr(settings, "designs_gen_daily_global", 300)),
    )


def _reserve(eh: str) -> tuple[list[str], int] | str:
    """Take one generation from today's per-signer and global budgets (UTC day).

    Returns (keys, remaining_for_signer), or a customer-facing message when a budget
    is spent. Raises when Redis is unreachable -- the caller fails closed.
    """
    conn = queue.connection()
    day = datetime.now(timezone.utc).strftime("%Y%m%d")
    keys = [f"designs:gen:{eh}:{day}", f"designs:gen:all:{day}"]
    per_signer, global_cap = _limits()
    mine = conn.incr(keys[0])
    everyone = conn.incr(keys[1])
    for k in keys:
        conn.expire(k, _QUOTA_TTL_S)
    if mine > per_signer or everyone > global_cap:
        _release(keys)
        if mine > per_signer:
            return (
                f"You have used today's {per_signer} image generations. Please try again tomorrow."
            )
        return "Image generation is busy today. Please try again tomorrow."
    return keys, per_signer - mine


def _release(keys: list[str]) -> None:
    """Give back a reserved generation (failed call). Never raises."""
    try:
        conn = queue.connection()
        for k in keys:
            conn.decr(k)
    except Exception:  # noqa: BLE001 -- best effort
        logger.warning("designs: could not release a generation reservation")


def _to_label_png(raw: bytes) -> bytes:
    """Centre-crop to 1:2 portrait and resize to exactly 600x1200 PNG."""
    from PIL import Image

    img = Image.open(io.BytesIO(raw)).convert("RGB")
    w, h = img.size
    if w * 2 > h:  # too wide: crop the sides
        cw = h // 2
        img = img.crop(((w - cw) // 2, 0, (w - cw) // 2 + cw, h))
    else:  # too tall: crop top and bottom
        ch = w * 2
        img = img.crop((0, (h - ch) // 2, w, (h - ch) // 2 + ch))
    img = img.resize((600, 1200), Image.LANCZOS)
    out = io.BytesIO()
    img.save(out, format="PNG", optimize=True)
    return out.getvalue()


def _pad_to_9x16(raw: bytes) -> bytes:
    """Fit a 1:2 label into a 9:16 frame for editing, without drift.

    The label is scaled to 1344px tall (672 wide) and centred on a 768x1344 canvas
    whose side margins are a blurred stretch of the label. The model edits at 9:16;
    _to_label_png then crops the centre 1:2 back out -- the same 672-wide region --
    so repeated edits do not eat into the edges.
    """
    from PIL import Image, ImageFilter

    img = Image.open(io.BytesIO(raw)).convert("RGB").resize((672, 1344), Image.LANCZOS)
    canvas = img.resize((768, 1344), Image.LANCZOS).filter(ImageFilter.GaussianBlur(24))
    canvas.paste(img, (48, 0))
    out = io.BytesIO()
    canvas.save(out, format="PNG")
    return out.getvalue()


def _generate(prompt: str, key: str, base: bytes | None = None) -> bytes:
    """One Nano Banana call -> a 600x1200 label PNG. Raises GenerationFailed.

    With ``base`` (the current label background) the call EDITS that image per the
    prompt instead of painting a new one.
    """
    if base is None:
        parts = [{"text": prompt + _GEN_WRAP}]
    else:
        padded = base64.b64encode(_pad_to_9x16(base)).decode("ascii")
        parts = [
            {"inlineData": {"mimeType": "image/png", "data": padded}},
            {"text": _EDIT_WRAP.format(change=prompt)},
        ]
    body = {
        "contents": [{"parts": parts}],
        "generationConfig": {
            "responseModalities": ["IMAGE"],
            "imageConfig": {"aspectRatio": "9:16"},
        },
    }
    try:
        resp = requests.post(_GEN_URL, headers={"x-goog-api-key": key}, json=body, timeout=120)
    except requests.RequestException as exc:
        logger.warning("designs: image service unreachable: %s", type(exc).__name__)
        raise GenerationFailed("The image service is unavailable. Please try again.") from exc
    if resp.status_code != 200:
        logger.warning("designs: image service returned %s", resp.status_code)
        raise GenerationFailed("The image service is unavailable. Please try again.")
    try:
        data = resp.json()
    except ValueError as exc:
        raise GenerationFailed("The image service is unavailable. Please try again.") from exc
    candidates = data.get("candidates") or [{}]
    parts = ((candidates[0] or {}).get("content") or {}).get("parts") or []
    for part in parts:
        inline = (part or {}).get("inlineData") or (part or {}).get("inline_data") or {}
        if inline.get("data"):
            try:
                return _to_label_png(base64.b64decode(inline["data"]))
            except Exception as exc:  # noqa: BLE001 -- undecodable image
                raise GenerationFailed(
                    "We couldn't make an image from that description. Try rewording it."
                ) from exc
    raise GenerationFailed("We couldn't make an image from that description. Try rewording it.")


@router.post("/dao/designs/generate")
async def generate_background(request: Request) -> JSONResponse:
    """Paint a label background from the customer's description (signed request).

    Body: a dao-client signed ``[DESIGN GENERATE REQUEST]`` with ``Timestamp`` and a
    one-line ``Prompt`` (at most 500 characters). Limits: per signer and overall per
    UTC day (settings). The prompt and the email are never logged.
    """
    key = _gemini_key()
    if not key:
        return _error(503, "image generation is not configured")

    try:
        form = await request.form()
    except Exception:  # noqa: BLE001 -- non-form body
        form = {}
    text = str(form.get("text") or "").strip()
    if _GEN_TAG not in text:
        return _error(400, "not a design generate request")
    submitter, err = _authenticate(text)
    if err is not None:
        return err

    prompt = (_extract_field(text, "Prompt") or "").strip()
    if not prompt:
        return _error(400, "Please describe the background you want.")
    if len(prompt) > _PROMPT_MAX:
        return _error(400, f"Please keep the description under {_PROMPT_MAX} characters.")

    # Edit mode: the current background travels as the "base" file, bound to the
    # signature by its SHA-256 in the signed text.
    base = None
    base_sha = (_extract_field(text, "Base Image SHA256") or "").strip().lower()
    if base_sha:
        upload = form.get("base")
        data = await upload.read() if upload is not None and hasattr(upload, "read") else b""
        if not data:
            return _error(400, "The current background is missing. Please try again.")
        if len(data) > _BASE_MAX_BYTES:
            return _error(400, "The current background is too large to adjust.")
        if hashlib.sha256(data).hexdigest() != base_sha:
            return _error(400, "The background does not match the signed request.")
        try:
            from PIL import Image

            Image.open(io.BytesIO(data)).verify()
        except Exception:  # noqa: BLE001 -- not an image
            return _error(400, "The current background is not an image.")
        base = data

    eh = hashlib.sha256(submitter.email.encode()).hexdigest()
    try:
        reserved = await run_in_threadpool(_reserve, eh)
    except Exception:  # noqa: BLE001 -- no budget tracking -> no spending
        logger.warning("designs: generation budget store unavailable", exc_info=True)
        return _error(503, "Image generation is temporarily unavailable. Please try again.")
    if isinstance(reserved, str):
        return _error(429, reserved)
    keys, remaining = reserved

    try:
        png = await run_in_threadpool(_generate, prompt, key, base)
    except GenerationFailed as exc:
        await run_in_threadpool(_release, keys)
        return _error(502, str(exc))
    except Exception:  # noqa: BLE001
        await run_in_threadpool(_release, keys)
        logger.warning("designs: image generation failed", exc_info=True)
        return _error(502, "The image service is unavailable. Please try again.")

    logger.info(
        "designs: %s a background (prompt %d chars, %d left today)",
        "adjusted" if base is not None else "generated",
        len(prompt),
        remaining,
    )
    return JSONResponse(
        {
            "status": "ok",
            "image": "data:image/png;base64," + base64.b64encode(png).decode("ascii"),
            "remaining_today": remaining,
        },
        headers=_ACAO,
    )
