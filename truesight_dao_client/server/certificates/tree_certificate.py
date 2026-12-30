"""Issue a tree's Certificate of Tree Guardianship from Edgar, the moment it can be issued.

A certificate needs two facts on the ledger: the QR is linked to a planted tree
(``[TREE PLANTING LINK EVENT]``) and the tree has a guardian name (col AD, written by a
signed ``[QR CODE UPDATE EVENT]``). Whichever lands second calls :func:`issue_for_qr`,
which, per sops/SUNMINT_CERTIFICATE_ISSUE_SOP.md:

1. reads col AD as the awardee -- never a caller-supplied name (SOP rev8, section 7);
2. resolves the tree from 'SunMint Tree Planting' (exactly one row linked to the QR, col
   R; canonical tree id = col D), its farm by GPS proximity to 'SunMint Plots', and the
   bag's origin from the QR row;
3. renders with the vendored canonical renderer, the INSTITUTIONAL variant only (SOP
   2.1), signed with Sophia's private mark from ``signature_assets`` -- the renderer
   itself refuses to finish unless the certificate's QR decodes to the registry payload
   (the section 4 gate);
4. uploads ``lineage-assets/certs/<qr_id>__cert.pdf`` through the Contents API and
   verifies the blob SHA GitHub stored (never a raw-CDN read: SOP section 8);
5. sends lineage-assets a ``repository_dispatch`` (type ``sync-lineage-assets``) that runs
   ``sync-lineage-assets.yml``, so ``qrs/`` (the provenance page) and the My Trees
   ``trees/`` cache pick the link up now rather than at the next (often late) cron.
   repository_dispatch needs only Contents: write on DAO_PROTOCOL_GITHUB_PAT; the
   workflow_dispatch API needs Actions: write, which that PAT lacks (HTTP 403).

My Trees and truesight.me/qr show the download link by probing exactly that path, so
the upload IS the reference -- no manifest field to write.

One certificate per QR: an existing PDF is never overwritten -- a certificate is a durable
record -- with ONE exception (Gary, 2026-12-25): when a verified governor/admin renames the
guardian (the KAN-311 override path in ``native/qr_code_update.py``), the caller passes
``reissue=True`` and the PDF is re-rendered from the new col AD name and replaced in place,
at the same path, so every existing link keeps working. Every failure
is logged and returned, never raised: a certificate problem must not fail -- and so
replay -- the ledger event that triggered it.

Mode flag ``DAO_PROTOCOL_TREE_CERTS`` = ``off`` (default) | ``on``. The renderer needs
OS packages on the Edgar box (libzbar0, fonts-dejavu-extra, fonts-urw-base35), so the
flag stays off until they are installed.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import requests

from ..config import get_settings
from ..sheets import base as sheets
from . import plot_proximity

logger = logging.getLogger("dao_protocol.tree_certificate")

MODE_ENV = "DAO_PROTOCOL_TREE_CERTS"

MAIN_LEDGER_ID = "1GE7PUq-UT6x2rBN-Q2ksogbWpgyuh2SaxJyG_uEK6PU"
QR_TAB = "Agroverse QR codes"
OPS_SHEET_ID = "1qbZZhf-_7xzmDTriaJVWj6OZshyQsFkdsAV8-pyzASQ"
SUNMINT_TAB = "SunMint Tree Planting"
PLOTS_TAB = "SunMint Plots"

# Agroverse QR codes (0-based).
QR_COL, QR_STATUS_COL, GUARDIAN_NAME_COL = 0, 3, 29
QR_CURRENCY_COL = 8  # Currency (product) -- a tree-planting pledge has no cacao batch
LINKED_STATUS = "ASSIGNED_TO_TREE"

# SunMint Tree Planting (0-based), as issue_tree_certificate.py reads them.
T_MSG_ID, T_STATUS_DATE, T_PHOTO = 3, 6, 8
T_LAT, T_LON, T_STATUS, T_SPECIES = 10, 11, 12, 13
T_PLANTING_TIME, T_LINKED_QR = 16, 17

ASSETS_REPO = "TrueSightDAO/lineage-assets"
SYNC_EVENT = "sync-lineage-assets"  # repository_dispatch type sync-lineage-assets.yml listens for
MARK_REPO = "TrueSightDAO/signature_assets"
MARK_PATH = "sophia_truesight/sophia_truesight_signature_mark.png"
VARIANT = "institutional"

HERE = Path(__file__).resolve().parent
RENDERER = HERE / "render_sunmint_certificate.py"
BORDER = HERE / "certificate_border.png"
RENDER_TIMEOUT_S = 300
API = "https://api.github.com"

_SAFE_QR = re.compile(r"^[A-Za-z0-9_\-]+$")


class CertificateSkip(Exception):
    """Not issuable yet (or ever, automatically): logged and reported, not an error."""


@dataclass
class Outcome:
    status: str  # off | skipped | exists | published | failed
    qr_code: str
    reason: str = ""
    path: str = ""
    synced: bool = False

    def as_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if v not in ("", False)}


def enabled() -> bool:
    return os.environ.get(MODE_ENV, "off").strip().lower() == "on"


def certificate_path(qr_code: str) -> str:
    return f"certs/{qr_code}__cert.pdf"


def _cell(row: list, idx: int) -> str:
    if idx < len(row) and row[idx] is not None:
        return str(row[idx]).strip()
    return ""


def _header_index(header: list, wanted: str) -> int | None:
    want = " ".join(wanted.lower().split())
    for i, h in enumerate(header):
        if " ".join(str(h).lower().split()) == want:
            return i
    return None


# --- resolution ------------------------------------------------------------------


def qr_facts(qr_rows: list, qr_code: str) -> dict:
    """Status, guardian name (AD) and the bag's origin (farm name + state) for the QR."""
    if not qr_rows:
        raise CertificateSkip("QR codes tab is empty")
    header = qr_rows[0]
    for row in qr_rows[1:]:
        if _cell(row, QR_COL) != qr_code:
            continue
        fi, si = _header_index(header, "farm name"), _header_index(header, "state")
        return {
            "status": _cell(row, QR_STATUS_COL).upper(),
            "guardian_name": _cell(row, GUARDIAN_NAME_COL),
            "farm_name": _cell(row, fi) if fi is not None else "",
            "state": _cell(row, si) if si is not None else "",
            "currency": _cell(row, QR_CURRENCY_COL),
        }
    raise CertificateSkip("QR code not found")


