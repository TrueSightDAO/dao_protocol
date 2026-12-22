#!/usr/bin/env python3
"""Native port of the Apps Script `[PAYOUT REGISTRATION]` handler (KAN-286).

GAS source (tokenomics): google_app_scripts/
1MnAsIQAxcSfZO_hALOtMFJ4y1k4OnqeXKMwYs6xev600rPNUYepqcXsT/
process_payout_registration_telegram_logs.js

DRAFT skeleton: parse(), the mask helpers and the privacy invariants are
implemented and tested. claim()/release()/handle() are deliberately NOT
implemented, so SPEC carries handler=None and is NOT passed to register().

A [PAYOUT REGISTRATION] payload is a planter DECLARING the PIX key to be paid
at (SS11) -- the sibling of [PAYOUT EVENT] (SS12), which is the RECEIPT of a
transfer. The two must never be conflated.

PRIVACY INVARIANTS (SS11.2 / SS11.3) -- the reason this port is careful:

* the raw PIX key goes to exactly ONE place: Event.private_row(), which feeds
  the private, governor-only `cfr program` sheet append. It is never logged,
  never put in an event payload, never committed to a public repo.
* everything else -- the shadow/parity join key, any display, any diff -- uses
  pk_hash (a public key fingerprint, SS11.1) or pix_key_masked.
* Event.__repr__ and Event.safe_dict() are the only sanctioned views of a
  parsed event; both omit the raw key.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .base import FlowSpec, register

FLOW = "payout_registration"
TAG = "[PAYOUT REGISTRATION]"

GAS_ACTION = "processPayoutRegistrationsFromTelegramChatLogs"
CLAIMED_BY = "Edgar native (KAN-286)"

# Intake: the ops workbook's `Telegram Chat Logs` tab (READ-ONLY natively).
OPS_SHEET_ID = "1qbZZhf-_7xzmDTriaJVWj6OZshyQsFkdsAV8-pyzASQ"
CHAT_LOGS_TAB = "Telegram Chat Logs"

# Output: the private, governor-only `cfr program` tab the GAS creates.
PAYOUT_REGISTRATIONS_TAB = "Payout Registrations"

CL_UPDATE_ID_COL = 0  # A
CL_MESSAGE_ID_COL = 3  # D
CL_MESSAGE_COL = 6  # G

# The GAS pre-write rejections, verbatim.
STATUS_REJECTED_NO_UPDATE_ID = "REJECTED_NO_TELEGRAM_UPDATE_ID"
STATUS_REJECTED_MISSING_PK_HASH = "REJECTED_MISSING_PK_HASH"

# Everything after the terminator (signature, request id, footer) is not payload.
TERMINATOR = "--------"

_FIELD_RE = re.compile(r"^([A-Za-z][A-Za-z0-9_\s/\-()]*):\s*(.*)$")
_NON_KEY_CHARS = re.compile(r"[^a-z0-9]+")
_UUID_PREFIX_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}", re.IGNORECASE)
_PENDING_RE = re.compile(r"\(pending governor assignment\)", re.IGNORECASE)
_NA_RE = re.compile(r"n/a", re.IGNORECASE)

# Canonical label -> field name. Labels are normalised first, so
# "Planting Identity (pk_hash)" arrives here as "planting_identity_pk_hash".
_KEY_ALIASES = {
    "pk_hash": "pk_hash",
    "planting_identity": "pk_hash",
    "planting_identity_pk_hash": "pk_hash",
    "program": "program_slug",
    "program_name": "program_slug",
    "program_slug": "program_slug",
    "pix_key": "pix_key",
    "pix_key_type": "pix_key_type",
    "pix_key_masked": "pix_key_masked",
    "masked_pix_key": "pix_key_masked",
    "submission_source": "submission_source",
}


def normalize_key(label: str) -> str:
    """`PIX Key Type` -> `pix_key_type` (mirrors payoutRegNormKey_)."""
    return _NON_KEY_CHARS.sub("_", str(label or "").strip().lower()).strip("_")


def clean_value(value: object) -> str:
    """The GAS payoutRegCleanValue_: both placeholder spellings mean empty."""
    text = str(value if value is not None else "").strip()
    if not text:
        return ""
    if _PENDING_RE.fullmatch(text) or _NA_RE.fullmatch(text):
        return ""
    return text


def is_registration(text: str) -> bool:
    """True only when the tag is the FIRST non-empty line.

    A submission that merely MENTIONS the tag in its description is not a
    registration (mirrors isPayoutRegistrationEvent_).
    """
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        return line.startswith(TAG)
    return False


def parse_fields(text: str) -> dict:
    """Parse `- Field: value` lines, exactly as the GAS parser does.

    * the tag line and blank lines are skipped;
    * a line that is exactly the terminator stops accumulation, so the trailing
      signature / request-transaction-id prose cannot fold into the last field;
    * a non-field line continues the previous field.
    """
    fields = {}
    last_key = None
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith(TAG):
            continue
        if line == TERMINATOR:
            last_key = None
            continue
        is_field = line.startswith("-")
        probe = line[1:].strip() if is_field else line
        match = _FIELD_RE.match(probe)
        if is_field and match:
            normalized = normalize_key(match.group(1))
            key = _KEY_ALIASES.get(normalized, normalized)
            fields[key] = match.group(2).strip()
            last_key = key
        elif last_key is not None:
            existing = fields.get(last_key, "")
            fields[last_key] = (existing + " " + line).strip() if existing else line
    return fields


def mask_key(key: str, key_type: str = "") -> str:
    """Derive a display-safe mask from a raw key. NEVER returns the raw value.

    Faithful to the GAS payoutRegMaskKey_, including branch order:

        CPF   111.444.777-35       -> ***.***.***-35
        CNPJ  11.222.333/0001-99   -> **.***.***/****-99
        email a@example.com        -> a***@example.com
        phone +55 11 99999-8888    -> *****8888
        EVP   <uuid>               -> ****...last4
        other                      -> ****last4 (or **** when too short)
    """
    value = str(key if key is not None else "").strip()
    if not value:
        return ""
    kind = str(key_type or "").strip().upper()
    digits = re.sub(r"\D", "", value)
    if kind == "CPF" or len(digits) == 11:
        return "***.***.***-" + digits[-2:]
    if kind == "CNPJ" or len(digits) == 14:
        return "**.***.***/****-" + digits[-2:]
    if kind == "EMAIL" or "@" in value:
        return value[0] + "***" + value[value.index("@") :]
    if kind == "PHONE" or (value[0] == "+" and len(digits) >= 10):
        return "*****" + digits[-4:]
    if kind == "EVP" or _UUID_PREFIX_RE.match(value):
        return "****..." + value[-4:]
    return ("****" + value[-4:]) if len(value) > 4 else "****"


