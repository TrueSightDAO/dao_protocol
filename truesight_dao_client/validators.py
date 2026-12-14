"""Reusable per-attribute validators + normalizers for `build_event_cli`.

`build_event_cli(validators=..., normalizers=...)` already supports per-label
hooks — they just weren't being used. This module gives event modules a small
shared toolkit so the same checks (positive numbers, YYYYMMDD dates, currency
codes, URLs) don't get re-inlined everywhere.

Some validators (e.g. ``partner_contributor_name``) hit a live API for the
canonical allow-list so future LLMs / operators can't hallucinate names that
will silently break a downstream join. The fetch is cached for the process
lifetime; if the endpoint is unreachable the validator degrades to "allow"
and lets the GAS scanner be the strict gate.

Convention:
- A **validator** raises `ValueError(message)` if the value is invalid; otherwise returns `None`.
  `build_event_cli` catches the ValueError and exits with `parser.error(str(exc))`.
- A **normalizer** receives a string and returns a (cleaned) string. Runs after
  validation, so `currency_code` will see "usd" as valid (validator) AND
  return "USD" (normalizer).

Use as:

    from ..validators import (
        positive_number, yyyymmdd_date, currency_code,
        normalize_currency, normalize_date_to_yyyymmdd,
    )

    main = build_event_cli(
        event_name='CURRENCY CONVERSION EVENT',
        canonical_labels=[...],
        validators={
            'Source Amount': positive_number,
            'Source Currency': currency_code,
            ...
        },
        normalizers={
            'Source Currency': normalize_currency,
            'Conversion Date': normalize_date_to_yyyymmdd,
        },
    )

Known limitation:
    `build_event_cli` runs validators only on labels that received a value.
    A missing label (`--ledger-url` not passed at all) silently skips its
    validator — even if you wired the strict `google_sheets_url` (vs
    `_or_empty`) validator. So `required` here means "must not be empty
    when present", not "must always be present". The receiving GAS catches
    truly-missing required fields (e.g. validateManagedLedger rejects empty
    Ledger URL for Capital Injection) — fix flows back to the operator as
    a FAILED row in the intake sheet rather than a clean CLI error.
    Tracked as future work; closing it would require adding
    `required_labels=` to build_event_cli.
"""
from __future__ import annotations

import datetime
import functools
import json
import re
import urllib.error
import urllib.parse
import urllib.request


# ---------------------------------------------------------------------------
# Validators (raise ValueError on invalid; return None on valid)
# ---------------------------------------------------------------------------

def required(value: str) -> None:
    """Reject empty / whitespace-only values."""
    if value is None or not str(value).strip():
        raise ValueError("required field cannot be empty")


def positive_number(value: str) -> None:
    """Reject non-numeric, NaN, or non-positive values. Accepts comma thousands separators."""
    raw = str(value).replace(",", "").strip()
    try:
        n = float(raw)
    except (TypeError, ValueError):
        raise ValueError(f"must be a number (got {value!r})")
    if not (n > 0):
        raise ValueError(f"must be > 0 (got {value!r})")


def non_negative_integer(value: str) -> None:
    raw = str(value).replace(",", "").strip()
    try:
        n = int(raw)
    except (TypeError, ValueError):
        raise ValueError(f"must be an integer (got {value!r})")
    if n < 0:
        raise ValueError(f"must be >= 0 (got {value!r})")


def positive_integer(value: str) -> None:
    """Reject non-integer or non-positive (zero or negative) values."""
    raw = str(value).replace(",", "").strip()
    try:
        n = int(raw)
    except (TypeError, ValueError):
        raise ValueError(f"must be an integer (got {value!r})")
    if n <= 0:
        raise ValueError(f"must be > 0 (got {value!r})")


def year_value(value: str) -> None:
    """Accept a 4-digit calendar year (e.g. 2026). Empty allowed.

    Distinct from `yyyymmdd_date`: the Currencies tab `Year` column holds a
    plain year, so `--year 2026` must validate. (This label was previously
    mis-wired to `yyyymmdd_date`, which rejected every 4-digit year.)
    """
    raw = str(value or "").strip()
    if not raw:
        return
    if not re.fullmatch(r"\d{4}", raw):
        raise ValueError(f"must be a 4-digit year, e.g. 2026 (got {value!r})")
    n = int(raw)
    if not (1000 <= n <= 9999):
        raise ValueError(f"year out of range (got {value!r})")


