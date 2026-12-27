"""KAN-336 -- the destination allowlist for attachment -> GitHub uploads.

`github_upload.upload_if_referenced()` / `upload_all_if_referenced()` POST the attachment
bytes to WHATEVER ``github.com/<owner>/<repo>/(blob|tree)/<branch>/<path>`` URL appears in
the signed text. Nothing tied the owner, the repo, the branch, the path or the extension
to the event type or to the signer, so any ACTIVE key could plant a file at any path in
any repo ``DAO_PROTOCOL_GITHUB_PAT`` can write. Only *existing* files were safe
(`_put_file` returns early on GET 200) -- planting was not. Planting is enough: an
``.html`` in a Pages repo, a workflow ``.yml``, a ``.gs``/``.py`` a cron reads.

This module is the destination gate. A destination is accepted only when ALL of:

* the owner is ``TrueSightDAO`` and the repo is on the table below;
* the branch is one the rule allows (``main``);
* the path -- unquoted and normalised -- sits under one of the rule's prefixes and does
  not try to escape it (``..``, a leading ``/``, a backslash or an empty segment is refused);
* the file extension is on the rule's allowlist: media and documents only, so no
  executable/interpretable content (``.html``, ``.js``, ``.css``, ``.svg``, ``.yml``,
  ``.py``, ``.gs``, ``.sh``, ``.json``) can be planted even inside an allowed prefix --
  the one exception is a rule's ``suffixes``: a specific multi-dot name suffix, currently
  only ``<id>.layers.json`` inside a signer's own design folder;
* where the path is per-person (``agroverse-designs/designs/<folder>/...``) the folder must
  be ``sha256(verified ACTIVE signer email)`` -- the KAN-327 rule, restated here so the
  gate lives in one place.

No verified ACTIVE signer email -> refused.

``RULES`` is the inventory KAN-336 asked for: which events legitimately upload where. Each
rule names the flow that writes it. Widening it is a reviewed code change, not something
the sender composes in a message.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from urllib.parse import unquote

ALLOWED_OWNER = "truesightdao"

_MEDIA = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".heic", ".bmp"})
_DOCS = frozenset({".pdf"})
_SHEETS = frozenset({".csv", ".xlsx", ".xls"})
_TEXT = frozenset({".txt", ".md", ".log"})
_AUDIO = frozenset({".m4a", ".mp3", ".wav", ".ogg", ".aac", ".amr"})
_VIDEO = frozenset({".mp4", ".mov", ".webm"})

# Every destination in the inventory holds media or a document. Nothing a browser, a
# workflow runner or a cron can execute or interpret.
_ATTACHMENT_EXTS = _MEDIA | _DOCS | _SHEETS | _TEXT | _AUDIO | _VIDEO


@dataclass(frozen=True)
class UploadRule:
    """One allowed destination: a repo, its path prefixes, its extensions."""

    repo: str
    prefixes: tuple[str, ...]
    extensions: frozenset[str]
    branches: tuple[str, ...] = ("main",)
    # True when the first path segment under the prefix is sha256(signer email).
    signer_folder: bool = False
    # Specific multi-dot name suffixes this rule allows on top of `extensions` (e.g. the
    # white-label studio's "<id>.layers.json"). Narrower than an extension: the whole
    # suffix has to match, so a lone ".json" is still refused.
    suffixes: tuple[str, ...] = ()
    # True when files must sit at the repo root -- no "/" anywhere in the path.
    root_only: bool = False


RULES: tuple[UploadRule, ...] = (
    # Receipts, invoices, quotations, photos, voice notes: the attachment repo every
    # [CONTRIBUTION EVENT] / expense / [INVENTORY MOVEMENT] submission has filed into.
    UploadRule(".github", ("assets/",), _ATTACHMENT_EXTS),
    # FSVP compliance evidence: supplier documents and public declarations.
    UploadRule(
        "fda_fsvp",
        ("suppliers/", "public_declarations/"),
        _MEDIA | _DOCS | _SHEETS | _TEXT,
    ),
    # Store interaction photos and invoice scans (machine-owned repo, appended by Edgar).
    UploadRule("store_interaction_attachments", ("invoices/",), _MEDIA | _DOCS),
    # QR label PNGs -- the native mint writes these itself; kept for parity.
    UploadRule("lineage-assets", ("pngs/",), frozenset({".png"})),
    # SunMint tree planting photos.
    UploadRule("sunmint", ("images/",), _MEDIA),
    # Customer designs: one folder per customer, bound to the verified signer (KAN-327).
    # The white-label studio (js/white-label.js) saves a trio per design -- <id>.png,
    # <id>.bg.png and <id>.layers.json -- and the gallery / "Edit a copy" / reorder flows
    # all read the layers file back. The repo is private and not served by Pages, so a
    # JSON file there cannot execute.
    UploadRule(
        "agroverse-designs",
        ("designs/",),
        _MEDIA,
        signer_folder=True,
        suffixes=(".layers.json",),
    ),
    # [NOTARIZATION EVENT] (dapp/notarize.html): the notarized document lands at the ROOT
    # of this repo as <YYYYMMDDHHMMSS>_<contributor>_<filename>. There are no subfolders,
    # so a path containing "/" is refused.
    UploadRule("notarizations", ("",), _MEDIA | _DOCS, root_only=True),
)


def signer_folder(email: str) -> str:
    """The per-person folder of a verified signer: sha256 of the lowercased email."""
    return hashlib.sha256(email.strip().lower().encode()).hexdigest()


def rule_for(repo: str | None) -> UploadRule | None:
    key = (repo or "").strip().lower()
    return next((r for r in RULES if r.repo.lower() == key), None)


def _clean_path(path: str | None) -> str | None:
    """The path as GitHub will read it, or None when it is not a safe file path."""
    raw = unquote(path or "")
    if not raw or raw.startswith("/") or "\\" in raw:
        return None
    parts = raw.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    return "/".join(parts)


def _extension(path: str) -> str:
    name = path.rsplit("/", 1)[-1]
    return ("." + name.rsplit(".", 1)[1]).lower() if "." in name else ""


def _extension_allowed(rule: UploadRule, path: str) -> bool:
    """Is the path's name on the rule's extension list, or one of its named suffixes?"""
    if _extension(path) in rule.extensions:
        return True
    name = path.rsplit("/", 1)[-1].lower()
    # Something must precede the suffix: a bare ".layers.json" is not a design id.
    return any(name.endswith(sfx) and len(name) > len(sfx) for sfx in rule.suffixes)


def check_destination(
    owner: str | None,
    repo: str | None,
    branch: str | None,
    path: str | None,
    signer_email: str | None = None,
) -> tuple[bool, str]:
    """May this attachment be written to <owner>/<repo>@<branch>:<path>? -> (ok, reason)."""
    if not (signer_email or "").strip():
        return False, "no verified ACTIVE signer"
    if (owner or "").strip().lower() != ALLOWED_OWNER:
        return False, f"owner {owner!r} is not {ALLOWED_OWNER}"
    rule = rule_for(repo)
    if rule is None:
        return False, f"repo {repo!r} is not an allowlisted attachment destination"
    cleaned = _clean_path(path)
    if cleaned is None:
        return False, f"unsafe path {path!r}"
    if (branch or "").strip() not in rule.branches:
        return False, f"branch {branch!r} is not allowed for {rule.repo}"
    prefix = next((p for p in rule.prefixes if cleaned.startswith(p)), None)
    if prefix is None:
        return False, f"path {cleaned!r} is outside {rule.repo}'s prefixes {rule.prefixes}"
    if rule.root_only and "/" in cleaned:
        return False, f"{rule.repo} only accepts files at the repo root, not {cleaned!r}"
    if not _extension_allowed(rule, cleaned):
        ext = _extension(cleaned)
        return False, f"extension {ext or '(none)'} is not allowed in {rule.repo}"
    if rule.signer_folder:
        folder = cleaned[len(prefix) :].split("/", 1)[0]
        if folder != signer_folder(signer_email or ""):
            return False, f"folder {folder!r} is not the signer's own folder"
    return True, "ok"
