"""`POST /dao/submit_contribution` — port of Rails `dao_controller#submit_contribution` (PR5b/PR5c).

Flow: verify signature → (on success) QR dedup for SALES EVENT (sheet-based, reversible) →
resolve governor authority (column S: YES/NO/blank) → record to **Telegram Chat
Logs** (synchronous, no-race) → attachment→GitHub upload → `[EMAIL REGISTERED/VERIFICATION]`
onboarding (422 on failure) → dispatch immediate processing in the background → respond.

Always logs (even failed/no-signature submissions, matching Rails). Dispatch, attachment upload,
and email onboarding only run on a verified signature.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import os
import re

import time

import httpx
import requests
from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import JSONResponse

from .. import dispatch, email_registration
from ..jobs import queue as job_queue
from ... import validators
from ..config import get_settings
from ..crypto import blind_index, verify
from ..services import github_upload
from ..sheets import contributors_digital_signatures as sigs
from ..sheets import qr_codes as qr_codes_sheet
from ..native import contribution_review
from ..native import intake as native_intake
from ..native import runner as native_runner
from ..native import locks as native_locks
from ..native.base import IntakeMeta, Submitter
from ..sheets import telegram_raw_log
from ..sheets import base as sheets_base

_ACAO = {"Access-Control-Allow-Origin": "*"}

router = APIRouter()

_TX_SIG_RE = re.compile(r"Request Transaction ID:\s*([A-Za-z0-9+/=]+)")

_OFFCHAIN_ID = "1GE7PUq-UT6x2rBN-Q2ksogbWpgyuh2SaxJyG_uEK6PU"

# Agentic contributors granted governor-equivalent authority without being
# listed in the Governors tab (mirrors Rails Gdrive::Governors::TRUSTED_AGENTS).
_TRUSTED_AGENTS = {"admin@truesight.me", "truesight-autopilot"}

_REVIEW_TAG = "[CONTRIBUTION REVIEW EVENT]"

# Events that require the signer to be a registered DAO governor
_GOVERNOR_ONLY_EVENTS = [
    "[PARTNER ADD EVENT]",
    "[DAPP PERMISSION CHANGE EVENT]",
]

# Report forms that MUST carry a signature block. A submission bearing one of
# these markers but no parseable signature block is rejected (400) instead of
# being logged as ``no_signature_format`` -- see OPEN_FOLLOWUPS.md
# "dao_protocol: server-side guard (empty body / missing signature format)".
_SIGNATURE_REQUIRED_EVENTS = [
    "[CONTRIBUTION EVENT]",
    "[DAO Inventory Expense Event]",
    "[ASSET RECEIPT EVENT]",
    "[INVENTORY MOVEMENT]",
]


# Target Ledger values accepted for [DAO Inventory Expense Event]. Shipping,
# supplies, and operational expenses are drawn from the offchain USD balance on
# the main ledger. Managed ledgers that track their own expenses are derived
# from the treasury cache's ledgers[] array (populated from Shipment Ledger
# Listing column A). Falls back to {"offchain"} when the cache is unavailable.
def _get_valid_expense_ledgers() -> set[str]:
    ledgers = {"offchain"}
    try:
        cache = validators.fetch_treasury_cache()
        for entry in cache.get("ledgers", []):
            name = (entry.get("ledger_name") or "").strip()
            if name:
                ledgers.add(name)
    except Exception:
        pass
    return ledgers


logger = logging.getLogger("dao_protocol.dao")


def _is_governor(contributor_name: str) -> bool:
    """Check if a contributor name is registered as a DAO governor."""
    if not contributor_name:
        return False
    try:
        col = sheets_base.get_values(
            _OFFCHAIN_ID,
            "Governors!A2:A",
            key_path=sigs._key(),
        )
        for row in col:
            if row and str(row[0]).strip().lower() == contributor_name.lower():
                return True
    except Exception:
        pass
    return False


def _is_sentinel(contributor_name: str) -> bool:
    """Check if a contributor is flagged 'Is Sentinel' (column W) on Contributors
    contact information -- mirrors _resolve_sentinel_auth (client-facing gate)."""
    if not contributor_name:
        return False
    try:
        contact_prefix = sheets_base.quoted_prefix("Contributors contact information")
        col_a = sheets_base.get_values(
            _OFFCHAIN_ID,
            f"{contact_prefix}!A5:A",
            key_path=sigs._key(),
        )
        col_w = sheets_base.get_values(
            _OFFCHAIN_ID,
            f"{contact_prefix}!W5:W",
            key_path=sigs._key(),
        )
        for i, row in enumerate(col_a):
            if row and str(row[0]).strip().lower() == contributor_name.lower():
                if i < len(col_w) and col_w[i] and str(col_w[i][0]).strip().upper() == "TRUE":
                    return True
                break
    except Exception:
        pass
    return False


def _resolve_submitter(verification_result: dict | None) -> Submitter | None:
    """The signature-VERIFIED signer of this submission (KAN-311), or None.

    Only an ACTIVE Contributors Digital Signatures row counts -- a VERIFYING key has
    not proven control of its email yet, so it carries no authority. Native flows use
    this, never a name or email typed into the message, for authority checks.
    """
    if not verification_result or not verification_result.get("success"):
        return None
    pk = verification_result.get("public_key", "")
    if not pk:
        return None
    try:
        entry = sigs.find_by_public_key(pk)
    except Exception:
        logger.warning("submit: could not resolve the verified signer", exc_info=True)
        return None
    if not entry or str(entry.get("status") or "").upper() != "ACTIVE":
        return None
    name = str(entry.get("name") or "").strip()
    return Submitter(
        name=name,
        email=str(entry.get("email") or "").strip().lower(),
        is_governor=_is_governor(name),
    )


def _dispatch_verified(text: str, verification_result: dict | None, kwargs: dict) -> None:
    """Background task: attach the verified signer (KAN-311), then dispatch."""
    submitter = _resolve_submitter(verification_result)
    if submitter is not None:
        kwargs = {**kwargs, "submitter": submitter}
    dispatch.dispatch_event(text, **kwargs)


def _resolve_governor_authority(verification_result: dict | None) -> str:
    """Determine column S (governor_authority) for Telegram Chat Logs.

    Mirrors Rails `Gdrive::Governors.authority_cell_for_verification`.

    Returns 'YES' if the signer is a governor or trusted agent,
    'NO' if verified but not a governor, '' if verification failed.
    """
    if not verification_result or not verification_result.get("success"):
        return ""
    pk = verification_result.get("public_key", "")
    if not pk:
        return ""
    entry = sigs.find_by_public_key(pk)
    if not entry:
        return ""
    name = entry.get("name", "").strip()
    if not name:
        return "NO"
    if name in _TRUSTED_AGENTS:
        return "YES"
    return "YES" if _is_governor(name) else "NO"


def _resolve_sentinel_auth(verification_result: dict | None) -> str:
    """Determine column T (is_sentinel) for Telegram Chat Logs.

    Reads 'Is Sentinel' (column W) from Contributors contact information
    and returns 'TRUE' if the signer's contributor row has it set.
    Returns '' if verification failed or signer couldn't be resolved.
    """
    if not verification_result or not verification_result.get("success"):
        return ""
    pk = verification_result.get("public_key", "")
    if not pk:
        return ""
    entry = sigs.find_by_public_key(pk)
    if not entry:
        return ""
    name = entry.get("name", "").strip()
    if not name:
        return ""
    try:
        contact_prefix = sheets_base.quoted_prefix("Contributors contact information")
        # Column A (names) and column W (Is Sentinel, index 23)
        col_a = sheets_base.get_values(
            _OFFCHAIN_ID,
            f"{contact_prefix}!A5:A",
            key_path=sigs._key(),
        )
        col_w = sheets_base.get_values(
            _OFFCHAIN_ID,
            f"{contact_prefix}!W5:W",
            key_path=sigs._key(),
        )
        for i, row in enumerate(col_a):
            if row and str(row[0]).strip().lower() == name.lower():
                if i < len(col_w) and col_w[i] and str(col_w[i][0]).strip().upper() == "TRUE":
                    return "TRUE"
                break
    except Exception:
        pass
    return ""


def _has_signature_format(text: str) -> bool:
    return (
        "--------" in text and "My Digital Signature:" in text and "Request Transaction ID:" in text
    )


def _extract_tx_sig(text: str) -> str | None:
    m = _TX_SIG_RE.search(text or "")
    return m.group(1).strip() if m else None


def _extract_field(text: str, label: str) -> str | None:
    """Extract a field value from the submission text header (before the first -------- divider)."""
    norm = re.sub(r"\r\n?", "\n", text or "")
    header = norm.split("\n--------", 1)[0]
    m = re.search(rf"(?im)^-\s*{re.escape(label)}:\s*(.+)$", header)
    return m.group(1).strip() if m else None


_DESIGNS_URL_RE = re.compile(
    r"https://github\.com/TrueSightDAO/agroverse-designs/(?:blob|tree)/[^/\s]+/(\S+)", re.I
)


def _design_upload_allowed(text: str, verification_result: dict | None) -> bool:
    """KAN-327: may this submission's attachments be uploaded?

    Only [DESIGN UPLOAD EVENT] is restricted: every agroverse-designs destination URL in
    it must sit under designs/<sha256(verified ACTIVE signer email)>/. Without this the
    page-built URL (typed email) let any signer plant a PNG in another customer's folder.
    Other events are unchanged.
    """
    if "[DESIGN UPLOAD EVENT]" not in (text or ""):
        return True
    submitter = _resolve_submitter(verification_result)
    if submitter is None or not submitter.email:
        return False
    prefix = "designs/" + hashlib.sha256(submitter.email.encode()).hexdigest() + "/"
    paths = [m.group(1) for m in _DESIGNS_URL_RE.finditer(text)]
    return all(p.startswith(prefix) and ".." not in p for p in paths)


def _write_design_json(text: str, verification_result: dict | None) -> bool:
    """Write designs/<sha256(signer email)>/<id>.json for a [DESIGN UPLOAD EVENT] (KAN-327).

    The folder comes from the signature-VERIFIED ACTIVE signer, never the typed
    ``Email`` line: before KAN-327 any verified signer could file a design into anyone's
    folder by typing their email. No ACTIVE signer -> nothing is written. The stored
    ``image_path`` is repo-relative because the repo is private; Edgar serves the PNG
    through /dao/designs/image with a signed URL. Never raises.
    """
    try:
        submitter = _resolve_submitter(verification_result)
        if submitter is None or not submitter.email:
            return False
        design_id = _extract_field(text, "Design ID") or ""
        if not design_id:
            return False
        eh = hashlib.sha256(submitter.email.encode()).hexdigest()
        cacao = (_extract_field(text, "Cacao") or "").strip()
        return bool(
            github_upload.write_design_json(
                "TrueSightDAO",
                "agroverse-designs",
                "main",
                f"designs/{eh}/{design_id}.json",
                {
                    "design_id": design_id,
                    "email_hash": eh,
                    "filename": _extract_field(text, "Filename") or "",
                    "image_path": f"designs/{eh}/{design_id}.png",
                    "dimensions": _extract_field(text, "Dimensions") or "4x2in",
                    "created_at": _extract_field(text, "Timestamp") or "",
                    "cacao": cacao if cacao in ("70%", "81%") else "",
                    "orders": [],
                },
            )
        )
    except Exception:  # noqa: BLE001 -- design JSON is best-effort, like before
        logger.warning("design JSON write failed", exc_info=True)
        return False


def _safe_hash(hash_key: str) -> str:
    """Filesystem-safe form of a Scoring Hash Key — must match generate_review_cache.py."""
    return hash_key.replace("/", "_").replace("+", "-").replace("=", "")


def _delete_cache_file(hash_key: str) -> bool:
    """Delete the review-queue cache file(s) for a Scoring Hash Key.

    Cache files are named ``<safe_hash>__<sheet_row>.json`` (see generate_review_cache.py):
    the raw hash isn't filesystem-safe and isn't unique per row (splits share a hash). So we
    list ``review-queue/`` and delete every file whose name starts with ``<safe_hash>__`` (plus
    the legacy ``<hash_key>.json`` name, if any). A still-pending split sibling is re-created on
    the next generator run. Returns True if all matches were deleted or none existed.
    """
    settings = get_settings()
    pat = settings.github_pat
    if not pat:
        logger.warning("No github_pat configured — cannot delete cache file for %s", hash_key)
        return False

    repo = settings.github_review_queue_repo
    headers = {"Authorization": f"token {pat}", "Accept": "application/vnd.github+json"}
    list_api = f"https://api.github.com/repos/{repo}/contents/review-queue"
    prefix = f"{_safe_hash(hash_key)}__"
    legacy = f"{hash_key}.json"

    try:
        list_resp = requests.get(list_api, headers=headers, timeout=20)
        if list_resp.status_code == 404:
            return True  # directory gone — nothing to delete
        if list_resp.status_code != 200:
            logger.warning("GitHub list review-queue returned %d", list_resp.status_code)
            return False

        entries = list_resp.json()
        targets = [
            e
            for e in entries
            if isinstance(e, dict)
            and (e.get("name", "").startswith(prefix) or e.get("name", "") == legacy)
        ]
        if not targets:
            return True  # already processed / never cached

        all_ok = True
        for e in targets:
            del_resp = requests.delete(
                f"https://api.github.com/repos/{repo}/contents/{e['path']}",
                headers=headers,
                timeout=15,
                json={
                    "message": f"Review processed: delete cache {e['name']}",
                    "sha": e["sha"],
                    "branch": "main",
                },
            )
            if del_resp.status_code not in (200, 204):
                logger.warning("GitHub DELETE %s returned %d", e["name"], del_resp.status_code)
                all_ok = False
        return all_ok
    except requests.RequestException as exc:
        logger.warning("GitHub API error deleting cache for %s: %s", hash_key, exc)
        return False


def _call_gas_review_webhook() -> bool:
    """Call the GAS webhook to trigger processApprovalRejections.

    Retries up to 3 times with exponential backoff on non-200.
    """
    settings = get_settings()
    url = settings.gas_review_webhook_url
    if not url:
        logger.warning("No gas_review_webhook_url configured — GAS cron will process")
        return False

    import time

    for attempt in range(3):
        try:
            resp = requests.get(url, params={"exec": "processApprovalRejections"}, timeout=30)
            if resp.status_code == 200:
                return True
            logger.warning("GAS webhook attempt %d returned %d", attempt + 1, resp.status_code)
        except requests.RequestException as exc:
            logger.warning("GAS webhook attempt %d failed: %s", attempt + 1, exc)
        if attempt < 2:
            time.sleep(2**attempt)  # 1s, 2s
    return False


def _generate_transaction_id() -> str:
    """Generate a unique transaction ID for tracking review events."""
    from datetime import datetime, timezone
    import random

    ts = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    rand = random.randint(1000, 9999)
    return f"REV-{ts}-{rand}"


@router.post("/dao/verify-signature")
async def verify_signature(request: Request) -> JSONResponse:
    """Port of Rails `dao#verify_signature` (PR8a).

    Returns `{valid, message}` on a parseable signature (valid true/false), or
    `{valid: false, error}` (422) when the input can't be verified — mirroring Rails'
    `ArgumentError → 422`. `input_text` is read from form body, query string, or JSON body
    (Rails merged all into `params`), so the POS clients' existing call shape keeps working.

    Restored 2026-08-19 — accidentally deleted in ab2fa52 (2026-06-19, PR3: CONTRIBUTION
    REVIEW EVENT handler) while adding /dao/submit_contribution_review to the same file;
    live on edgar.truesight.me (:8010, nginx exact-match) but 404ing since then. Discovered
    while debugging a stuck IVY-program email-verification sign-in that turned out to be
    platform-wide, not program-specific.
    """
    input_text = ""
    try:
        form = await request.form()
        input_text = str(form.get("input_text") or "")
    except Exception:  # noqa: BLE001 — non-form body
        input_text = ""
    if not input_text:
        input_text = str(request.query_params.get("input_text") or "")
    if not input_text:
        try:
            body = await request.json()
            if isinstance(body, dict):
                input_text = str(body.get("input_text") or "")
        except Exception:  # noqa: BLE001 — non-JSON body
            pass
    try:
        result = verify.verify(input_text)
        return JSONResponse(
            {"valid": bool(result.get("success")), "message": "Signature verification successful"}
        )
    except verify.VerificationError as e:
        return JSONResponse({"valid": False, "error": str(e)}, status_code=422)


@router.get("/dao/check_digital_signature")
async def check_digital_signature(signature: str = "") -> JSONResponse:
    """Port of Rails `dao#check_digital_signature` (PR8a).

    Public GET lookup `?signature=<SPKI base64>` → resolves the contributor by public key.
    Three response shapes (ACTIVE → registered, VERIFYING → pending, else 404), each with
    `Access-Control-Allow-Origin: *` to match Rails (the DApp/POS pages call it cross-origin).

    Restored 2026-08-19 — deleted twice: first in ab2fa52 (2026-06-19, collateral damage
    from the same refactor that dropped verify-signature above), re-added independently in
    90f67f3 (white-label design management), then deleted again in 2122012 (2026-07-14,
    "refactor: remove design endpoints") whose commit message mislabeled it a "design
    endpoints... stub" — it's actually the endpoint every create_signature.html-based
    sign-in flow across the whole platform depends on to resolve registration status. This
    restores the original PR8a implementation (matches tests/test_dao_signature.py exactly),
    not the later Query(...)-based variant.
    """
    public_key = (signature or "").strip()
    if not public_key:
        return JSONResponse({"error": "signature is required"}, status_code=400, headers=_ACAO)
    try:
        record = sigs.find_by_public_key(public_key)
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"registered": False, "error": str(e)}, status_code=500, headers=_ACAO)
    if record and record.get("status") == "ACTIVE":
        name = record.get("name") or ""
        return JSONResponse(
            {
                "registered": True,
                "contributor_name": name,
                "contributor_email": record.get("email") or "",
                "is_governor": _is_governor(name),
                "is_sentinel": _is_sentinel(name),
            },
            headers=_ACAO,
        )
    if record and record.get("status") == "VERIFYING":
        return JSONResponse(
            {
                "registered": False,
                "pending_verification": True,
                "contributor_email": record.get("email") or "",
            },
            headers=_ACAO,
        )
    return JSONResponse(
        {"registered": False, "error": "No matching contributor digital signature"},
        status_code=404,
        headers=_ACAO,
    )


_MY_TREES_TS_WINDOW_SECONDS = 300
_MY_TREES_EMAIL_LINE = re.compile(r"^-\s+Email:\s*(.+)$", re.MULTILINE)
_MY_TREES_TS_LINE = re.compile(r"^-\s+Timestamp:\s*(.+)$", re.MULTILINE)


@router.post("/dao/my-trees-hash")
async def my_trees_hash(request: Request) -> JSONResponse:
    """KAN-236 -- resolve an owner email to the blind-index token naming their trees file.

    PRIVATE since 2026-12-14 (previously a public POST with no signature BY DESIGN). The
    original KAN-236 note accepted that the email -> trees linkage was public record. That
    judgement is superseded: the cache file also carries the *guardian names* buyers chose,
    and those are frequently a person (a gift recipient, a memorial, a child). An
    unauthenticated read let any visitor type any address and receive that buyer's trees,
    so the endpoint now requires a signed request.

    Auth = proof of key possession PLUS ownership of the requested address:
      1. `text` is a dao-client signed payload and ``verify.verify`` proves the signature.
      2. The signing public key must resolve to an ACTIVE row in "Contributors Digital
         Signatures" (col D status, col E key, col F email).
      3. The requested ``- Email:`` is read from the SIGNED payload -- never from an
         unsigned body field, which would let any key holder request someone else's
         trees -- and must equal that row's email (trim + case-insensitive, with NO Gmail
         dot/plus stripping, matching the KAN-239 ownership comparison).
      4. ``- Timestamp:`` must fall within +/-5 minutes so a captured request cannot be
         replayed later. Read-only endpoint, so no nonce (per the My Trees design notes).

    Accepts JSON ``{"text": ...}`` or form ``text=...``. 503 when no pepper is configured
    (fail closed), 401 for a missing/unsatisfied signature, 403 when the signer does not
    own the requested address.
    """
    text = ""
    content_type = (request.headers.get("content-type") or "").lower()
    try:
        if "application/json" in content_type:
            body = await request.json()
            if isinstance(body, dict):
                text = str(body.get("text") or "")
        else:
            form = await request.form()
            text = str(form.get("text") or "")
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "invalid request body"}, status_code=400, headers=_ACAO)

    text = text.strip()
    if not text:
        return JSONResponse(
            {
                "error": "a signed request is required",
                "hint": "POST the dao-client signed `text` payload, not a bare email",
            },
            status_code=401,
            headers=_ACAO,
        )

    try:
        result = verify.verify(text)
    except verify.VerificationError as exc:
        logger.info("my-trees-hash: unparseable signature (%s)", exc)
        return JSONResponse(
            {"error": "invalid_signature", "detail": str(exc)},
            status_code=401,
            headers=_ACAO,
        )
    if not result.get("success"):
        return JSONResponse({"error": "invalid_signature"}, status_code=401, headers=_ACAO)

    payload = result.get("payload") or ""
    email_match = _MY_TREES_EMAIL_LINE.search(payload)
    if not email_match:
        return JSONResponse(
            {"error": "invalid_signature", "detail": "signed payload has no Email line"},
            status_code=401,
            headers=_ACAO,
        )
    requested_email = email_match.group(1).strip().lower()
    if not requested_email or "@" not in requested_email:
        return JSONResponse({"error": "a valid email is required"}, status_code=400, headers=_ACAO)

    ts_match = _MY_TREES_TS_LINE.search(payload)
    if not ts_match:
        return JSONResponse(
            {"error": "invalid_signature", "detail": "signed payload has no Timestamp line"},
            status_code=401,
            headers=_ACAO,
        )
    from datetime import datetime, timezone

    raw_ts = ts_match.group(1).strip().replace("Z", "+00:00")
    try:
        signed_at = datetime.fromisoformat(raw_ts)
        if signed_at.tzinfo is None:
            signed_at = signed_at.replace(tzinfo=timezone.utc)
    except ValueError:
        return JSONResponse(
            {"error": "invalid_signature", "detail": "unparseable Timestamp"},
            status_code=401,
            headers=_ACAO,
        )
    skew = abs((datetime.now(timezone.utc) - signed_at).total_seconds())
    if skew > _MY_TREES_TS_WINDOW_SECONDS:
        return JSONResponse(
            {"error": "stale_request", "detail": "timestamp outside the +/-5 minute window"},
            status_code=401,
            headers=_ACAO,
        )

    try:
        record = sigs.find_by_public_key(result.get("public_key") or "")
    except Exception as exc:  # noqa: BLE001
        logger.error("my-trees-hash: signature lookup failed: %s", exc)
        return JSONResponse(
            {"error": "trees lookup is temporarily unavailable"},
            status_code=503,
            headers=_ACAO,
        )
    if not record or str(record.get("status") or "").upper() != "ACTIVE":
        return JSONResponse(
            {"error": "forbidden", "detail": "signing key is not an active contributor"},
            status_code=403,
            headers=_ACAO,
        )
    record_email = str(record.get("email") or "").strip().lower()
    if not record_email or record_email != requested_email:
        return JSONResponse(
            {"error": "forbidden", "detail": "signing key does not own this address"},
            status_code=403,
            headers=_ACAO,
        )

    pepper = (get_settings().owner_email_pepper or "").strip()
    if not pepper:
        logger.error("my-trees-hash: OWNER_EMAIL_PEPPER not configured -- failing closed")
        return JSONResponse(
            {"error": "my-trees lookup is not configured on this server"},
            status_code=503,
            headers=_ACAO,
        )

    token = blind_index.compute_owner_email_hash(requested_email, pepper)
    if not token:
        return JSONResponse({"error": "a valid email is required"}, status_code=400, headers=_ACAO)

    # KAN-299: trees this address is GUARDIAN of. Looked up server-side from col AJ and
    # returned only to the proven owner of the address; the guardian email itself is
    # never published (KAN-251). A sheet failure degrades to an empty list plus a flag,
    # so the owner's own trees still load.
    guardian_qrs = qr_codes_sheet.qrs_for_guardian_email(requested_email)
    body = {
        "token": token,
        "cache_path": f"trees/{token}.json",
        "guardian_qrs": guardian_qrs or [],
    }
    if guardian_qrs is None:
        logger.warning("my-trees-hash: guardian lookup unavailable")
        body["guardian_lookup"] = "unavailable"
    return JSONResponse(body, headers=_ACAO)


@router.post("/dao/submit_contribution")
async def submit_contribution(request: Request, background: BackgroundTasks) -> JSONResponse:
    # KAN-233 per-stage timing. One dict threaded through the route and into
    # email_registration, which emits the single `email_registration timing` line.
    # Total-only timing cannot show which stage regressed, so the marks are per-stage.
    stages: dict = {"request_parsed": time.monotonic()}
    form = await request.form()
    text = str(form.get("text") or "").strip()
    # Repeated ``attachment`` parts are supported (contract A, ordered pairing):
    # part *k* binds to the *k*-th github.com destination URL in the signed text.
    # A single part behaves exactly as before.
    attachments = form.getlist("attachment")

    # --- empty-body guard (server-side; see OPEN_FOLLOWUPS.md) ---
    # An empty body (or the placeholder the logger would otherwise record) is
    # never a legitimate event: reject before anything is persisted so a flaky
    # client cannot pollute the ledger with a ``[No Text Provided]`` row.
    # Client-side fixes regress silently (this is the second time -- #88).
    if not text or text == "[No Text Provided]":
        return JSONResponse(
            {
                "error": "empty_body",
                "detail": "Submission body is empty (no text field / [No Text "
                "Provided]). A signed event payload is required.",
            },
            status_code=400,
            headers=_ACAO,
        )

    # --- KAN-321: reviews only through the dedicated, governor/Sentinel-gated route ---
    # Apps Script's processApprovalRejections applies ANY Chat Logs row carrying the tag
    # with no authority check of its own, so a review recorded here would let any signer
    # approve TDG. Refuse it before anything is persisted.
    if _REVIEW_TAG in text:
        return JSONResponse(
            {
                "error": "review_route_required",
                "detail": "[CONTRIBUTION REVIEW EVENT] must be submitted to "
                "/dao/submit_contribution_review (governors and Sentinels only). "
                "Nothing was recorded.",
            },
            status_code=403,
            headers=_ACAO,
        )

    # --- verify ---
    signature_verification = "not_attempted"
    verification_result = None
    if _has_signature_format(text):
        try:
            verification_result = verify.verify(text)
            signature_verification = "success" if verification_result.get("success") else "failed"
        except verify.VerificationError:
            signature_verification = "error"
        except Exception:
            signature_verification = "error"
    else:
        signature_verification = "no_signature_format"
    email_registration.mark_stage(stages, "sig_verify")

    # --- missing-signature guard (scoped to signature-requiring report forms) ---
    # A submission carrying a signed-report marker but no parseable signature
    # block was dropped in transit -- reject it instead of recording a real
    # event. Non-signed event types (e.g. email onboarding) are unaffected.
    if signature_verification == "no_signature_format" and any(
        m in text for m in _SIGNATURE_REQUIRED_EVENTS
    ):
        return JSONResponse(
            {
                "error": "missing_signature_format",
                "detail": "No signature block found (-------- / My Digital "
                "Signature: / Request Transaction ID:). The event was "
                "not recorded.",
            },
            status_code=400,
            headers=_ACAO,
        )

    # --- [QR CODE UPDATE EVENT] validation + KAN-239 ownership gate ---
    # Only run once the signature actually verified: an unverified payload has
    # no trustworthy signer, and gating on an unverified identity would report
    # an "ownership" failure for what is really a signature failure.
    if signature_verification == "success" and "[QR CODE UPDATE EVENT]" in text:
        try:
            label = validators.GUARDIAN_EMAIL_LABEL
            name_label = validators.GUARDIAN_NAME_LABEL
            guardian_email = _extract_field(text, label)
            guardian_name = _extract_field(text, name_label)
            # A placeholder is how a client says "leave the stored address
            # alone" -- it is not a value to validate.
            if guardian_email and not guardian_email.startswith("--"):
                validators.guardian_email_format(guardian_email)

            pk = (verification_result or {}).get("public_key", "")
            entry = sigs.find_by_public_key(pk) if pk else None
            signer_email = entry.get("email", "").strip() if entry else ""
            validators.qr_update_ownership_gate(
                {
                    "QR Code": _extract_field(text, "QR Code") or "",
                    label: (
                        ""
                        if not guardian_email or guardian_email.startswith("--")
                        else guardian_email
                    ),
                    name_label: (
                        "" if not guardian_name or guardian_name.startswith("--") else guardian_name
                    ),
                },
                signer_email,
            )
        except ValueError as exc:
            return JSONResponse(
                {"error": "qr_update_rejected", "detail": str(exc)},
                status_code=400,
                headers=_ACAO,
            )

    # --- QR dedup for SALES EVENT (sheet-based, reversible) ---
    if signature_verification == "success" and "[SALES EVENT]" in text:
        qr = _extract_field(text, "QR Code")
        if qr:
            from ..sheets import qr_code_sales

            if qr_code_sales.already_recorded(qr):
                return JSONResponse(
                    {
                        "status": "error",
                        "error": f"QR code {qr} already has a sales record in QR Code Sales. "
                        f"To re-submit, delete the row from the QR Code Sales sheet first.",
                    },
                    status_code=409,
                )

    # --- Target Ledger validation for DAO Inventory Expense Event ---
    if signature_verification == "success" and "[DAO Inventory Expense Event]" in text:
        ledger = (_extract_field(text, "Target Ledger") or "").strip()
        if ledger not in _get_valid_expense_ledgers():
            valid = sorted(_get_valid_expense_ledgers())
            return JSONResponse(
                {
                    "status": "error",
                    "error": f"Invalid Target Ledger '{ledger or '(empty)'}' for expense. "
                    f"Accepted ledgers: {', '.join(valid)}.",
                },
                status_code=422,
            )

    # --- governor enforcement for restricted events ---
    if signature_verification == "success":
        for gov_event in _GOVERNOR_ONLY_EVENTS:
            if gov_event in text:
                pk = verification_result.get("public_key", "") if verification_result else ""
                entry = sigs.find_by_public_key(pk) if pk else None
                name = entry.get("name", "") if entry else ""
                if not _is_governor(name):
                    return JSONResponse(
                        {
                            "status": "error",
                            "error": f"Only DAO governors may submit {gov_event}. "
                            f"Signer '{name or 'unknown'}' is not a registered governor.",
                            "signature_verification": signature_verification,
                        },
                        status_code=403,
                    )
                break

    # --- log to Telegram Chat Logs (synchronous; user-visible state, no-race rule) ---
    governor_authority = _resolve_governor_authority(
        verification_result if signature_verification == "success" else None
    )
    is_sentinel = _resolve_sentinel_auth(
        verification_result if signature_verification == "success" else None
    )
    # KAN-280: an `on` native flow claims the submission BEFORE the intake row
    # exists, so the Apps Script cron (still enabled as the backstop) never sees
    # the row without the flow's dedupe marker. No `on` flow -> nothing changes.
    # KAN-285: this route is the only Edgar writer of Telegram Chat Logs, and the
    # native flows' claims dedupe on a chat-log row number they must PREDICT before
    # the intake row exists. So the whole per-submission critical section -- new_ids,
    # claim, intake append -- runs under one per-spreadsheet flock, for EVERY
    # submission (not just claiming ones): an unclaimed event appending in between
    # would otherwise take the row another flow just predicted. One flock per intake.
    with native_locks.spreadsheet_lock(telegram_raw_log.SPREADSHEET_ID):
        intake_meta = None
        claimed: tuple = ()
        id_kwargs: dict = {}
        if signature_verification == "success" and native_intake.flows_to_claim(text or ""):
            update_id, pre_message_id = telegram_raw_log.new_ids()
            # KAN-304: the signature-VERIFIED signer's name rides on the intake so a flow's
            # claim() can stamp its reporter column -- never a name typed into the message.
            signer = _resolve_submitter(verification_result)
            intake_meta = IntakeMeta(
                text=text or "",
                update_id=update_id,
                message_id=pre_message_id,
                contributor_name=signer.name if signer is not None and signer.name else None,
            )
            claimed = native_intake.claim(intake_meta)
            id_kwargs = {"update_id": update_id, "message_id": pre_message_id}
            marker = native_intake.intake_marker(claimed)
            if marker:
                id_kwargs["api_response"] = marker
            claim_status = native_intake.intake_status(claimed)
            if claim_status:
                id_kwargs["status"] = claim_status
        try:
            message_id = telegram_raw_log.add_record(
                text or "[No Text Provided]",
                signature_verification=signature_verification,
                governor_authority=governor_authority,
                is_sentinel=is_sentinel,
                **id_kwargs,
            )
            email_registration.mark_stage(stages, "chatlog_append")
        except telegram_raw_log.AppendFailure as exc:
            if intake_meta is not None:
                native_intake.release(intake_meta, claimed)
            # The intake row could NOT be appended and was verified absent on read-back.
            # Never report success for a submission we did not persist (that was the
            # 2026-09-18 "silent intake drop": 200 OK, no row, no log). 503 is retryable
            # AND retry-safe here -- the row is confirmed absent, so a client retry with
            # the same signature cannot duplicate it (see telegram_raw_log._row_present).
            logger.error("submit_contribution: intake append failed, returning 503: %s", exc)
            return JSONResponse(
                {
                    "status": "error",
                    "error": "intake_append_failed",
                    "signature_verification": signature_verification,
                    "detail": "The submission could not be written to the intake ledger. "
                    "Nothing was recorded. Safe to retry.",
                },
                status_code=503,
                headers=_ACAO,
            )

    # --- public attestation ledger emit (A4; non-fatal, cron reconciles) ---
    if signature_verification == "success" and verification_result and message_id:
        try:
            from ..services import ledger_emit

            ledger_emit.emit(text, verification_result, message_id)
        except Exception:
            pass

    # --- attachment → GitHub upload (when text references a github.com blob/tree URL) ---
    file_uploaded = False
    design_written = False
    _parts: list[tuple[str | None, bytes]] = []
    for part in attachments:
        if part is not None and hasattr(part, "read"):
            try:
                _parts.append((getattr(part, "filename", None), await part.read()))
            except Exception:
                pass
    if not _design_upload_allowed(text, verification_result):
        _parts = []  # KAN-327: a design PNG may only land in the signer's own folder
    # KAN-336: the upload destination is gated on an allowlist bound to the
    # signature-VERIFIED ACTIVE signer -- never a name or email typed in the message.
    _upload_signer = _resolve_submitter(verification_result) if _parts else None
    _signer_email = (
        _upload_signer.email if _upload_signer is not None and _upload_signer.email else None
    )
    if len(_parts) == 1:
        # unchanged single-file path (keeps existing behaviour + monkeypatch seam)
        file_uploaded = github_upload.upload_if_referenced(
            text, _parts[0][1], _parts[0][0], signer_email=_signer_email
        )
    elif len(_parts) > 1:
        file_uploaded = github_upload.upload_all_if_referenced(
            text, _parts, signer_email=_signer_email
        )

    # --- design JSON for [DESIGN UPLOAD EVENT] ---
    if signature_verification == "success" and "[DESIGN UPLOAD EVENT]" in text and file_uploaded:
        design_written = _write_design_json(text, verification_result)

    # --- design dedup log ---
    if signature_verification == "success":
        try:
            from ..sheets import design_events_log

            if "[DESIGN UPLOAD EVENT]" in text:
                email = (_extract_field(text, "Email") or "").lower().strip()
                design_events_log.log_upload(
                    email,
                    _extract_field(text, "Design ID") or "",
                    _extract_field(text, "Filename") or "",
                    text,
                )
            elif "[DESIGN ORDER EVENT]" in text:
                email = (_extract_field(text, "Email") or "").lower().strip()
                design_events_log.log_order(
                    email,
                    _extract_field(text, "Design ID") or "",
                    _extract_field(text, "Order ID") or "",
                    _extract_field(text, "Quantity") or "",
                    text,
                )
        except Exception:
            pass

    # --- email onboarding ([EMAIL REGISTERED] / [EMAIL VERIFICATION]) ---
    if signature_verification == "success":
        email_result = email_registration.handle_after_successful_verify(
            text, verification_result, background, stages
        )
    else:
        email_result = None

    # --- dispatch immediate processing in background ---
    if signature_verification == "success":
        dispatch_kwargs: dict = {}
        if intake_meta is not None:
            dispatch_kwargs.update(intake=intake_meta, claimed=claimed)
        # The signer is resolved in the background task, not here, so the two extra
        # sheet reads never delay the DApp's response.
        # KAN-293: durable when DAO_PROTOCOL_QUEUE=on (RQ worker, retries, survives a
        # web-process crash); otherwise -- and whenever Redis is unreachable -- exactly
        # today's BackgroundTasks path.
        job_queue.submit(
            background,
            _dispatch_verified,
            text,
            verification_result,
            dispatch_kwargs,
            job_key=job_queue.job_id_for(text, intake_meta),
        )

    return JSONResponse(
        {
            "status": "ok",
            "signature_verification": signature_verification,
            "fileUploadedToGithub": file_uploaded,
            "emailRegistration": email_result,
        },
        headers=_ACAO,
    )


@router.get("/dao/email_registration_status")
async def email_registration_status(public_key: str = "") -> JSONResponse:
    """Read-only sign-in status for a digital signature (KAN-233).

    Returns {status: NONE|VERIFYING|ACTIVE, email_last_sent, resend_available_in_s}.
    Deliberately never returns the email address or the verification key.
    """
    pk = (public_key or "").strip()
    if not pk:
        return JSONResponse(
            {"status": "error", "error": "Missing public_key"}, status_code=400, headers=_ACAO
        )
    try:
        return JSONResponse(email_registration.get_status(pk), headers=_ACAO)
    except Exception as exc:
        return JSONResponse({"status": "error", "error": str(exc)}, status_code=500, headers=_ACAO)


def _process_review(review_record: str, message_id: str) -> None:
    """KAN-321: apply the review natively when the flow is on, else (or on failure) GAS.

    ``shadow`` computes the plan, logs it, and still calls GAS. Never raises.
    """
    mode = native_runner.resolve_mode(contribution_review.FLOW)
    if mode in ("on", "shadow"):
        try:
            plan = contribution_review.process(
                review_record, message_id, dry_run=(mode == "shadow")
            )
            if mode == "on":
                logger.info("review handled natively (%s) -- not pinging Apps Script", plan.outcome)
                return
        except Exception as exc:
            native_runner.report(exc, contribution_review.FLOW)
    _call_gas_review_webhook()


@router.post("/dao/submit_contribution_review")
async def submit_contribution_review(request: Request, background: BackgroundTasks) -> JSONResponse:
    """Handle [CONTRIBUTION REVIEW EVENT] submissions.

    Flow:
    1. Verify RSA signature
    2. Check signer is governor or Sentinel (403 otherwise)
    3. Validate required fields (Action, Scoring Hash Key)
    4. Delete the cache file from treasury-cache/review-queue/
    5. Append the review event to Telegram Chat Logs
    6. Call GAS webhook to trigger processApprovalRejections
    """
    form = await request.form()
    text = str(form.get("text") or "").strip()

    if not text:
        return JSONResponse(
            {"status": "error", "error": "Missing text field"}, status_code=400, headers=_ACAO
        )

    # --- verify signature ---
    if not _has_signature_format(text):
        return JSONResponse(
            {
                "status": "error",
                "error": "Missing signature format (-------- / My Digital Signature: / Request Transaction ID:)",
            },
            status_code=400,
            headers=_ACAO,
        )

    try:
        verification_result = verify.verify(text)
    except verify.VerificationError as exc:
        return JSONResponse(
            {"status": "error", "error": f"Signature verification failed: {exc}"},
            status_code=401,
            headers=_ACAO,
        )
    except Exception as exc:
        return JSONResponse(
            {"status": "error", "error": f"Signature verification error: {exc}"},
            status_code=500,
            headers=_ACAO,
        )

    if not verification_result.get("success"):
        return JSONResponse(
            {"status": "error", "error": "Signature verification failed"},
            status_code=401,
            headers=_ACAO,
        )

    # --- resolve signer identity ---
    pk = verification_result.get("public_key", "")
    entry = sigs.find_by_public_key(pk) if pk else None
    signer_name = entry.get("name", "").strip() if entry else ""
    signer_email = entry.get("email", "").strip() if entry else ""

    if not signer_name:
        return JSONResponse(
            {"status": "error", "error": "Could not resolve signer identity"},
            status_code=403,
            headers=_ACAO,
        )

    # --- check governor or Sentinel authority ---
    is_governor = signer_name in _TRUSTED_AGENTS or _is_governor(signer_name)
    is_sentinel = _resolve_sentinel_auth(verification_result) == "TRUE"

    if not is_governor and not is_sentinel:
        return JSONResponse(
            {
                "status": "error",
                "error": f"Only governors and Sentinels may submit review events. "
                f"Signer '{signer_name}' is not authorized.",
            },
            status_code=403,
            headers=_ACAO,
        )

    # --- extract fields ---
    action = _extract_field(text, "Action")
    scoring_hash_key = _extract_field(text, "Scoring Hash Key")
    tdg_issued = _extract_field(text, "TDGs Issued")
    rejection_reason = _extract_field(text, "Rejection Reason")
    contributor_name = _extract_field(text, "Contributor Name")

    # --- validate required fields ---
    if not action:
        return JSONResponse(
            {"status": "error", "error": "Missing Action field"}, status_code=400, headers=_ACAO
        )
    if not scoring_hash_key:
        return JSONResponse(
            {"status": "error", "error": "Missing Scoring Hash Key field"},
            status_code=400,
            headers=_ACAO,
        )

    action_upper = action.upper()
    if action_upper == "APPROVE" and not tdg_issued:
        return JSONResponse(
            {"status": "error", "error": "Approve requires TDGs Issued field"},
            status_code=400,
            headers=_ACAO,
        )
    if action_upper == "REJECT" and not rejection_reason:
        return JSONResponse(
            {"status": "error", "error": "Reject requires Rejection Reason field"},
            status_code=400,
            headers=_ACAO,
        )

    # --- validate the reviewed contributor at the trust boundary ---
    # On Approve the Contributor Name is written to Scored Chatlogs Col A and decides who
    # receives the TDG. Block unknown / hallucinated / typo'd names here so a hallucinating
    # LLM, Sophia, or any client POSTing directly cannot inject a false contributor. The
    # validator checks against the DAO members roster (Contributors contact information Col A)
    # and only degrades to "allow" if that cache is unreachable — the GAS write-back's
    # (hash+contributor) match and the transfer script's contributor validation remain the
    # downstream backstop.
    if action_upper == "APPROVE" and contributor_name:
        try:
            validators.dao_contributor_name(contributor_name)
        except ValueError as exc:
            return JSONResponse(
                {
                    "status": "error",
                    "error": f"Unknown contributor for review approval: {exc}",
                },
                status_code=422,
                headers=_ACAO,
            )

    # --- generate transaction ID ---
    transaction_id = _generate_transaction_id()

    # --- delete cache file ---
    cache_deleted = _delete_cache_file(scoring_hash_key)
    if not cache_deleted:
        logger.warning(
            "Cache file deletion failed or already gone for %s — continuing", scoring_hash_key
        )

    # --- append to Telegram Chat Logs ---
    # Build a record that includes the review event details, reviewer email, and transaction ID
    review_record = (
        f"[CONTRIBUTION REVIEW EVENT]\n"
        f"- Action: {action}\n"
        f"- Scoring Hash Key: {scoring_hash_key}\n"
        + (f"- Contributor Name: {contributor_name}\n" if contributor_name else "")
        + f"- TDGs Issued: {tdg_issued or '0.00'}\n"
        f"- Rejection Reason: {rejection_reason or ''}\n"
        f"- Reviewer Email: {signer_email}\n"
        f"- Transaction ID: {transaction_id}\n"
        f"--------\n"
        f"My Digital Signature: (verified)\n"
        f"Request Transaction ID: {transaction_id}"
    )

    governor_authority = "YES" if is_governor else "NO"
    is_sentinel_str = "TRUE" if is_sentinel else ""
    try:
        message_id = telegram_raw_log.add_record(
            review_record,
            signature_verification="success",
            governor_authority=governor_authority,
            is_sentinel=is_sentinel_str,
        )
    except telegram_raw_log.AppendFailure as exc:
        logger.error("submit_contribution_review: intake append failed, returning 503: %s", exc)
        return JSONResponse(
            {
                "status": "error",
                "error": "intake_append_failed",
                "detail": "The review event could not be written to the intake ledger. "
                "Nothing was recorded. Safe to retry.",
            },
            status_code=503,
            headers=_ACAO,
        )

    # --- apply natively (KAN-321) or call the GAS webhook, in background ---
    background.add_task(_process_review, review_record, message_id)

    return JSONResponse(
        {
            "status": "ok",
            "action": action,
            "scoring_hash_key": scoring_hash_key,
            "transaction_id": transaction_id,
            "cache_deleted": cache_deleted,
        },
        headers=_ACAO,
    )