def latitude(value: str) -> None:
    """Decimal degrees in [-90, 90]. Empty allowed (some events log lat/lng optionally)."""
    raw = str(value or "").strip()
    if not raw:
        return
    try:
        n = float(raw)
    except (TypeError, ValueError):
        raise ValueError(f"latitude must be a number (got {value!r})")
    if not (-90 <= n <= 90):
        raise ValueError(f"latitude must be in [-90, 90] (got {n})")


def longitude(value: str) -> None:
    """Decimal degrees in [-180, 180]. Empty allowed."""
    raw = str(value or "").strip()
    if not raw:
        return
    try:
        n = float(raw)
    except (TypeError, ValueError):
        raise ValueError(f"longitude must be a number (got {value!r})")
    if not (-180 <= n <= 180):
        raise ValueError(f"longitude must be in [-180, 180] (got {n})")


_YYYYMMDD = re.compile(r"^\d{8}$")
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def yyyymmdd_date(value: str) -> None:
    """Accepts YYYYMMDD or ISO YYYY-MM-DD; rejects anything else.

    Pair with `normalize_date_to_yyyymmdd` to canonicalize ISO → YYYYMMDD before send.
    """
    raw = str(value).strip()
    if _YYYYMMDD.match(raw):
        try:
            datetime.datetime.strptime(raw, "%Y%m%d")
        except ValueError as exc:
            raise ValueError(f"YYYYMMDD value {value!r} is not a real calendar date: {exc}")
        return
    if _ISO_DATE.match(raw):
        try:
            datetime.datetime.strptime(raw, "%Y-%m-%d")
        except ValueError as exc:
            raise ValueError(f"ISO date {value!r} is not a real calendar date: {exc}")
        return
    raise ValueError(f"must be YYYYMMDD or YYYY-MM-DD (got {value!r})")


_CURRENCY_START = re.compile(r"^[A-Za-z0-9]")
_CURRENCY_BAD = re.compile(r"[\x00-\x1f\x7f]")  # control chars only


def currency_code(value: str) -> None:
    """Accept a currency identifier string. Very loose by design — DAO
    currencies include fiat ISO codes ("USD", "BRL"), product SKUs with
    parens / commas / plus signs ("Cacao Almonds (KG)", "Amazon LFSEMINI ...
    + drawstring bag"), and equipment names. Just rejects empty, control
    chars, and inputs that don't start with a letter or digit."""
    raw = str(value).strip()
    if not raw:
        raise ValueError("currency cannot be empty")
    if not _CURRENCY_START.match(raw):
        raise ValueError(f"currency must start with a letter or digit (got {value!r})")
    if _CURRENCY_BAD.search(raw):
        raise ValueError(f"currency contains control characters (got {value!r})")


_URL = re.compile(r"^https?://", re.IGNORECASE)


def url_or_empty(value: str) -> None:
    """Empty is fine (e.g. offchain ledger URL); otherwise must look like http(s)://..."""
    raw = str(value).strip()
    if not raw:
        return
    if not _URL.match(raw):
        raise ValueError(f"must be empty or a http(s) URL (got {value!r})")


def google_sheets_url_or_empty(value: str) -> None:
    """Stricter than `url_or_empty`: must be a Google Sheets edit URL or empty."""
    raw = str(value).strip()
    if not raw:
        return
    if "docs.google.com/spreadsheets/d/" not in raw:
        raise ValueError(
            f"must be empty or a docs.google.com/spreadsheets/d/... URL (got {value!r})"
        )


def google_sheets_url(value: str) -> None:
    """Required (non-empty) Google Sheets edit URL. Use for events that won't
    accept the offchain default (e.g. Capital Injection)."""
    raw = str(value or "").strip()
    if not raw:
        raise ValueError("Google Sheets URL is required")
    if "docs.google.com/spreadsheets/d/" not in raw:
        raise ValueError(
            f"must be a docs.google.com/spreadsheets/d/... URL (got {value!r})"
        )


# ---------------------------------------------------------------------------
# Normalizers (return cleaned string)
# ---------------------------------------------------------------------------

