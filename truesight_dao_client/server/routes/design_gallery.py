"""KAN-332 -- the opt-in public gallery of customer label designs.

A customer may publish one of their own designs to the public gallery on
agroverse.shop/white-label, credited to a display name they choose (never their email).
A governor reviews it first; only approved designs are public. The owner can unpublish
at any time and it leaves the gallery at once.

State lives in ONE small file in the private designs repo, ``public/index.json``::

    {"v": 1, "designs": {"<design_id>": {"eh": ..., "display_name": ..., "occasion": ...,
        "status": "pending" | "approved" | "rejected", "requested_at": ...,
        "reviewed_at": ..., "has_bg": bool, "has_layers": bool}}}

Writes are read-modify-write with the file's sha, retried when another write lands
first. The design files never move: public routes stream them from the owner's folder,
but only for approved designs, and never reveal the folder (email hash).

Routes (all CORS ``*``):

* ``POST /dao/designs/publish`` -- signed ``[DESIGN PUBLISH EVENT]`` by the owner.
* ``POST /dao/designs/review`` -- signed ``[DESIGN REVIEW EVENT]`` by a governor.
* ``POST /dao/designs/pending`` -- signed ``[DESIGNS PENDING REQUEST]``, governors only.
* ``GET  /dao/designs/public`` -- approved designs, newest first (no auth).
* ``GET  /dao/designs/public/{design_id}.png|.bg.png|.layers.json`` -- approved only.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from datetime import datetime, timezone

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from ..services import github_upload
from . import designs as d
from .dao import _ACAO

logger = logging.getLogger("dao_protocol.design_gallery")

router = APIRouter()

INDEX_PATH = "public/index.json"
_BRANCH = "main"
_WRITE_ATTEMPTS = 4
_CACHE_TTL_S = 60

PUBLISH_TAG = "[DESIGN PUBLISH EVENT]"
REVIEW_TAG = "[DESIGN REVIEW EVENT]"
PENDING_TAG = "[DESIGNS PENDING REQUEST]"

OCCASIONS = (
    "birthday",
    "anniversary",
    "wedding",
    "thank-you",
    "holiday",
    "retreat",
    "corporate",
    "other",
)
NAME_MAX = 40
_EMAILISH = re.compile(r"\S+@\S+\.\S+")
_PUBLIC_FILE_RE = re.compile(r"^([A-Za-z0-9_-]{1,80})\.(png|bg\.png|layers\.json)$")
_PAGE_MAX = 60

_cache: dict = {"at": 0.0, "index": None}


class Conflict(Exception):
    """A request that cannot apply to the index as it stands (customer-facing message)."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _empty() -> dict:
    return {"v": 1, "designs": {}}


def _parse(raw: bytes | None) -> dict:
    if raw is None:
        return _empty()
    index = json.loads(raw.decode("utf-8"))
    if not isinstance(index, dict) or not isinstance(index.get("designs"), dict):
        raise github_upload.GitHubUnavailable("gallery index is malformed")
    return index


def read_index(fresh: bool = False) -> dict:
    """The gallery index (cached for a minute unless ``fresh``). Raises on outage."""
    if not fresh and _cache["index"] is not None and time.time() - _cache["at"] < _CACHE_TTL_S:
        return _cache["index"]
    raw, _sha = github_upload.get_file_with_sha(d._DESIGNS_OWNER, d._DESIGNS_REPO, INDEX_PATH)
    index = _parse(raw)
    _cache.update(at=time.time(), index=index)
    return index


def update_index(mutate, message: str):
    """Apply ``mutate(index) -> result`` and write it back, retrying on a lost race."""
    for _attempt in range(_WRITE_ATTEMPTS):
        raw, sha = github_upload.get_file_with_sha(d._DESIGNS_OWNER, d._DESIGNS_REPO, INDEX_PATH)
        index = _parse(raw)
        result = mutate(index)
        data = json.dumps(index, indent=2, sort_keys=True).encode("utf-8")
        if github_upload.put_file_with_sha(
            d._DESIGNS_OWNER, d._DESIGNS_REPO, _BRANCH, INDEX_PATH, data, sha, message
        ):
            _cache.update(at=time.time(), index=index)
            return result
    raise github_upload.GitHubUnavailable("gallery index kept changing; gave up")