def tree_row(sunmint_rows: list, qr_code: str) -> list:
    """The ONE planted tree linked to the QR (col R). Zero or several is a stop."""
    matches = [r for r in sunmint_rows[1:] if _cell(r, T_LINKED_QR) == qr_code]
    if not matches:
        raise CertificateSkip("no SunMint tree row is linked to this QR (a plot-only link?)")
    if len(matches) > 1:
        ids = [_cell(r, T_MSG_ID) for r in matches]
        raise CertificateSkip(f"linked to {len(matches)} trees {ids}; resolve the duplicate first")
    row = matches[0]
    if not _cell(row, T_MSG_ID):
        raise CertificateSkip("tree row has no col D tree id")
    return row


def _display_date(raw: str) -> str:
    """``20260924`` -> ``24 September 2026``. Other shapes pass through."""
    if re.fullmatch(r"\d{8}", raw or ""):
        try:
            d = datetime(int(raw[:4]), int(raw[4:6]), int(raw[6:8]))
        except ValueError:
            return raw
        return f"{d.day} {d.strftime('%B')} {d.year}"
    return raw or ""


def planted_date(row: list) -> str:
    """'Tree Planting Time' (planter's own offset) over 'Status date' (UTC day, may be +1)."""
    raw = _cell(row, T_PLANTING_TIME)
    if raw:
        try:
            d = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return f"{d.day} {d.strftime('%B %Y')}"
        except ValueError:
            pass
    return _display_date(_cell(row, T_STATUS_DATE))


def coords_line(lat: float, lon: float) -> str:
    ns = "S" if lat < 0 else "N"
    ew = "W" if lon < 0 else "E"
    return f"{abs(lat):.6f}° {ns},   {abs(lon):.6f}° {ew}"


def farm_line(lat: float | None, lon: float | None, plot_rows: list) -> str:
    """The planting farm by GPS proximity; blank when not clearly one plot (never a guess)."""
    if lat is None or lon is None:
        return ""
    res = plot_proximity.nearest_plot(lat, lon, plot_proximity.load_plots(plot_rows))
    if not res.get("ok"):
        logger.info("tree_certificate: farm omitted -- %s", res.get("reason"))
        return ""
    return res.get("farm_display") or ""


def is_pledge(currency: str) -> bool:
    """A tree-planting pledge QR (e.g. Butterfly Effect Club) -- not a cacao product."""
    return "tree planting pledge" in str(currency or "").lower()


_GITHUB_PAGE = re.compile(r"^https?://github\.com/([^/]+)/([^/]+)/(?:tree|blob|raw)/(.+)$")


def photo_fetch_url(url: str) -> str:
    """A github.com page URL (``/tree/``, ``/blob/``, ``/raw/``) -> its raw file URL.

    CFR plantings record the photo as a github.com tree URL, which serves HTML; the
    renderer needs the image bytes. Every other URL passes through unchanged.
    """
    u = str(url or "").strip()
    m = _GITHUB_PAGE.match(u)
    if not m:
        return u
    owner, repo, rest = m.groups()
    return f"https://raw.githubusercontent.com/{owner}/{repo}/{rest.split('?')[0]}"


