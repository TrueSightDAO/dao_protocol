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
import threading
import secrets
import time
from datetime import datetime, timezone

import requests
from fastapi import BackgroundTasks

from .config import get_settings
from .sheets import contributors_digital_signatures as cds

logger = logging.getLogger("dao_protocol.email_registration")
_DEFAULT_RETURN_URL = "https://truesightdao.github.io/dapp/create_signature.html"
_RESEND_COOLDOWN_SECONDS = 60


def handle_after_successful_verify(
    text: str,
    verification_result: dict | None,
    background: BackgroundTasks | None = None,
) -> dict:
    """Run the email onboarding side of a verified submission.

    When `background` is supplied (the normal path from the route), the two slow GAS
    round-trips are deferred so the HTTP response is not blocked (KAN-233):
      * registration/ resend -> the verification EMAIL itself is queued;
      * verification activation -> the dao_members.json CACHE REFRESH is queued.
    Passing `background=None` keeps the original synchronous behaviour (used by tests and
    any non-HTTP caller).
    """
    if not text or not (isinstance(verification_result, dict) and verification_result.get("success")):
        return {"applicable": False}
    started = time.monotonic()
    event = "EMAIL_VERIFICATION" if "[EMAIL VERIFICATION EVENT]" in text else "EMAIL_REGISTERED"
    try:
        if "[EMAIL REGISTERED EVENT]" in text:
            out = {"applicable": True, **_process_registration(text, verification_result, background)}
        elif "[EMAIL VERIFICATION EVENT]" in text:
            out = {"applicable": True, **_process_verification(text, verification_result, background)}
        else:
            return {"applicable": False}
    except Exception as exc:
        logger.error("email_registration error: %s", exc)
        return {"applicable": True, "ok": False, "event": event, "error": str(exc)}
    logger.info(
        "email_registration timing event=%s total_ms=%d ok=%s deferred=%s",
        event, int((time.monotonic() - started) * 1000), out.get("ok"), background is not None,
    )
    return out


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


# ── Resend in-flight guard (KAN-233 / U1b) ───────────────────────────────
# The 60s resend cooldown lives in column I ("Email Last Sent"), and it is stamped only
# AFTER the GAS mailer confirms ok (so a failed send does not eat the user's retry window).
# That leaves a real race: between "cooldown passed" and "stamp written" the row still looks
# resendable, so two fast clicks on "check again" both queue a mail and the KAN-51 cooldown is
# silently bypassed. An in-flight slot per row closes that window; the slot is released once
# the queued send settles (success, failure, or crash).
_RESEND_INFLIGHT: set[str] = set()
_RESEND_INFLIGHT_LOCK = threading.Lock()


def _resend_slot_acquire(slot_key) -> bool:
    """Claim the row's single in-flight resend slot. False means a send is already running."""
    with _RESEND_INFLIGHT_LOCK:
        k = str(slot_key)
        if k in _RESEND_INFLIGHT:
            return False
        _RESEND_INFLIGHT.add(k)
        return True


def _resend_slot_release(slot_key) -> None:
    with _RESEND_INFLIGHT_LOCK:
        _RESEND_INFLIGHT.discard(str(slot_key))


def _send_verification_email_guarded(email: str, verification_key: str, return_url: str | None,
                                     row_or_pk, slot_key) -> None:
    """Resend wrapper that always releases the in-flight slot, even if the send crashes."""
    try:
        _send_verification_email_bg(email, verification_key, return_url, row_or_pk)
    finally:
        _resend_slot_release(slot_key)