def normalize_currency(value: str) -> str:
    """Strip + uppercase ISO-like currency codes; leave longer descriptive names alone.

    "usd" -> "USD"; "brl " -> "BRL"; "Brazilian Reis" -> "Brazilian Reis"
    (we don't uppercase multi-word names because the DAO catalog uses Title Case for SKU-style currencies)."""
    s = str(value or "").strip()
    if not s:
        return s
    return s.upper() if (len(s) <= 5 and s.isalpha()) else s


def normalize_number(value: str) -> str:
    """Strip whitespace + commas. Keeps the decimal as-is so the GAS parses it cleanly."""
    return str(value or "").strip().replace(",", "")


def normalize_date_to_yyyymmdd(value: str) -> str:
    """ISO YYYY-MM-DD → YYYYMMDD. Already-YYYYMMDD pass through."""
    raw = str(value or "").strip()
    if _ISO_DATE.match(raw):
        return raw.replace("-", "")
    return raw


def strip(value: str) -> str:
    return str(value or "").strip()


_EMAIL_IN_ANGLE_BRACKETS = re.compile(r"\s*<[^>]+>\s*")


def strip_email_addresses(value: str) -> str:
    """Remove email addresses in angle brackets from contributor strings.

    "Kimi Moon <admin+kimi@truesight.me>, Gary Teh" → "Kimi Moon, Gary Teh"
    Also strips dangling commas left behind after removal.
    """
    raw = str(value or "").strip()
    if not raw:
        return raw
    cleaned = _EMAIL_IN_ANGLE_BRACKETS.sub("", raw)
    # Remove any empty segments left behind (e.g. "Name , Other" → "Name, Other")
    parts = [p.strip() for p in cleaned.split(",") if p.strip()]
    return ", ".join(parts)


# ---------------------------------------------------------------------------
# API-backed validators (live allow-lists from deployed GAS endpoints)
# ---------------------------------------------------------------------------

# Deployed `listPartnerContributors` endpoint on `tdg_shipping_planner`. Same
# JSON the dapp/partner_check_in.html page consumes — so the dao_client CLI
# and the DApp dropdown stay in lockstep on what counts as a valid name.
# Override in tests via `set_partner_contributors_url(...)`.
_PARTNER_CONTRIBUTORS_URL = (
    "https://script.google.com/macros/s/"
    "AKfycbz5Tt_vz1X26i82yqlGUSI_OtCUEO31jImZH2tXfNaxMbfmJ01dkwUIEZDjsnd10xMbcg"
    "/exec?action=list_partner_contributors"
)


def set_partner_contributors_url(url: str) -> None:
    """Override the partner-contributors endpoint URL (for tests / staging)."""
    global _PARTNER_CONTRIBUTORS_URL
    _PARTNER_CONTRIBUTORS_URL = url
    fetch_partner_contributors.cache_clear()


@functools.lru_cache(maxsize=1)
def fetch_partner_contributors() -> tuple[str, ...]:
    """Fetch the canonical Contributor Name allow-list from the live GAS.

    Returns the tuple of distinct contributor display names, exactly as the
    DApp's partner-check-in dropdown sees them. Cached for the process
    lifetime — every CLI invocation is short-lived so a single fetch is fine.
    Returns an empty tuple on any network / parse failure so the calling
    validator can degrade to "allow" (the GAS scanner is the strict gate).
    """
    try:
        with urllib.request.urlopen(_PARTNER_CONTRIBUTORS_URL, timeout=10) as resp:
            payload = json.load(resp)
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
        return ()
    if payload.get("status") != "success":
        return ()
    partners = payload.get("data", {}).get("partners", [])
    seen: dict[str, None] = {}
    for p in partners:
        name = str(p.get("contributor") or "").strip()
        if name and name not in seen:
            seen[name] = None
    return tuple(seen)


# GitHub-raw snapshot of all DAO members (schema v3).
# Published by tokenomics/google_app_scripts/tdg_identity_management/dao_members_cache_publisher.gs.
_DAO_MEMBERS_JSON_URL = (
    "https://raw.githubusercontent.com/TrueSightDAO/treasury-cache/main/dao_members.json"
)


@functools.lru_cache(maxsize=1)
def fetch_dao_members() -> tuple[str, ...]:
    """Fetch the canonical DAO member name allow-list from the GitHub cache.

    Returns a tuple of distinct contributor display names exactly as they
    appear in dao_members.json (column A of Contributors contact information).
    Cached for the process lifetime.

    Returns an empty tuple on any network / parse failure so the calling
    validator can degrade to "allow" (the GAS scanner is the strict gate).
    """
    try:
        with urllib.request.urlopen(_DAO_MEMBERS_JSON_URL, timeout=15) as resp:
            payload = json.load(resp)
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
        return ()
    contributors = payload.get("contributors", [])
    seen: dict[str, None] = {}
    for c in contributors:
        name = str(c.get("name") or "").strip()
        if name and name not in seen:
            seen[name] = None
    return tuple(seen)