def publication_of(entry: dict) -> dict:
    """The owner-facing view of one index entry."""
    return {
        "status": entry.get("status"),
        "display_name": entry.get("display_name"),
        "occasion": entry.get("occasion"),
    }


def publications_for(eh: str) -> dict:
    """design_id -> owner view, for one owner. Never raises (the list must still load)."""
    try:
        index = read_index()
    except Exception:  # noqa: BLE001
        logger.warning("design_gallery: index unavailable for the owner's list")
        return {}
    return {
        k: publication_of(v)
        for k, v in index["designs"].items()
        if isinstance(v, dict) and v.get("eh") == eh
    }


def _field(text: str, label: str) -> str:
    """One header field, strictly on its own line.

    The shared dao field reader lets an EMPTY value run onto the next line (its
    whitespace match crosses the newline), so an empty artist name would come back
    as "- Occasion: ...". Here an empty value stays empty.
    """
    norm = re.sub(r"\r\n?", "\n", text or "")
    header = norm.split("\n--------", 1)[0]
    m = re.search(rf"(?im)^-[ \t]*{re.escape(label)}:[ \t]*(.*)$", header)
    return m.group(1).strip() if m else ""


def _clean_name(raw: str | None) -> str | None:
    name = " ".join((raw or "").split())
    if not name or len(name) > NAME_MAX or _EMAILISH.search(name):
        return None
    if any(ord(ch) < 32 for ch in name):
        return None
    return name


async def _signed(request: Request, tag: str):
    """(submitter, text, None) for a fresh, ACTIVE-signer request with ``tag``."""
    text = await d._form_text(request)
    if tag not in text:
        return None, text, d._error(400, "unexpected request type")
    submitter, err = d._authenticate(text)
    return submitter, text, err


def _owned_files(eh: str, design_id: str) -> set[str] | None:
    """Names of this design's files in the owner's folder; None if the PNG is missing."""
    entries = github_upload.list_design_directory(
        d._DESIGNS_OWNER, d._DESIGNS_REPO, f"designs/{eh}"
    )
    names = {
        str(e.get("name") or "")
        for e in (entries if isinstance(entries, list) else [])
        if isinstance(e, dict)
    }
    if f"{design_id}.png" not in names:
        return None
    return names