def _process_registration(text: str, vr: dict, background: BackgroundTasks | None = None) -> dict:
    email = (_extract_field(text, "Email") or "").lower().strip()
    if not email or "@" not in email:
        return {"ok": False, "event": "EMAIL_REGISTERED", "error": "Invalid or missing email address."}
    pk = _pubkey_for_sheet(vr, text)
    if not pk:
        return {"ok": False, "event": "EMAIL_REGISTERED", "error": "Could not read digital signature from submission."}

    existing = cds.find_by_public_key(pk)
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

            # Cooldown passed or no prior send — re-send the email.
            # Deferred when `background` is supplied: the GAS mailer's GET(20s)+POST(20s)
            # ladder must not sit in the request path (KAN-233).
            resend_email = existing.get("email") or email
            resend_url = _generation_source_url(text)

            # Reserve the row's one in-flight resend slot BEFORE queueing (U1b).
            if not _resend_slot_acquire(sheet_row):
                logger.info("EMAIL REGISTERED: resend already in flight for row=%s", sheet_row)
                return {"ok": True, "event": "EMAIL_REGISTERED",
                        "resent": False, "cooldown": True,
                        "retry_after_s": _RESEND_COOLDOWN_SECONDS,
                        "email": resend_email}

            if background is not None:
                try:
                    background.add_task(_send_verification_email_guarded, resend_email,
                                        existing_vk, resend_url, sheet_row, sheet_row)
                except Exception:
                    _resend_slot_release(sheet_row)
                    raise
                logger.info("EMAIL REGISTERED: resend queued for row=%s", sheet_row)
                return {"ok": True, "event": "EMAIL_REGISTERED",
                        "resent": True, "cooldown": False,
                        "email": resend_email,
                        "verification_email_queued": True,
                        "verification_email_sent": False,
                        "skipped": False}
            try:
                gas = _trigger_verification_email(resend_email, existing_vk, resend_url)
                if not gas.get("ok"):
                    return {"ok": False, "event": "EMAIL_REGISTERED",
                            "error": gas.get("error") or "Verification email could not be resent."}

                # Stamp last-sent timestamp
                cds.update_email_last_sent(sheet_row)
            finally:
                _resend_slot_release(sheet_row)
            logger.info("EMAIL REGISTERED: resent verification email for row=%s", sheet_row)
            return {"ok": True, "event": "EMAIL_REGISTERED",
                    "resent": True, "cooldown": False,
                    "email": existing.get("email") or email,
                    "verification_email_sent": True,
                    "skipped": False}

    # No existing row — fresh registration
    vk = secrets.token_urlsafe(32)
    if not cds.append_pending_row(email, pk, vk):
        return {"ok": False, "event": "EMAIL_REGISTERED", "error": "Failed to append Contributors Digital Signatures row."}

    return_url = _generation_source_url(text)
    if background is not None:
        # Row is already appended (fast Sheets API); the GAS send goes to the background so
        # the shop can show "check your inbox" immediately instead of spinning for ~40s.
        background.add_task(_send_verification_email_bg, email, vk, return_url, pk)
        logger.info("EMAIL REGISTERED: verification email queued for pk=%s", pk[:12])
        return {"ok": True, "event": "EMAIL_REGISTERED", "email": email,
                "verification_email_queued": True,
                "verification_email_sent": False, "skipped": False}

    gas = _trigger_verification_email(email, vk, return_url)
    if not gas.get("ok"):
        return {"ok": False, "event": "EMAIL_REGISTERED", "error": gas.get("error") or "Verification email could not be sent."}

    # Stamp last-sent on the newly appended row (find it by pk)
    fresh = cds.find_by_public_key(pk)
    if fresh and fresh.get("row"):
        cds.update_email_last_sent(fresh["row"])

    return {"ok": True, "event": "EMAIL_REGISTERED", "email": email,
            "verification_email_sent": True, "skipped": False}


def _process_verification(text: str, vr: dict, background: BackgroundTasks | None = None) -> dict:
    pk = _pubkey_for_sheet(vr, text)
    vk = cds.normalize_verification_key(_extract_field(text, "Verification Key") or "")
    email = (_extract_field(text, "Email") or "").lower().strip()
    if not pk or not vk:
        return {"ok": False, "event": "EMAIL_VERIFICATION", "error": "Could not read digital signature or verification key."}

    result = cds.consume_verification(pk, vk, email or None)
    outcome = result.get("outcome")
    if outcome == "activated":
        # Activation itself is complete once consume_verification returns. dao_members.json
        # is a DERIVED cache that agroverse.shop does not even read (it trusts this
        # response's emailRegistration.status), so it must not block the reply (KAN-233).
        if background is not None:
            background.add_task(_refresh_dao_members_cache_bg)
            return {"ok": True, "event": "EMAIL_VERIFICATION", "activated": True,
                    "cache_refresh": "queued"}
        cache = _trigger_dao_members_cache_refresh()
        if not cache.get("ok"):
            logger.warning("dao_members cache refresh failed after activation: %s", cache.get("error"))
        return {"ok": True, "event": "EMAIL_VERIFICATION", "activated": True,
                "cache_refresh": bool(cache.get("ok"))}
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