def dao_contributor_name(value: str) -> None:
    """Reject Contributor Name values not found in the DAO members cache.

    Source of truth: treasury-cache/dao_members.json on GitHub (published
    by the dao_members_cache_publisher GAS). Catches typos and LLM
    hallucinations that would silently break downstream joins.

    Strips email addresses in angle brackets before checking so inputs
    like "Kimi Moon <admin+kimi@truesight.me>" are validated as "Kimi Moon".

    Degrades to "allow" if the cache is unreachable so a network blip or a
    newly-registered contributor doesn't block legitimate submissions.
    The receiving GAS scanner still enforces correctness server-side.
    """
    raw = str(value or "").strip()
    if not raw:
        raise ValueError("contributor name cannot be empty")

    # Strip email addresses in angle brackets before validating.
    cleaned = _EMAIL_IN_ANGLE_BRACKETS.sub("", raw)

    # Multi-contributor strings are comma-separated; validate each part.
    names = [n.strip() for n in cleaned.split(",") if n.strip()]
    if not names:
        raise ValueError("contributor name cannot be empty")

    valid = fetch_dao_members()
    if not valid:
        return  # cache unreachable — let the GAS be the strict gate

    # Check each name against the roster.
    invalid: list[str] = []
    for name in names:
        if name not in valid:
            invalid.append(name)

    if not invalid:
        return

    # Helpful suggestions for typos.
    def _canon(s: str) -> str:
        return re.sub(r"[^a-z0-9]+", "", s.lower())

    msgs: list[str] = []
    for name in invalid:
        canon = _canon(name)
        near = [n for n in valid if _canon(n) == canon][:5]
        if not near:
            near = [n for n in valid if canon and (canon in _canon(n) or _canon(n) in canon)][:5]
        msg = f"{name!r} is not a known DAO contributor ({len(valid)} names in cache)."
        if near:
            msg += f" Did you mean one of: {near}?"
        msgs.append(msg)

    raise ValueError(" ".join(msgs))


def partner_contributor_name(value: str) -> None:
    """Reject Contributor Name values not on the live DAO Partners allow-list.

    Source of truth: deployed `tdg_shipping_planner.listPartnerContributors`
    GAS endpoint (same JSON `partner_check_in.html` consumes for its
    dropdown). Catches typos + LLM hallucinations that would otherwise
    silently break joins into Partner Check-ins / DAO Partners.

    Degrades to "allow" if the endpoint is unreachable so a network blip
    doesn't block legitimate submissions; the receiving GAS scanner still
    enforces correctness server-side.
    """
    raw = str(value or "").strip()
    if not raw:
        raise ValueError("contributor name cannot be empty")
    valid = fetch_partner_contributors()
    if not valid:
        return  # endpoint unreachable — let the GAS be the strict gate
    if raw in valid:
        return
    # Helpful suggestions for typos. Canonicalize by stripping non-alphanumerics
    # + lowercasing so "Wayne - UX APP" matches "Wayne - UX.APP" etc.
    def _canon(s: str) -> str:
        return re.sub(r"[^a-z0-9]+", "", s.lower())
    canon = _canon(raw)
    near = [n for n in valid if _canon(n) == canon][:5]
    if not near:
        near = [n for n in valid if canon and (canon in _canon(n) or _canon(n) in canon)][:5]
    msg = f"{raw!r} is not on the DAO Partners contributor list ({len(valid)} valid names)."
    if near:
        msg += f" Did you mean one of: {near}?"
    msg += " Pass --skip-name-check to override (e.g. for a partner you just onboarded that hasn't propagated yet)."
    raise ValueError(msg)


# ---------------------------------------------------------------------------
# Treasury-cache backed validators (fast GitHub raw JSON)
# ---------------------------------------------------------------------------

_TREASURY_CACHE_JSON_URL = (
    "https://raw.githubusercontent.com/TrueSightDAO/treasury-cache/main/dao_offchain_treasury.json"
)