@router.post("/dao/designs/publish")
async def publish(request: Request) -> JSONResponse:
    """Publish (``Public: yes``) or unpublish (``Public: no``) one of the signer's designs.

    Publishing needs ``Display Name`` (shown publicly as the artist) and ``Occasion``.
    It goes to governor review; changing the name or occasion of an approved design
    sends it back to review. Unpublishing is immediate.
    """
    submitter, text, err = await _signed(request, PUBLISH_TAG)
    if err is not None:
        return err
    design_id = (_field(text, "Design ID") or "").strip()
    if not d._DESIGN_ID_RE.match(design_id):
        return d._error(400, "unknown design")
    public = (_field(text, "Public") or "").strip().lower()
    if public not in ("yes", "no"):
        return d._error(400, "Public must be yes or no")
    eh = hashlib.sha256(submitter.email.encode()).hexdigest()

    if public == "no":

        def remove(index):
            entry = index["designs"].get(design_id)
            if entry is None:
                return None
            if entry.get("eh") != eh:
                raise Conflict(403, "This design is not yours.")
            del index["designs"][design_id]
            return None

        try:
            await run_in_threadpool(update_index, remove, f"Unpublish design {design_id}")
        except Conflict as exc:
            return d._error(exc.status, exc.message)
        except Exception:  # noqa: BLE001
            logger.warning("design_gallery: unpublish failed", exc_info=True)
            return d._error(503, "The gallery is unavailable. Please try again.")
        logger.info("design_gallery: unpublished %s", design_id)
        return JSONResponse({"status": "ok", "publication": None}, headers=_ACAO)

    name = _clean_name(_field(text, "Display Name"))
    if name is None:
        return d._error(
            400, f"Please give an artist name of up to {NAME_MAX} characters (not an email)."
        )
    occasion = (_field(text, "Occasion") or "").strip().lower()
    if occasion not in OCCASIONS:
        return d._error(400, "Please choose an occasion.")

    names = await run_in_threadpool(_owned_files, eh, design_id)
    if names is None:
        return d._error(404, "That design was not found in your designs.")

    def upsert(index):
        entry = index["designs"].get(design_id)
        if entry is not None and entry.get("eh") != eh:
            raise Conflict(403, "This design is not yours.")
        unchanged = (
            entry is not None
            and entry.get("display_name") == name
            and entry.get("occasion") == occasion
        )
        if unchanged and entry.get("status") in ("pending", "approved"):
            return entry
        entry = {
            "eh": eh,
            "display_name": name,
            "occasion": occasion,
            "status": "pending",
            "requested_at": _now(),
            "reviewed_at": None,
            "has_bg": f"{design_id}.bg.png" in names,
            "has_layers": f"{design_id}.layers.json" in names,
        }
        index["designs"][design_id] = entry
        return entry

    try:
        entry = await run_in_threadpool(update_index, upsert, f"Publish request {design_id}")
    except Conflict as exc:
        return d._error(exc.status, exc.message)
    except Exception:  # noqa: BLE001
        logger.warning("design_gallery: publish failed", exc_info=True)
        return d._error(503, "The gallery is unavailable. Please try again.")
    logger.info("design_gallery: %s is %s", design_id, entry.get("status"))
    return JSONResponse({"status": "ok", "publication": publication_of(entry)}, headers=_ACAO)


@router.post("/dao/designs/review")
async def review(request: Request) -> JSONResponse:
    """A governor approves or rejects a design waiting for review."""
    submitter, text, err = await _signed(request, REVIEW_TAG)
    if err is not None:
        return err
    if not submitter.is_governor:
        return d._error(403, "Only governors can review gallery designs.")
    design_id = (_field(text, "Design ID") or "").strip()
    decision = (_field(text, "Decision") or "").strip().lower()
    if decision not in ("approve", "reject"):
        return d._error(400, "Decision must be approve or reject")

    def decide(index):
        entry = index["designs"].get(design_id)
        if entry is None:
            raise Conflict(404, "That design is no longer waiting (it may have been unpublished).")
        entry["status"] = "approved" if decision == "approve" else "rejected"
        entry["reviewed_at"] = _now()
        return entry

    try:
        entry = await run_in_threadpool(update_index, decide, f"Review {design_id}: {decision}")
    except Conflict as exc:
        return d._error(exc.status, exc.message)
    except Exception:  # noqa: BLE001
        logger.warning("design_gallery: review failed", exc_info=True)
        return d._error(503, "The gallery is unavailable. Please try again.")
    logger.info("design_gallery: %s %s", design_id, entry["status"])
    return JSONResponse({"status": "ok", "publication": publication_of(entry)}, headers=_ACAO)