def _resolve_row(row_or_pk) -> int | None:
    """The background sender is handed a sheet row (resend) or a public key (fresh row)."""
    if isinstance(row_or_pk, int):
        return row_or_pk
    try:
        fresh = cds.find_by_public_key(row_or_pk)
    # BLE001 Best-effort row lookup inside the background send; caller already returned 200.
    except Exception as exc:  # noqa: BLE001
        logger.warning("could not resolve row for background email: %s", exc)
        return None
    return (fresh or {}).get("row")


def _send_verification_email_bg(email: str, verification_key: str,
                                return_url: str | None, row_or_pk) -> None:
    """Background sender: GAS mailer + last-sent stamp. Never raises into the request path.

    `update_email_last_sent` is stamped ONLY after GAS confirms ok, so a failed send does not
    trip the 60s resend cooldown (KAN-51) and the user can retry immediately.
    """
    started = time.monotonic()
    try:
        gas = _trigger_verification_email(email, verification_key, return_url)
        if not gas.get("ok"):
            logger.error("verification email FAILED in background: %s", gas.get("error") or gas)
            return
        row = _resolve_row(row_or_pk)
        if row:
            cds.update_email_last_sent(row)
        logger.info("verification email sent in background row=%s email_ms=%d",
                    row, int((time.monotonic() - started) * 1000))
    # BLE001 Background GAS send: must never raise after the request has returned 200.
    except Exception as exc:  # noqa: BLE001
        logger.error("verification email background task crashed: %s", exc)


def _refresh_dao_members_cache_bg() -> None:
    """Background wrapper around the cache refresh, keeping its bounded retries."""
    started = time.monotonic()
    try:
        cache = _trigger_dao_members_cache_refresh()
        if not cache.get("ok"):
            logger.warning("dao_members cache refresh failed in background: %s", cache.get("error"))
        else:
            logger.info("dao_members cache refresh done in background cache_ms=%d attempts=%s",
                        int((time.monotonic() - started) * 1000), cache.get("attempts"))
    # BLE001 Background task: a failure here must not surface as an activation error to a user already has a 200; logging is the only correct outcome.
    except Exception as exc:  # noqa: BLE001
        logger.error("dao_members cache refresh background task crashed: %s", exc)


def get_status(public_key_b64: str) -> dict:
    """Non-disclosing sign-in status for a digital signature (KAN-233).

    Lets the shop POLL instead of re-submitting [EMAIL REGISTERED EVENT] — that re-submit is
    what fired a fresh verification email on every "I've verified, check again" press.
    Never returns the email address or the verification key.
    """
    pk = (public_key_b64 or "").strip()
    if not pk:
        return {"status": "NONE", "resend_available_in_s": 0}
    try:
        rec = cds.find_by_public_key(pk)
    # BLE001 Status endpoint is read-only advisory; any failure degrades to UNKNOWN, not 500.
    except Exception as exc:  # noqa: BLE001
        logger.warning("email_registration status lookup failed: %s", exc)
        return {"status": "NONE", "resend_available_in_s": 0}
    if not rec:
        return {"status": "NONE", "resend_available_in_s": 0}
    status = (rec.get("status") or "").strip().upper() or "NONE"
    row = rec.get("row") or 0
    last_sent = None
    remaining = 0
    if row:
        last_sent = cds.get_email_last_sent(row)
        if status == "VERIFYING" and last_sent:
            dt = _parse_timestamp(last_sent)
            if dt:
                elapsed = (datetime.now(timezone.utc) - dt).total_seconds()
                remaining = max(0, int(_RESEND_COOLDOWN_SECONDS - elapsed))
    return {"status": status, "email_last_sent": last_sent, "resend_available_in_s": remaining}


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