@functools.lru_cache(maxsize=1)
def fetch_treasury_cache() -> dict:
    """Fetch the treasury cache JSON from GitHub raw.

    Returns the parsed dict on success, empty dict on any failure.
    Cached for the process lifetime.
    """
    try:
        with urllib.request.urlopen(_TREASURY_CACHE_JSON_URL, timeout=15) as resp:
            return json.load(resp)
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
        return {}


def inventory_item(value: str) -> None:
    """Reject inventory items not found in the treasury cache.

    Source of truth: treasury-cache/dao_offchain_treasury.json on GitHub.
    Validates against the `currency` field of each item.
    """
    raw = str(value or "").strip()
    if not raw:
        raise ValueError("inventory item cannot be empty")
    cache = fetch_treasury_cache()
    items = cache.get("items", [])
    valid = {str(i.get("currency") or "").strip() for i in items}
    valid.discard("")
    if not valid:
        return  # cache unreachable — let the GAS be the strict gate
    if raw in valid:
        return
    raise ValueError(f"{raw!r} is not a known inventory item ({len(valid)} items in cache).")


def manager_name(value: str) -> None:
    """Reject manager names not found in the treasury cache.

    Source of truth: treasury-cache/dao_offchain_treasury.json on GitHub.
    Validates against the `manager_name` field.
    """
    raw = str(value or "").strip()
    if not raw:
        raise ValueError("manager name cannot be empty")
    cache = fetch_treasury_cache()
    managers = cache.get("managers", [])
    valid = {str(m.get("manager_name") or "").strip() for m in managers}
    valid.discard("")
    if not valid:
        return  # cache unreachable — let the GAS be the strict gate
    if raw in valid:
        return
    raise ValueError(f"{raw!r} is not a known manager ({len(valid)} managers in cache).")


def ledger_name(value: str) -> None:
    """Reject ledger names not found in the treasury cache.

    Source of truth: treasury-cache/dao_offchain_treasury.json on GitHub.
    Validates against the `ledger_name` field.
    """
    raw = str(value or "").strip()
    if not raw:
        raise ValueError("ledger name cannot be empty")
    cache = fetch_treasury_cache()
    ledgers = cache.get("ledgers", [])
    valid = {str(l.get("ledger_name") or "").strip() for l in ledgers}
    valid.discard("")
    if not valid:
        return  # cache unreachable — let the GAS be the strict gate
    if raw in valid:
        return
    raise ValueError(f"{raw!r} is not a known ledger ({len(valid)} ledgers in cache).")


# ---------------------------------------------------------------------------
# QR code validators
# ---------------------------------------------------------------------------

# Two live QR conventions must both validate:
#   YYYYFARM_YYYYMMDD_SEQ       e.g. 2024OSCAR_20260121_32   (original)
#   YYYYFARM_CC_YYYYMMDD_SEQ    e.g. 2024OSCAR_CC_20260620_2  (product-type suffix)
#   YYYY_YYYYMMDD_SEQ           e.g. 2025_20261025_8         (no farm token)
# The farm segment is therefore OPTIONAL. It was previously required, which
# rejected every code from the no-farm-token batch convention outright and made
# report_sales.py unable to submit a sale for those bars at all (--item and
# --attr both route through this same validator, so there was no bypass).
# QR code families are OPAQUE ids, not a grammar. Live families include
# 2024OSCAR_20260121_32, 2024PAULO_20251036 (the date IS the sequence, no
# trailing _N), PLEDGE_2026*, LA_CC_*, DTS_*, MORRO_BAY_*, SFTF_* ... A regex
# "format" check therefore rejects valid codes and blocks legitimate events.
#
# Any regex here will be wrong for some family: each one we whitelisted only
# deferred the breakage to the next batch convention. The only cheap,
# authoritative test of "is this a real QR code" is the registry itself, so we
# ask it. If the registry is unreachable we degrade to allow (same convention
# as manager_name / inventory_item / ledger_name above) and let the receiving
# GAS be the strict gate.
_QR_LOOKUP_URL = "https://edgar.truesight.me/qr-code-check"


def set_qr_lookup_url(url: str) -> None:
    """Point the QR registry validator at a different endpoint (tests)."""
    global _QR_LOOKUP_URL
    _QR_LOOKUP_URL = url
    _fetch_qr_registry.cache_clear()


