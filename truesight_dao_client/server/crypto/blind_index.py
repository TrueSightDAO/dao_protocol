"""Peppered blind index for owner emails.

Port of ``lineage-assets/scripts/lib/blind_index.py``, the canonical writer of
``trees/<token>.json``. The My Trees endpoint MUST derive the identical token or it
hands out paths that match no cache file, so this mirrors that implementation exactly
rather than reimplementing the idea:

    token = HMAC_SHA256(pepper, normalize(email))[:16]   # 16 hex chars = 64 bits

- ``normalize()`` lowercases + strips, so the same address always maps to the same token.
- The pepper is a SECRET (env ``OWNER_EMAIL_PEPPER``). It is NEVER committed and never
  logged. Without it the token reveals nothing.
- FAIL CLOSED: with no pepper configured this returns None, so nothing is published. An
  unpeppered hash would be reversible by guessing common emails.

Rotating the pepper invalidates every published token (all lookups break) -- treat it as
a key ceremony, not a config tweak.
"""

from __future__ import annotations

import hashlib
import hmac

PEPPER_ENV = "OWNER_EMAIL_PEPPER"
TOKEN_HEX_LEN = 16  # 64 bits -- collision-safe at our scale, keeps JSON small


def normalize(email: str) -> str:
    """Canonicalise an email so equal addresses map to equal tokens."""
    return (email or "").strip().lower()


def compute_owner_email_hash(email: str, pepper: str | None = None) -> str | None:
    """Return the peppered blind-index token for ``email``, or None.

    Returns None when the email is empty OR no pepper is configured (fail closed --
    never emit an unpeppered/reversible token).
    """
    if not normalize(email):
        return None
    key = (pepper or "").strip()
    if not key:
        return None
    digest = hmac.new(
        key.encode("utf-8"), normalize(email).encode("utf-8"), hashlib.sha256
    )
    return digest.hexdigest()[:TOKEN_HEX_LEN]