def build_config(qr_code: str, awardee: str, facts: dict, row: list, plot_rows: list) -> dict:
    """The renderer config. Every key the renderer prints unconditionally is set."""
    lat = lon = None
    try:
        lat, lon = float(_cell(row, T_LAT)), float(_cell(row, T_LON))
    except ValueError:
        lat = lon = None
    photo = _cell(row, T_PHOTO)
    photo = photo_fetch_url(photo) if photo.lower().startswith("http") else ""
    species = _cell(row, T_SPECIES)
    origin = ", ".join(b for b in (facts.get("farm_name"), facts.get("state")) if b)
    if is_pledge(facts.get("currency", "")):
        origin = ""  # a tree-planting pledge QR has no cacao batch behind it
    from .render_sunmint_certificate import DEFAULTS

    cfg = {
        "qr_id": qr_code,
        "awardee": awardee,
        "ledger_ref": _cell(row, T_MSG_ID),
        "date_display": planted_date(row),
        "location_line": farm_line(lat, lon, plot_rows),
        "coords_line": coords_line(lat, lon) if lat is not None else "",
        "species_line": f"Species: {species}" if species else "",
        "batch_line": f"Linked cacao batch: {origin}" if origin else "",
        "with_photo": bool(photo),
        "border": str(BORDER),
        # Institutional ONLY (SOP 2.1): both variants land on the same __cert.pdf path.
        "variants": {VARIANT: DEFAULTS["variants"][VARIANT]},
    }
    if photo:
        cfg["photo_url"] = photo
    return cfg


# --- GitHub ------------------------------------------------------------------------


def _headers() -> dict:
    token = (get_settings().github_pat or "").strip()
    if not token:
        raise RuntimeError("DAO_PROTOCOL_GITHUB_PAT is not configured")
    return {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}


def certificate_sha(qr_code: str) -> str | None:
    """Blob SHA of the published certificate, or None when there is none."""
    url = f"{API}/repos/{ASSETS_REPO}/contents/{certificate_path(qr_code)}"
    r = requests.get(url, headers=_headers(), timeout=30)
    if r.status_code == 200:
        return str(((r.json() or {}) if r.content else {}).get("sha") or "") or "unknown"
    if r.status_code == 404:
        return None
    raise RuntimeError(f"certificate probe HTTP {r.status_code}")


def certificate_exists(qr_code: str) -> bool:
    return certificate_sha(qr_code) is not None


def fetch_mark(dest: Path) -> Path:
    url = f"{API}/repos/{MARK_REPO}/contents/{MARK_PATH}"
    r = requests.get(
        url, headers={**_headers(), "Accept": "application/vnd.github.raw"}, timeout=60
    )
    if r.status_code != 200 or not r.content:
        raise RuntimeError(f"signature mark fetch HTTP {r.status_code}")
    dest.write_bytes(r.content)
    return dest


def git_blob_sha(data: bytes) -> str:
    h = hashlib.sha1()
    h.update(b"blob %d\0" % len(data))
    h.update(data)
    return h.hexdigest()


def upload(qr_code: str, pdf: bytes, replace_sha: str | None = None) -> str:
    """Create certs/<qr>__cert.pdf, or replace it when ``replace_sha`` (the blob being
    replaced) is given -- the governor-rename re-issue only. Verifies the stored blob."""
    path = certificate_path(qr_code)
    body = {
        "message": (
            f"Certificate {qr_code} re-issued by Edgar: guardian renamed by governor/admin"
            if replace_sha
            else f"Certificate {qr_code} issued by Edgar on tree link"
        ),
        "content": base64.b64encode(pdf).decode("ascii"),
        "branch": "main",
    }
    if replace_sha:
        body["sha"] = replace_sha
    r = requests.put(
        f"{API}/repos/{ASSETS_REPO}/contents/{path}",
        headers=_headers(),
        json=body,
        timeout=120,
    )
    if replace_sha and r.status_code in (409, 422):
        raise RuntimeError(f"re-issue conflict HTTP {r.status_code}: certificate changed meanwhile")
    if r.status_code == 422:  # created by a concurrent issue between probe and PUT
        raise CertificateSkip("certificate appeared while rendering; kept the existing one")
    if r.status_code not in (200, 201):
        raise RuntimeError(f"upload HTTP {r.status_code}: {r.text[:200]}")
    remote = ((r.json() or {}).get("content") or {}).get("sha")
    if remote != git_blob_sha(pdf):
        raise RuntimeError(f"upload verification failed: remote blob {remote!r}")
    return path


