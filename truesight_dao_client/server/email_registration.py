"""Port of Rails `DaoEmailRegistrationService` — handles `[EMAIL REGISTERED]` / `[EMAIL
VERIFICATION]` after a verified `/dao` submission. REGISTERED → append a VERIFYING row +
send the GAS verification email; VERIFICATION → single-use consume (VERIFYING→ACTIVE).

**Resend support (2026-06-08):** When a re-submitted `[EMAIL REGISTERED EVENT]` is signed by a
key that is already **VERIFYING**, re-send the verification email using the existing `vk`
instead of skipping silently. Gated by a 60s cooldown per row (column I). ACTIVE keys still
skip (already verified).

Runs synchronously; returns a structured dict (`applicable`/`ok`/`event`/…) for the response.

After a successful `consume_verification` we also fire the GAS `refresh_dao_members_cache` action
(the same publisher as the verification mailer — Rails' `DaoMembersCacheRefreshWorker`). Without
this, the sheet shows ACTIVE but the dapp's "is registered" check (which reads the GitHub-raw
`dao_members.json` cache) still says no, so a freshly-verified user sees "digital signature not
registered" right after clicking the verification link. Best-effort: cache failure is logged but
does not fail the response — activation itself is complete on the sheet.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import time
from datetime import datetime, timezone

import requests

from .config import get_settings
from .sheets import contributors_digital_signatures as cds

logger = logging.getLogger("dao_protocol.email_registration")
_DEFAULT_RETURN_URL = "https://truesightdao.github.io/dapp/create_signature.html"
_RESEND_COOLDOWN_SECONDS = 60

# In-flight resend guard. A backgrounded resend has not stamped `Email Last Sent` yet (that write
# only happens after GAS confirms ok), so a second "check again" arriving before the background
# task finishes would sail past the cooldown and queue a duplicate email. This map (sheet row ->
# monotonic send start) preserves KAN-51's one-email-per-cooldown semantics for the queued path
# without writing a stamp we cannot yet justify. Entries are pruned once stale.
_RESEND_INFLIGHT: dict[str, float] = {}


def handle_after_successful_verify(
    text: str,
    verification_result: dict | None,
    background: object | None = None,
    timings: dict | None = None,
) -> dict:
    """Handle the email-onboarding markers in `text`.

    `background` (a FastAPI `BackgroundTasks`) is optional so this stays directly callable; when
    supplied, the slow GAS legs (verification mail, dao_members cache refresh) are queued instead
    of awaited — they are the dominant cost of sign-in and the user does not need their result to
    proceed (KAN-233). `timings` is an optional seed dict for per-stage milliseconds measured by
    the caller (signature verify, chat-log append) so the timing line is complete.
    """
    if not text or not (isinstance(verification_result, dict) and verification_result.get("success")):
        return {"applicable": False}
    try:
        if "[EMAIL REGISTERED EVENT]" in text:
            return {
                "applicable": True,
                **_process_registration(
                    text, verification_result, background=background, timings=timings
                ),
            }
        if "[EMAIL VERIFICATION EVENT]" in text:
            return {
                "applicable": True,
                **_process_verification(
                    text, verification_result, background=background, timings=timings
                ),
            }
        return {"applicable": False}
    except Exception as exc:
        event = "EMAIL_VERIFICATION" if "[EMAIL VERIFICATION EVENT]" in text else "EMAIL_REGISTERED"
        logger.error("email_registration error: %s", exc)
        return {"applicable": True, "ok": False, "event": event, "error": str(exc)}


def _extract_field(text: str, label: str) -> str | None:
    norm = re.sub(r"\r\n?", "\n", text or "")
    header = norm.split("\n--------", 1)[0]
    m = re.search(rf"(?im)^-\s*{re.escape(label)}:\s*(.+)$", header)
    return m.group(1).strip() if m else None


def _pubkey_for_sheet(verification_result: dict, text: str) -> str:
    pem = verification_result.get("public_key") if isinstance(verification_result, dict) else None
    if pem:
        canon = cds.normalize_public_key(pem)
        if canon:
            return canon
    norm = re.sub(r"\r\n?", "\n", text or "")
    m = re.search(r"My Digital Signature:\s*([A-Za-z0-9+/=\s]+?)(?:\n\n|\nRequest Transaction ID:)", norm)
    return cds.normalize_public_key(m.group(1)) if m else ""


def _generation_source_url(text: str) -> str | None:
    m = re.search(r"This submission was generated using\s+(\S+)", text or "")
    return m.group(1).strip() if m else None


def _parse_timestamp(ts: str) -> datetime | None:
    """Parse a sheet timestamp string (e.g. '2026-06-08 12:34:56') into a datetime.
    Returns None if unparseable."""
    if not ts or not ts.strip():
        return None
    try:
        # Try the standard format first
        return datetime.strptime(ts.strip(), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    try:
        # Try the legacy format (no spaces, e.g. '20250706 15:50:30')
        return datetime.strptime(ts.strip(), "%Y%m%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    return None


def _process_registration(
    text: str,
    vr: dict,
    background: object | None = None,
    timings: dict | None = None,
) -> dict:
    t0 = time.perf_counter()
    timings = dict(timings or {})
    email = (_extract_field(text, "Email") or "").lower().strip()
    if not email or "@" not in email:
        return {"ok": False, "event": "EMAIL_REGISTERED", "error": "Invalid or missing email address."}
    pk = _pubkey_for_sheet(vr, text)
    if not pk:
        return {"ok": False, "event": "EMAIL_REGISTERED", "error": "Could not read digital signature from submission."}

    t = time.perf_counter()
    existing = cds.find_by_public_key(pk)
    timings["sheet_lookup_ms"] = (time.perf_counter() - t) * 1000.0
    if existing:
        status = existing.get("status", "")
        if status == "ACTIVE":
            return {"ok": True, "event": "EMAIL_REGISTERED", "skipped": True,
                    "reason": "public_key_already_active",
                    "email": existing.get("email") or email, "verification_email_sent": False}
        if status == "VERIFYING":
            # Resend path: reuse existing vk, gate by cooldown
            sheet_row = existing.get("row")
            existing_vk = existing.get("vk", "")
            if not sheet_row or not existing_vk:
                return {"ok": False, "event": "EMAIL_REGISTERED",
                        "error": "Could not read existing verification key for resend."}

            # Check cooldown
            last_sent = cds.get_email_last_sent(sheet_row)
            if last_sent:
                last_dt = _parse_timestamp(last_sent)
                if last_dt:
                    elapsed = (datetime.now(timezone.utc) - last_dt).total_seconds()
                    if elapsed < _RESEND_COOLDOWN_SECONDS:
                        retry_after = int(_RESEND_COOLDOWN_SECONDS - elapsed) + 1
                        logger.info(
                            "EMAIL REGISTERED: resend cooldown active for row=%s "
                            "(elapsed=%.0fs, retry_after=%ds)",
                            sheet_row, elapsed, retry_after
                        )
                        return {"ok": True, "event": "EMAIL_REGISTERED",
                                "resent": False, "cooldown": True,
                                "retry_after_s": retry_after,
                                "email": existing.get("email") or email}

            # Cooldown passed or no prior send. The cooldown *verdict* above stays synchronous
            # (KAN-51); only the send itself leaves the request thread (KAN-233). The stamp is
            # written by the background task once GAS confirms ok, so until then the in-flight
            # guard stands in for it.
            inflight = _resend_available_in(sheet_row, None)
            if inflight > 0:
                logger.info(
                    "EMAIL REGISTERED: resend already in flight for row=%s (retry_after=%ds)",
                    sheet_row, inflight,
                )
                return _finish({"ok": True, "event": "EMAIL_REGISTERED",
                                "resent": False, "cooldown": True,
                                "retry_after_s": inflight,
                                "email": existing.get("email") or email}, timings, t0)

            target_email = existing.get("email") or email
            if background is not None:
                _RESEND_INFLIGHT[str(sheet_row)] = time.monotonic()
                background.add_task(_resend_verification_email_bg, target_email, existing_vk,
                                    _generation_source_url(text), sheet_row)
                return _finish({"ok": True, "event": "EMAIL_REGISTERED",
                                "resent": True, "cooldown": False,
                                "email": target_email,
                                "verification_email_sent": True,
                                "verification_email_queued": True,
                                "skipped": False}, timings, t0)

            t = time.perf_counter()
            gas = _trigger_verification_email(
                target_email, existing_vk, _generation_source_url(text)
            )
            timings["gas_ms"] = (time.perf_counter() - t) * 1000.0
            if not gas.get("ok"):
                return _finish({"ok": False, "event": "EMAIL_REGISTERED",
                                "error": gas.get("error") or "Verification email could not be resent."},
                               timings, t0)

            # Stamp last-sent timestamp
            cds.update_email_last_sent(sheet_row)
            logger.info("EMAIL REGISTERED: resent verification email for row=%s", sheet_row)
            return _finish({"ok": True, "event": "EMAIL_REGISTERED",
                            "resent": True, "cooldown": False,
                            "email": target_email,
                            "verification_email_sent": True,
                            "skipped": False}, timings, t0)

    # No existing row — fresh registration
    vk = secrets.token_urlsafe(32)
    t = time.perf_counter()
    if not cds.append_pending_row(email, pk, vk):
        return _finish({"ok": False, "event": "EMAIL_REGISTERED",
                        "error": "Failed to append Contributors Digital Signatures row."}, timings, t0)
    timings["row_append_ms"] = (time.perf_counter() - t) * 1000.0

    # Hand the GAS mail to the background: it is the single slowest leg of sign-in and the user
    # already has everything needed to go check their inbox (KAN-233).
    if background is not None:
        background.add_task(_send_verification_email_bg, email, vk,
                            _generation_source_url(text), pk)
        return _finish({"ok": True, "event": "EMAIL_REGISTERED", "email": email,
                        "verification_email_sent": True, "verification_email_queued": True,
                        "skipped": False}, timings, t0)

    t = time.perf_counter()
    gas = _trigger_verification_email(email, vk, _generation_source_url(text))
    timings["gas_ms"] = (time.perf_counter() - t) * 1000.0
    if not gas.get("ok"):
        return _finish({"ok": False, "event": "EMAIL_REGISTERED",
                        "error": gas.get("error") or "Verification email could not be sent."},
                       timings, t0)

    # Stamp last-sent on the newly appended row (find it by pk)
    fresh = cds.find_by_public_key(pk)
    if fresh and fresh.get("row"):
        cds.update_email_last_sent(fresh["row"])

    return _finish({"ok": True, "event": "EMAIL_REGISTERED", "email": email,
                    "verification_email_sent": True, "skipped": False}, timings, t0)


def _process_verification(
    text: str,
    vr: dict,
    background: object | None = None,
    timings: dict | None = None,
) -> dict:
    t0 = time.perf_counter()
    timings = dict(timings or {})
    pk = _pubkey_for_sheet(vr, text)
    vk = cds.normalize_verification_key(_extract_field(text, "Verification Key") or "")
    email = (_extract_field(text, "Email") or "").lower().strip()
    if not pk or not vk:
        return _finish({"ok": False, "event": "EMAIL_VERIFICATION",
                        "error": "Could not read digital signature or verification key."},
                       timings, t0)

    result = cds.consume_verification(pk, vk, email or None)
    outcome = result.get("outcome")
    if outcome == "activated":
        # Activation is durable the moment the sheet says ACTIVE. The dao_members.json refresh is
        # a slow GAS fan-out (60s timeout, 3 attempts, 2s/6s backoff) the user does not need to
        # wait on: queue it and answer immediately (KAN-233).
        if background is not None:
            background.add_task(_cache_refresh_bg)
            return _finish({"ok": True, "event": "EMAIL_VERIFICATION", "activated": True,
                            "cache_refresh": "queued"}, timings, t0)
        cache = _trigger_dao_members_cache_refresh()
        if not cache.get("ok"):
            logger.warning("dao_members cache refresh failed after activation: %s", cache.get("error"))
        return _finish({"ok": True, "event": "EMAIL_VERIFICATION", "activated": True,
                        "cache_refresh": bool(cache.get("ok"))}, timings, t0)
    if outcome == "already_consumed_same_key":
        return {"ok": True, "event": "EMAIL_VERIFICATION", "activated": False, "already_consumed": True}
    if outcome == "pubkey_mismatch":
        return {"ok": False, "event": "EMAIL_VERIFICATION",
                "error": "This verification link was already used from a different device. "
                         "Start a new registration from create_signature.html."}
    if outcome == "not_found":
        return {"ok": False, "event": "EMAIL_VERIFICATION",
                "error": "No matching pending verification row (check verification key or wait for sheet sync)."}
    return {"ok": False, "event": "EMAIL_VERIFICATION", "error": result.get("error") or "Verification processing failed."}


# --------------------------------------------------------------------------------------------
# Background legs, timing, and read-only status (KAN-233)
# --------------------------------------------------------------------------------------------


def _mask(email: str) -> str:
    """Log-safe email — keep the domain, star the local part."""
    local, _, domain = (email or "").partition("@")
    return f"{local[:1]}***@{domain}" if domain else "(no email)"


def _log_email_timings(event: str, timings: dict | None, extra: dict | None = None) -> None:
    """One structured INFO line per EMAIL event so before/after numbers are measurable."""
    payload = {k: round(v, 1) for k, v in (timings or {}).items() if isinstance(v, (int, float))}
    if extra:
        payload.update(extra)
    logger.info("EMAIL EVENT timing event=%s %s", event, json.dumps(payload, sort_keys=True))


def _finish(result: dict, timings: dict | None, t0: float) -> dict:
    """Attach the total_ms stage to `timings`, emit the timing line, return the result untouched."""
    stages = dict(timings or {})
    stages["total_ms"] = (time.perf_counter() - t0) * 1000.0
    _log_email_timings(result.get("event") or "UNKNOWN", stages)
    return result


def _resend_available_in(sheet_row, last_sent: str | None) -> int:
    """Seconds before a resend is allowed: the larger of the sheet cooldown and the in-flight guard.

    Returns 0 when a send would be permitted right now.
    """
    wait = 0.0
    if sheet_row is not None:
        key = str(sheet_row)
        started = _RESEND_INFLIGHT.get(key)
        if started is not None:
            elapsed = time.monotonic() - started
            if elapsed >= _RESEND_COOLDOWN_SECONDS:
                _RESEND_INFLIGHT.pop(key, None)  # stale: task finished or wedged
            else:
                wait = max(wait, _RESEND_COOLDOWN_SECONDS - elapsed)
    if last_sent:
        last_dt = _parse_timestamp(last_sent)
        if last_dt:
            elapsed = (datetime.now(timezone.utc) - last_dt).total_seconds()
            if elapsed < _RESEND_COOLDOWN_SECONDS:
                wait = max(wait, _RESEND_COOLDOWN_SECONDS - elapsed)
    return int(wait) + 1 if wait > 0 else 0


def email_registration_status(public_key: str) -> dict:
    """Read-only registration state for a public key the caller already holds (KAN-233).

    Lets the shop client POLL instead of re-submitting [EMAIL REGISTERED EVENT] to find out
    whether the user clicked the verification link — a re-submit sends a real email. This is
    unauthenticated, and holding a public key is not proof of identity, so the payload carries
    no email address and no verification key. Deliberate.
    """
    empty = {"status": "NONE", "email_last_sent": "", "resend_available_in_s": 0}
    canon = cds.normalize_public_key(public_key or "")
    if not canon:
        return empty
    row = cds.find_by_public_key(canon)
    if not row:
        return empty
    status = (row.get("status") or "").upper()
    if status == "ACTIVE":
        return {"status": "ACTIVE", "email_last_sent": "", "resend_available_in_s": 0}
    if status != "VERIFYING":
        return empty
    sheet_row = row.get("row")
    last_sent = cds.get_email_last_sent(sheet_row) if sheet_row else ""
    return {
        "status": "VERIFYING",
        "email_last_sent": last_sent or "",
        "resend_available_in_s": _resend_available_in(sheet_row, last_sent),
    }


def _cache_refresh_bg() -> None:
    """Background leg: refresh dao_members.json. Retries already live in the callee."""
    cache = _trigger_dao_members_cache_refresh()
    if not cache.get("ok"):
        logger.error("dao_members cache refresh failed after activation (background): %s",
                     cache.get("error"))
    else:
        logger.info("EMAIL EVENT stage=cache_refresh ok attempts=%s", cache.get("attempts"))


def _send_verification_email_bg(email: str, vk: str, return_url: str | None, pk: str) -> None:
    """Background leg: send the verification mail, then stamp `Email Last Sent`.

    Ordering matters. The stamp is what gates the 60s resend cooldown; writing it before we know
    GAS accepted the send would lock a user out of retrying for an email that never went.
    """
    t0 = time.perf_counter()
    gas = _trigger_verification_email(email, vk, return_url)
    ms = (time.perf_counter() - t0) * 1000.0
    if not gas.get("ok"):
        logger.error("EMAIL EVENT stage=email_send FAILED to=%s gas_ms=%.0f err=%s",
                     _mask(email), ms, gas.get("error"))
        return
    fresh = cds.find_by_public_key(pk)
    if fresh and fresh.get("row"):
        cds.update_email_last_sent(fresh["row"])
    logger.info("EMAIL EVENT stage=email_send ok to=%s gas_ms=%.0f", _mask(email), ms)


def _resend_verification_email_bg(email: str, vk: str, return_url: str | None, sheet_row) -> None:
    """Background leg for a resend; always clears the in-flight guard, success or not."""
    key = str(sheet_row)
    t0 = time.perf_counter()
    try:
        gas = _trigger_verification_email(email, vk, return_url)
        ms = (time.perf_counter() - t0) * 1000.0
        if not gas.get("ok"):
            logger.error("EMAIL EVENT stage=email_resend FAILED row=%s gas_ms=%.0f err=%s",
                         key, ms, gas.get("error"))
            return
        cds.update_email_last_sent(sheet_row)
        logger.info("EMAIL EVENT stage=email_resend ok row=%s gas_ms=%.0f", key, ms)
    finally:
        _RESEND_INFLIGHT.pop(key, None)


def _gas_json_ok(resp) -> bool:
    try:
        if not (200 <= resp.status_code < 300):
            return False
        parsed = resp.json()
        return isinstance(parsed, dict) and parsed.get("ok") is True
    except Exception:
        return False


# Bounded retry for the cache-refresh fan-out. The Rails original ran on Sidekiq with
# retry backoff specifically to ride out GAS cold starts / transient 5xx; mirror that here
# so a single transient failure doesn't leave dao_members.json stale until the daily 03:00
# cron. Waits sit between attempts → 3 attempts total (immediate, +2s, +6s).
#
# Timeout is 60s (not 30s) because the GAS cold-start path reads 3 large sheets,
# calls assetVerify (another GAS), builds JSON, and commits to GitHub — easily
# 30-50s when the script container is cold. The daily cron at 03:00 UTC is the
# safety net, but we want webhook-triggered refreshes to succeed for same-day
# accuracy.
_CACHE_REFRESH_BACKOFFS_S = (2, 6)
_CACHE_REFRESH_TIMEOUT_S = 60


def _trigger_dao_members_cache_refresh() -> dict:
    """Port of Rails `DaoMembersCacheRefreshWorker` — reuses the email-verification GAS publisher
    (same Apps Script project) with `action=refresh_dao_members_cache`. Best-effort with bounded
    retries (3 attempts, 2s/6s backoff) so a transient GAS cold-start/5xx doesn't leave
    dao_members.json stale until the daily cron; caller logs the final failure and proceeds (the
    sheet activation is independent)."""
    s = get_settings()
    url = (s.email_verification_gas_webhook_url or "").strip()
    secret = (s.email_verification_gas_secret or "").strip()
    if not url or not secret:
        return {"ok": False, "error": "EMAIL_VERIFICATION_GAS_WEBHOOK_URL / SECRET not set on the server."}
    headers = {"User-Agent": "TrueSight-dao_protocol/DaoMembersCacheRefresh"}
    attempts = len(_CACHE_REFRESH_BACKOFFS_S) + 1
    last_err = None
    for attempt in range(attempts):
        if attempt:
            time.sleep(_CACHE_REFRESH_BACKOFFS_S[attempt - 1])
        try:
            resp = requests.get(url.rstrip("/"),
                                params={"action": "refresh_dao_members_cache", "secret": secret},
                                timeout=_CACHE_REFRESH_TIMEOUT_S, headers=headers, allow_redirects=True)
            if _gas_json_ok(resp):
                return {"ok": True, "attempts": attempt + 1}
            last_err = f"GAS cache refresh HTTP {resp.status_code}"
        except requests.RequestException as exc:
            last_err = str(exc)
        logger.info("dao_members cache refresh attempt %d/%d failed: %s", attempt + 1, attempts, last_err)
    return {"ok": False, "error": last_err, "attempts": attempts}


def _trigger_verification_email(email: str, verification_key: str, return_url: str | None) -> dict:
    s = get_settings()
    url = (s.email_verification_gas_webhook_url or "").strip()
    secret = (s.email_verification_gas_secret or "").strip()
    if not url or not secret:
        return {"ok": False, "error": "EMAIL_VERIFICATION_GAS_WEBHOOK_URL / SECRET not set on the server."}
    base_url = url.rstrip("/")
    ret = return_url or _DEFAULT_RETURN_URL
    headers = {"User-Agent": "TrueSight-dao_protocol/EmailVerification"}
    try:
        g = requests.get(base_url, params={"action": "sendEmailVerification", "secret": secret,
                                           "email": email, "verification_key": verification_key, "return_url": ret},
                         timeout=20, headers=headers, allow_redirects=True)
        if _gas_json_ok(g):
            return {"ok": True}
        p = requests.post(base_url, data=json.dumps({"secret": secret, "email": email,
                                                     "verification_key": verification_key, "return_url": ret}),
                          headers={**headers, "Content-Type": "application/json"}, timeout=20, allow_redirects=True)
        if _gas_json_ok(p):
            return {"ok": True}
        return {"ok": False, "error": f"GAS verification email failed (GET {g.status_code} / POST {p.status_code})."}
    except requests.RequestException as exc:
        return {"ok": False, "error": str(exc)}