@router.post("/dao/designs/pending")
async def pending(request: Request) -> JSONResponse:
    """Designs waiting for review, oldest first, with signed image links (governors)."""
    secret = d._secret()
    if not secret:
        return d._error(503, "designs are not configured")
    submitter, _text, err = await _signed(request, PENDING_TAG)
    if err is not None:
        return err
    if not submitter.is_governor:
        return d._error(403, "Only governors can review gallery designs.")
    try:
        index = await run_in_threadpool(read_index, True)
    except Exception:  # noqa: BLE001
        logger.warning("design_gallery: index unavailable", exc_info=True)
        return d._error(503, "The gallery is unavailable. Please try again.")
    rows = [
        {
            "design_id": k,
            "display_name": v.get("display_name"),
            "occasion": v.get("occasion"),
            "requested_at": v.get("requested_at"),
            "image_path": d.signed_image_path(v["eh"], k, secret),
        }
        for k, v in index["designs"].items()
        if isinstance(v, dict) and v.get("status") == "pending" and v.get("eh")
    ]
    rows.sort(key=lambda r: (r["requested_at"] or "", r["design_id"]))
    return JSONResponse({"status": "ok", "designs": rows}, headers=_ACAO)


def _approved(index: dict) -> list[tuple[str, dict]]:
    return [
        (k, v)
        for k, v in index["designs"].items()
        if isinstance(v, dict) and v.get("status") == "approved" and v.get("eh")
    ]


@router.get("/dao/designs/public")
async def public_list(occasion: str = "", offset: int = 0, limit: int = 24) -> JSONResponse:
    """Approved designs, newest approval first. No email or folder is ever included."""
    try:
        index = await run_in_threadpool(read_index)
    except Exception:  # noqa: BLE001
        logger.warning("design_gallery: index unavailable", exc_info=True)
        return d._error(503, "The gallery is unavailable. Please try again.")
    items = _approved(index)
    occasion = (occasion or "").strip().lower()
    if occasion:
        items = [(k, v) for k, v in items if v.get("occasion") == occasion]
    items.sort(key=lambda kv: (kv[1].get("reviewed_at") or "", kv[0]), reverse=True)
    offset = max(0, offset)
    limit = min(max(1, limit), _PAGE_MAX)
    page = items[offset : offset + limit]
    rows = [
        {
            "design_id": k,
            "display_name": v.get("display_name"),
            "occasion": v.get("occasion"),
            "approved_at": v.get("reviewed_at"),
            "image_path": f"/dao/designs/public/{k}.png",
            "background_path": f"/dao/designs/public/{k}.bg.png" if v.get("has_bg") else None,
            "layers_path": f"/dao/designs/public/{k}.layers.json" if v.get("has_layers") else None,
        }
        for k, v in page
    ]
    return JSONResponse(
        {"status": "ok", "total": len(items), "designs": rows, "occasions": list(OCCASIONS)},
        headers={"Cache-Control": "public, max-age=60", **_ACAO},
    )


def _public_layers(raw: bytes) -> bytes | None:
    """The artist's layers without their logo (a gallery start never inherits a logo)."""
    try:
        layers = json.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(layers, dict):
        return None
    layers["logo"] = None
    return json.dumps(layers).encode("utf-8")


@router.get("/dao/designs/public/{name}")
async def public_file(name: str) -> Response:
    """One file of an APPROVED design. Anything else is a 404, never a hint."""
    match = _PUBLIC_FILE_RE.match(name or "")
    if not match:
        return d._error(404, "not found")
    design_id, kind = match.group(1), match.group(2)
    try:
        index = await run_in_threadpool(read_index)
    except Exception:  # noqa: BLE001
        return d._error(503, "The gallery is unavailable. Please try again.")
    entry = index["designs"].get(design_id)
    if not isinstance(entry, dict) or entry.get("status") != "approved" or not entry.get("eh"):
        return d._error(404, "not found")
    data = await run_in_threadpool(
        github_upload.get_raw_file,
        d._DESIGNS_OWNER,
        d._DESIGNS_REPO,
        f"designs/{entry['eh']}/{name}",
    )
    if data and kind == "layers.json":
        data = _public_layers(data)
    if not data:
        return d._error(404, "not found")
    media = "application/json" if kind == "layers.json" else "image/png"
    return Response(
        content=data,
        media_type=media,
        headers={"Cache-Control": "public, max-age=300", **_ACAO},
    )