def dispatch_sync() -> bool:
    """Run lineage-assets' sync now so qrs/ and the My Trees cache carry the link."""
    try:
        r = requests.post(
            f"{API}/repos/{ASSETS_REPO}/dispatches",
            headers=_headers(),
            json={"event_type": SYNC_EVENT},
            timeout=30,
        )
    except requests.RequestException as exc:
        logger.warning("tree_certificate: sync dispatch failed: %s", exc)
        return False
    if r.status_code != 204:
        logger.warning("tree_certificate: sync dispatch HTTP %s", r.status_code)
        return False
    return True


# --- render ------------------------------------------------------------------------


def render(cfg: dict, workdir: Path) -> bytes:
    """Run the vendored renderer in a child process (it exits via SystemExit on a gate)."""
    cfg_path = workdir / "config.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    mark = fetch_mark(workdir / "mark.png")
    out = workdir / "out"
    proc = subprocess.run(
        [
            sys.executable,
            str(RENDERER),
            "--config",
            str(cfg_path),
            "--mark",
            str(mark),
            "--outdir",
            str(out),
        ]
        + ([] if cfg.get("with_photo") else ["--no-photo"]),
        capture_output=True,
        text=True,
        timeout=RENDER_TIMEOUT_S,
        check=False,
    )
    pdf = out / f"certificate_{VARIANT}.pdf"
    if proc.returncode != 0 or not pdf.is_file():
        tail = (proc.stderr or proc.stdout or "")[-600:]
        raise RuntimeError(f"renderer failed (exit {proc.returncode}): {tail}")
    return pdf.read_bytes()


# --- entry point -------------------------------------------------------------------


def issue_for_qr(qr_code: str, *, sync_always: bool = False, reissue: bool = False) -> dict:
    """Issue the QR's certificate if it is now issuable. Never raises.

    ``sync_always``: a tree link changes the cache even when no certificate can be issued
    yet (no guardian name), so the link handler asks for the sync either way.
    ``reissue``: the guardian was just renamed by a verified governor/admin, so an existing
    certificate is re-rendered with the new name and replaced (status ``reissued``).
    Without it an existing certificate is left alone (status ``exists``).
    """
    qr_code = (qr_code or "").strip()
    if not enabled():
        return Outcome("off", qr_code).as_dict()
    if not _SAFE_QR.match(qr_code):
        return Outcome("skipped", qr_code, "unsafe QR id").as_dict()
    try:
        facts = qr_facts(sheets.get_values(MAIN_LEDGER_ID, f"'{QR_TAB}'!A:AJ") or [], qr_code)
        if facts["status"] != LINKED_STATUS:
            raise CertificateSkip(f"QR status is {facts['status']!r}, not {LINKED_STATUS}")
        if is_pledge(facts["currency"]):
            # e.g. Butterfly Effect Club: the program issues its own certificate in its own
            # format (lineage-credentials); a SunMint certificate must not stand beside it.
            raise CertificateSkip("tree-planting pledge QR; its program issues its own certificate")
        awardee = facts["guardian_name"]
        if not awardee:
            raise CertificateSkip("no guardian name yet; issued when one is set")
        if len(awardee) > 80:
            raise CertificateSkip("guardian name is over 80 characters; needs a human look")
        existing_sha = certificate_sha(qr_code)
        if existing_sha and not reissue:
            return Outcome(
                "exists",
                qr_code,
                path=certificate_path(qr_code),
                synced=sync_always and dispatch_sync(),
            ).as_dict()
        row = tree_row(sheets.get_values(OPS_SHEET_ID, f"'{SUNMINT_TAB}'!A:V") or [], qr_code)
        plots = sheets.get_values(OPS_SHEET_ID, f"'{PLOTS_TAB}'!A1:Z") or []
        cfg = build_config(qr_code, awardee, facts, row, plots)
        with tempfile.TemporaryDirectory(prefix="cert-") as tmp:
            pdf = render(cfg, Path(tmp))
        path = upload(qr_code, pdf, replace_sha=existing_sha if reissue else None)
    except CertificateSkip as exc:
        logger.info("tree_certificate: %s skipped -- %s", qr_code, exc)
        return Outcome(
            "skipped", qr_code, str(exc), synced=sync_always and dispatch_sync()
        ).as_dict()
    except Exception as exc:  # noqa: BLE001 - must never fail the triggering event
        logger.error("tree_certificate: %s FAILED -- %s", qr_code, exc)
        return Outcome(
            "failed", qr_code, str(exc)[:300], synced=sync_always and dispatch_sync()
        ).as_dict()
    synced = dispatch_sync()
    status = "reissued" if (reissue and existing_sha) else "published"
    logger.info("tree_certificate: %s %s %s (sync dispatched: %s)", qr_code, status, path, synced)
    return Outcome(status, qr_code, path=path, synced=synced).as_dict()