@functools.lru_cache(maxsize=4096)
def _fetch_qr_registry(qr_code: str) -> dict:
    """Fetch one QR code's registry record. Cached per process.

    Returns the parsed record on success, ``{}`` on any transport/parse
    failure (meaning "registry unavailable, unknown").
    """
    try:
        url = (
            f"{_QR_LOOKUP_URL}?qr_code="
            f"{urllib.parse.quote(qr_code, safe='')}&format=json"
        )
        with urllib.request.urlopen(url, timeout=15) as resp:
            payload = json.load(resp)
        if not isinstance(payload, dict):
            return {}
        # An infrastructure failure must never be read as "this code is
        # unregistered": that turns a credential problem into a HARD REJECT of
        # valid QR codes, inverting the documented fail-open. The endpoint now
        # answers 503 (caught as URLError below); this also covers a leaked or
        # legacy 200 body that is flagged the same way.
        if payload.get("infrastructure_error"):
            return {}
        return payload
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
        return {}


# Cheap structural sanity only: catches empty / whitespace / control chars /
# accidental multi-value strings. Deliberately says nothing about families.
_QR_CODE_UNSAFE = re.compile(r"[\x00-\x1f\x7f\s]")


def qr_code_registered(value: str) -> None:
    """Reject QR codes that are not present in the QR code registry.

    Replaces the old ``_QR_CODE_PATTERN`` grammar check, which was fragile: it
    rejected the entire ``2024PAULO_2025103x`` family (valid codes whose date
    doubles as the sequence) and blocked a real paid sale.

    Behaviour:
      * empty / whitespace / control chars  -> ValueError
      * registry unreachable                -> allow (GAS is the strict gate)
      * registry says not found             -> ValueError
      * registry returns a record           -> allow (status checks are the
        receiving workflow's job, not the CLI's)
    """
    raw = str(value or "").strip()
    if not raw:
        raise ValueError("QR code cannot be empty")
    if _QR_CODE_UNSAFE.search(raw):
        raise ValueError(
            f"QR code {raw!r} contains whitespace or control characters."
        )
    if len(raw) > 128:
        raise ValueError(f"QR code {raw!r} is implausibly long ({len(raw)} chars).")

    record = _fetch_qr_registry(raw)
    if not record:
        return  # registry unreachable or empty response -> let GAS decide
    if str(record.get("error") or "").strip():
        raise ValueError(
            f"QR code {raw!r} is not in the QR code registry "
            f"({record.get('error')})."
        )


# ---------------------------------------------------------------------------
# [QR CODE UPDATE EVENT] -- Tree Guardian Email (KAN-251)
# ---------------------------------------------------------------------------
_GUARDIAN_EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")

GUARDIAN_EMAIL_LABEL = "Tree Guardian Email"

# Labels whose change may only be authorised by the QR code's owner. This is a
# registry, not a one-off: the next owner-only control belongs in this tuple.
GUARDIAN_NAME_LABEL = "Tree Guardian Name"

# KAN-239 covers BOTH owner-gated controls. Gating only the email left the
# companion name field writable by any signer: an event carrying just
# "Tree Guardian Name:" produced an EMPTY gated list, so
# qr_update_ownership_gate() returned before it ever compared the signer to
# the owner -- any holder of an active key could rename any tree.
_OWNER_GATED_UPDATE_CONTROLS = (GUARDIAN_EMAIL_LABEL, GUARDIAN_NAME_LABEL)


def guardian_email_format(value: str) -> None:
    """Reject a malformed Tree Guardian Email before it reaches Edgar.

    Rejecting here is deliberately harsher than the GAS path, which silently
    drops a malformed value. A guardian address that looks populated but is
    unusable fails EVERY future guardian notification, and the failure only
    surfaces months later at certificate-send time.
    """
    raw = str(value or "").strip()
    if not raw:
        raise ValueError("Tree Guardian Email cannot be empty")
    if len(raw) > 254:
        raise ValueError(f"Tree Guardian Email is implausibly long ({len(raw)} chars).")
    if not _GUARDIAN_EMAIL_RE.match(raw):
        raise ValueError(
            f"Tree Guardian Email {raw!r} is not a valid email address "
            "(expected the same grammar the GAS parser accepts)."
        )