@dataclass(frozen=True)
class Event:
    """One parsed `[PAYOUT REGISTRATION]` payload.

    pix_key is RAW and is the single secret field here: it carries repr=False
    so it cannot slip into a traceback or a log line, and it is absent from
    safe_dict(). private_row() is the one sanctioned reader.
    """

    telegram_update_id: str = ""
    telegram_message_id: str = ""
    pk_hash: str = ""
    program_slug: str = ""
    pix_key_type: str = ""
    pix_key: str = field(default="", repr=False)
    pix_key_masked: str = ""
    submission_source: str = ""

    def safe_dict(self) -> dict:
        """The loggable / joinable view of the event. Never contains the key."""
        return {
            "telegram_update_id": self.telegram_update_id,
            "telegram_message_id": self.telegram_message_id,
            "pk_hash": self.pk_hash,
            "program_slug": self.program_slug,
            "pix_key_type": self.pix_key_type,
            "pix_key_masked": self.pix_key_masked,
            "submission_source": self.submission_source,
        }

    def private_row(self) -> dict:
        """The ONLY sanctioned consumer of the raw key: the private-sheet append.

        Feeds the private, governor-only `cfr program` tab (SS11.2). Never pass
        the result to a log, an event payload, or a public repo.
        """
        row = self.safe_dict()
        row["pix_key"] = self.pix_key
        return row


def parse(text: str) -> Event:
    """Parse one signed payload into an Event."""
    fields = parse_fields(text)
    pix_type = clean_value(fields.get("pix_key_type", ""))
    pix_key = clean_value(fields.get("pix_key", ""))
    declared_mask = clean_value(fields.get("pix_key_masked", ""))
    return Event(
        pk_hash=clean_value(fields.get("pk_hash", "")),
        program_slug=clean_value(fields.get("program_slug", "")),
        pix_key_type=pix_type,
        pix_key=pix_key,
        pix_key_masked=declared_mask or mask_key(pix_key, pix_type),
        submission_source=clean_value(fields.get("submission_source", "")),
    )


def rejection_reason(event: Event, *, telegram_update_id: str = "") -> str:
    """The GAS pre-write validation, in GAS's own order. "" means accepted.

    Verbatim order: an intake row with no Update ID is rejected first, then a
    payload with no pk_hash -- because the public key IS the identity (SS11.1),
    so without it there is nothing to pay.
    """
    update_id = (telegram_update_id or event.telegram_update_id).strip()
    if not update_id:
        return STATUS_REJECTED_NO_UPDATE_ID
    if not event.pk_hash:
        return STATUS_REJECTED_MISSING_PK_HASH
    return ""


def dedupe_key(text: str) -> str:
    """Stable NON-PII join key for the shadow/parity log: the planter's pk_hash.

    pk_hash is a PUBLIC key fingerprint (SS11.1) and is what the GAS upsert keys
    on, so a shadowed plan joins the row Apps Script actually wrote. The raw PIX
    key must never be used here -- the shadow log masks its key, and a masked key
    cannot be joined, so parity would report the entry unparifiable rather than
    leaking the value.
    """
    return parse(text).pk_hash


# NOT registered: handler is None and replaces_actions is empty on purpose.
# Registration lands in the follow-up PR that implements handle() together with
# the confirmed claim marker -- until then arming this flow could neither do
# the work nor suppress the GAS webhook it is meant to replace.
# Registered with handler=None: the framework's `named but not implemented yet`
# state. The runner reports it `failed` rather than letting it look like success,
# so the flow can never take a native path until handle() lands. Arming is a
# separate act and stays with Envoy/Gary.
SPEC = register(
    FlowSpec(
        name=FLOW,
        event_tags=(TAG,),
        spreadsheet_id=OPS_SHEET_ID,
        handler=None,
        dedupe_key=dedupe_key,
    )
)