def qr_update_ownership_gate(
    fields: dict,
    submitter: str | None,
    *,
    is_governor: bool = False,
    is_sentinel: bool = False,
) -> None:
    """Enforce KAN-239 ownership on owner-gated QR update controls.

    The compare is signer-vs-Owner-Email (column L) -- deliberately NOT
    signer-vs-current-guardian. A guardian is frequently a different person
    from the owner (a parent buys, a child is guardian), so gating on the
    current guardian value would let whoever already holds that address keep
    it forever, and would lock the owner out of correcting their own record.

    ``Tree Guardian Email`` is never inferred from, and never written over,
    ``Owner Email``. They are separate columns holding separate people.

    Fail-open on an unreachable registry, matching :func:`qr_code_registered`:
    a transient outage at edgar must not convert into a hard reject of valid
    work. GAS remains the strict gate.

    Two authority levels (specified by Gary, 2026-12-13):

    * **Governors and Sentinels** hold platform-wide authority and may INSERT
      or UPDATE a guardian name at any time.
    * **Tree owners** are deliberately more restricted -- they do not have as
      much right on the platform. An owner may set a guardian name only while
      the tree is still unnamed (an insert). Once a guardian name has been
      assigned, changing it requires a governor or a Sentinel.

    The authority booleans arrive as keywords rather than being resolved here:
    this module knows nothing about the governor roster or the Sentinel flag,
    and resolving them would cost a registry read on every submission.
    """
    # A "--"-prefixed value is how a client says "leave the stored value
    # alone" (the GAS parser understands the same convention). Skip it HERE as
    # well as in the caller: the gate must not depend on the caller remembering
    # to blank a placeholder out, or the placeholder silently becomes a gated
    # write and valid work gets rejected.
    def _actual(value) -> str:
        """The value, or '' when the client said "leave the stored value alone".

        A "--"-prefixed value is that placeholder (the GAS parser understands
        the same convention). Skip it HERE as well as in the caller: the gate
        must not depend on the caller remembering to blank a placeholder out,
        or the placeholder silently becomes a gated write and valid work gets
        rejected.
        """
        text = str(value if value is not None else "").strip()
        return "" if text.startswith("--") else text

    gated = [
        label
        for label in _OWNER_GATED_UPDATE_CONTROLS
        if _actual(fields.get(label))
    ]
    if not gated:
        return

    # Governors and Sentinels: insert OR update, no ownership match and no
    # insert-once check. Their platform authority is broader than an owner's.
    if is_governor or is_sentinel:
        return

    qr_code = _actual(fields.get("QR Code"))
    if not qr_code:
        raise ValueError("QR Code is required to authorise a gated update.")

    record = _fetch_qr_registry(qr_code)
    if not record:
        return  # registry unreachable -> allow (see docstring)
    if str(record.get("error") or "").strip():
        # Do not turn "I could not read this QR code" into an ownership
        # verdict. Report the real problem instead.
        return

    owner = str(record.get("Owner Email") or "").strip().lower()
    if not owner:
        raise ValueError(
            f"QR code {qr_code!r} has no Owner Email recorded, so no one is "
            f"authorised to change {', '.join(gated)}."
        )

    signer = str(submitter or "").strip().lower()
    if not signer:
        raise ValueError(
            f"Changing {', '.join(gated)} on {qr_code!r} requires a signed "
            "submission: the signer's verified email must match the QR code owner."
        )
    if signer != owner:
        raise ValueError(
            f"Changing {', '.join(gated)} on {qr_code!r} is restricted to the "
            f"QR code owner ({owner}). This submission was signed by {signer}."
        )

    # The owner is verified. Now enforce insert-vs-update: an owner names a
    # tree ONCE, while it is still unnamed. Re-dedication is reserved for
    # governors and Sentinels (already returned above).
    #
    # This is why the fail-open MUST come first: an unreachable registry
    # returns {} and would otherwise be indistinguishable from "unnamed".
    if GUARDIAN_NAME_LABEL in gated:
        existing = str(record.get(GUARDIAN_NAME_LABEL) or "").strip()
        if existing:
            raise ValueError(
                f"Tree {qr_code!r} is already dedicated to {existing!r}. An "
                "owner may set a guardian name only while the tree is still "
                "unnamed; changing it afterwards requires a governor or a "
                "Sentinel."
            )


# Public name kept for backwards compatibility with existing callers.
def qr_code_format(value: str) -> None:
    """Alias of :func:`qr_code_registered` (registry-backed, family-agnostic)."""
    qr_code_registered(value)
