"""Port of the `/dao` attachment→GitHub upload (dao_controller). When a signed submission carries
an `attachment` file AND its text references a `github.com/<owner>/<repo>/blob|tree/<branch>/<path>`
URL, upload the bytes to that path via the GitHub contents API (GET to check existence → PUT to
create). Returns True if the file is now present (uploaded or already existed). Uses the PAT from
`DAO_PROTOCOL_GITHUB_PAT`; no PAT / no file / no URL → False (responds `fileUploadedToGithub:false`)."""

from __future__ import annotations

import base64
import logging
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import requests

from ..config import get_settings
from . import upload_allowlist

logger = logging.getLogger("dao_protocol.github_upload")
_URL_RE = re.compile(r"https://github\.com/([^/]+)/([^/]+)/(?:blob|tree)/([^/]+)/(.+)")
_EVENT_RE = re.compile(r"\[([A-Z ]+?EVENT)\]")

# Transient GitHub conditions worth retrying: throttling/secondary limits (403/429)
# and server-side errors (5xx). A momentary read-403 must NOT abort an upload.
_TRANSIENT_STATUS = {403, 429, 500, 502, 503, 504}
_MAX_ATTEMPTS = 3
_BACKOFF_BASE = 1.0
_BACKOFF_CAP = 8.0


def _body(resp) -> str:
    """Best-effort short body snippet for diagnostics (never raises)."""
    text = getattr(resp, "text", "") or ""
    return text.strip()[:500]


def _is_transient(resp) -> bool:
    return getattr(resp, "status_code", None) in _TRANSIENT_STATUS


def _retry_after_seconds(resp) -> float | None:
    headers = getattr(resp, "headers", None) or {}
    raw = headers.get("Retry-After") if hasattr(headers, "get") else None
    if not raw:
        return None
    raw = str(raw).strip()
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(raw)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError):
        return None


def _sleep_for(attempt: int, resp=None) -> None:
    """Sleep before a retry: honor Retry-After, else capped exponential backoff."""
    delay = _retry_after_seconds(resp)
    if delay is None:
        delay = min(_BACKOFF_CAP, _BACKOFF_BASE * (2 ** (attempt - 1)))
    delay = min(delay, _BACKOFF_CAP)
    if delay > 0:
        time.sleep(delay)


def _event_type(text: str) -> str:
    m = _EVENT_RE.search(text or "")
    if m:
        return m.group(1).lower()
    return "file"


def upload_if_referenced(
    text: str,
    file_bytes: bytes | None,
    filename: str | None = None,
    *,
    signer_email: str | None = None,
) -> bool:
    pat = get_settings().github_pat
    if not pat or not file_bytes:
        return False
    m = _URL_RE.search(text or "")
    if not m:
        return False
    owner, repo, branch, path = m.group(1), m.group(2), m.group(3), m.group(4).strip()
    path = path.split("?")[0].split("#")[0]
    # KAN-336: the destination must be on the allowlist, bound to the verified signer.
    allowed, reason = upload_allowlist.check_destination(owner, repo, branch, path, signer_email)
    if not allowed:
        logger.warning(
            "github upload REFUSED (KAN-336) %s/%s@%s:%s: %s", owner, repo, branch, path, reason
        )
        return False
    return _put_file(pat, owner, repo, branch, path, file_bytes, filename, text)


def upload_all_if_referenced(
    text: str,
    files: list[tuple[str | None, bytes]],
    *,
    signer_email: str | None = None,
) -> bool:
    """Contract A (ordered pairing) for multi-file submissions.

    ``files`` is an ordered list of ``(filename, bytes)``. Each file is uploaded
    to the *k*-th ``github.com/<o>/<r>/(blob|tree)/...`` URL appearing in ``text``
    -- part *k* binds to destination *k*, matching the client-side CLI gate.

    Back-compat: a single file (or a single URL) behaves exactly like
    :func:`upload_if_referenced` (first URL wins). Returns True only when every
    file was uploaded / already present; a file with no matching destination URL
    fails the whole batch rather than silently dropping bytes.
    """
    pat = get_settings().github_pat
    if not pat or not files:
        return False
    matches = list(_URL_RE.finditer(text or ""))
    if not matches:
        return False
    # KAN-336: validate EVERY destination before writing any of them. A batch is
    # all-or-nothing, so one refused URL never leaves the earlier files half-written.
    for idx, (_filename, _bytes) in enumerate(files):
        if idx >= len(matches):
            break  # the size-mismatch branch of the loop below reports this
        _m = matches[idx]
        _path = _m.group(4).strip().split("?")[0].split("#")[0]
        _allowed, _reason = upload_allowlist.check_destination(
            _m.group(1), _m.group(2), _m.group(3), _path, signer_email
        )
        if not _allowed:
            logger.warning(
                "github upload REFUSED (KAN-336) attachment #%d (%s) -> %s/%s@%s:%s: %s",
                idx + 1,
                _filename,
                _m.group(1),
                _m.group(2),
                _m.group(3),
                _path,
                _reason,
            )
            return False

    ok = True
    for idx, (filename, file_bytes) in enumerate(files):
        if not file_bytes:
            ok = False
            continue
        # ordered pairing: file k -> URL k. More files than destination URLs is a
        # hard mismatch (the client-side CLI already refuses it) -- fail the batch
        # rather than mis-file the extra bytes onto an earlier URL.
        if idx >= len(matches):
            logger.warning("no destination URL for attachment #%d (%s)", idx + 1, filename)
            ok = False
            continue
        m = matches[idx]
        owner, repo, branch, path = (
            m.group(1),
            m.group(2),
            m.group(3),
            m.group(4).strip(),
        )
        path = path.split("?")[0].split("#")[0]
        if not _put_file(pat, owner, repo, branch, path, file_bytes, filename, text):
            ok = False
    return ok


def _put_file(
    pat: str,
    owner: str,
    repo: str,
    branch: str,
    path: str,
    file_bytes: bytes,
    filename: str | None = None,
    text: str | None = None,
) -> bool:
    api = f"https://api.github.com/repos/{owner}/{repo}/contents/{path}"
    headers = {"Authorization": f"token {pat}", "Accept": "application/vnd.github+json"}
    try:
        # Existence check. GET 200 -> already present; GET 404 -> create. Any other
        # status (notably a transient 403/secondary-limit) is retried with backoff.
        get = None
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            get = requests.get(api, headers=headers, timeout=30)
            if get.status_code in (200, 404):
                break
            if _is_transient(get) and attempt < _MAX_ATTEMPTS:
                logger.warning(
                    "github contents GET %s for %s/%s:%s (attempt %d/%d), retrying: %s",
                    get.status_code,
                    owner,
                    repo,
                    path,
                    attempt,
                    _MAX_ATTEMPTS,
                    _body(get),
                )
                _sleep_for(attempt, get)
                continue
            break
        if get.status_code == 200:
            return True
        # A read-only 403 (or a still-5xx) must not suppress the create: fall through
        # to the PUT, which surfaces the true error if the token genuinely can't write.
        if get.status_code not in (404, 403) and not _is_transient(get):
            logger.warning(
                "github contents GET %s for %s/%s:%s: %s",
                get.status_code,
                owner,
                repo,
                path,
                _body(get),
            )
            return False
        if get.status_code != 404:
            logger.warning(
                "github contents GET %s for %s/%s:%s, attempting PUT anyway: %s",
                get.status_code,
                owner,
                repo,
                path,
                _body(get),
            )

        event_type = _event_type(text or "")
        commit_message = f"Upload {event_type} file: {path}\n\n{text or ''}"
        payload = {
            "message": commit_message,
            "content": base64.b64encode(file_bytes).decode("ascii"),
            "branch": branch,
        }
        put = None
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            put = requests.put(api, headers=headers, timeout=60, json=payload)
            if put.status_code in (200, 201):
                return True
            # Idempotent: file already exists / "sha" wasn't supplied -> it is present.
            if put.status_code == 422 and "sha" in _body(put).lower():
                logger.warning(
                    "github upload PUT 422 for %s/%s:%s treated as already-present: %s",
                    owner,
                    repo,
                    path,
                    _body(put),
                )
                return True
            if _is_transient(put) and attempt < _MAX_ATTEMPTS:
                logger.warning(
                    "github upload PUT %s for %s/%s:%s (attempt %d/%d), retrying: %s",
                    put.status_code,
                    owner,
                    repo,
                    path,
                    attempt,
                    _MAX_ATTEMPTS,
                    _body(put),
                )
                _sleep_for(attempt, put)
                continue
            break
        logger.warning(
            "github upload PUT %s for %s/%s:%s: %s",
            put.status_code,
            owner,
            repo,
            path,
            _body(put),
        )
        return False
    except requests.RequestException as exc:
        logger.warning("github upload failed: %s", exc)
        return False


def write_design_json(owner: str, repo: str, branch: str, path: str, content: dict) -> bool:
    pat = get_settings().github_pat
    if not pat:
        return False
    import json as _json

    json_bytes = _json.dumps(content, indent=2).encode("utf-8")
    return _put_file(
        pat,
        owner,
        repo,
        branch,
        path,
        json_bytes,
        filename=path.rsplit("/", 1)[-1],
        text="[DESIGN UPLOAD EVENT]",
    )


def append_order_to_design(
    owner: str, repo: str, branch: str, json_path: str, order_entry: dict
) -> bool:
    pat = get_settings().github_pat
    if not pat:
        return False
    import json as _json

    api = f"https://api.github.com/repos/{owner}/{repo}/contents/{json_path}"
    headers = {"Authorization": f"token {pat}", "Accept": "application/vnd.github+json"}
    try:
        get = requests.get(api, headers=headers, timeout=30)
        if get.status_code != 200:
            logger.warning(
                "design json GET %s for %s/%s:%s",
                get.status_code,
                owner,
                repo,
                json_path,
            )
            return False
        body = get.json()
        existing = _json.loads(base64.b64decode(body["content"]).decode("utf-8"))
        if "orders" not in existing:
            existing["orders"] = []
        existing["orders"].append(order_entry)
        json_bytes = _json.dumps(existing, indent=2).encode("utf-8")
        commit_message = f"Append order to design: {json_path}"
        put = requests.put(
            api,
            headers=headers,
            timeout=60,
            json={
                "message": commit_message,
                "content": base64.b64encode(json_bytes).decode("ascii"),
                "branch": branch,
                "sha": body["sha"],
            },
        )
        return put.status_code in (200, 201)
    except requests.RequestException as exc:
        logger.warning("append_order failed: %s", exc)
        return False


def list_design_directory(owner: str, repo: str, path: str) -> list[dict] | None:
    pat = get_settings().github_pat
    if not pat:
        return None
    api = f"https://api.github.com/repos/{owner}/{repo}/contents/{path}"
    headers = {"Authorization": f"token {pat}", "Accept": "application/vnd.github+json"}
    try:
        resp = requests.get(api, headers=headers, timeout=30)
        if resp.status_code == 200:
            return resp.json()
        logger.warning(
            "list_design_directory GET %s for %s/%s:%s",
            resp.status_code,
            owner,
            repo,
            path,
        )
        return None
    except requests.RequestException as exc:
        logger.warning("list_design_directory failed: %s", exc)
        return None


def get_file_content(owner: str, repo: str, path: str) -> bytes | None:
    pat = get_settings().github_pat
    if not pat:
        return None
    api = f"https://api.github.com/repos/{owner}/{repo}/contents/{path}"
    headers = {"Authorization": f"token {pat}", "Accept": "application/vnd.github+json"}
    try:
        resp = requests.get(api, headers=headers, timeout=30)
        if resp.status_code == 200:
            body = resp.json()
            return base64.b64decode(body["content"])
        return None
    except requests.RequestException as exc:
        logger.warning("get_file_content failed: %s", exc)
        return None


def get_raw_file(owner: str, repo: str, path: str) -> bytes | None:
    """File bytes via the raw media type (KAN-327): works for files over 1 MB, which the
    JSON contents API returns with an empty ``content``. None on no PAT / non-200 / error."""
    pat = get_settings().github_pat
    if not pat:
        return None
    api = f"https://api.github.com/repos/{owner}/{repo}/contents/{path}"
    headers = {"Authorization": f"token {pat}", "Accept": "application/vnd.github.raw"}
    try:
        resp = requests.get(api, headers=headers, timeout=30)
        if resp.status_code == 200:
            return resp.content
        return None
    except requests.RequestException as exc:
        logger.warning("get_raw_file failed: %s", exc)
        return None


# --- KAN-332: read-modify-write of one small JSON file (the public gallery index) ---


class GitHubUnavailable(Exception):
    """GitHub could not be read or written; callers fail closed."""


def get_file_with_sha(owner: str, repo: str, path: str) -> tuple[bytes | None, str | None]:
    """``(content, sha)`` of an existing file, ``(None, None)`` when it does not exist.

    Any other outcome raises GitHubUnavailable, so a caller never mistakes an outage
    for an empty file and overwrites real data.
    """
    pat = get_settings().github_pat
    if not pat:
        raise GitHubUnavailable("no GitHub token configured")
    api = f"https://api.github.com/repos/{owner}/{repo}/contents/{path}"
    headers = {"Authorization": f"token {pat}", "Accept": "application/vnd.github+json"}
    try:
        resp = requests.get(api, headers=headers, timeout=30)
    except requests.RequestException as exc:
        raise GitHubUnavailable(type(exc).__name__) from exc
    if resp.status_code == 404:
        return None, None
    if resp.status_code != 200:
        raise GitHubUnavailable(f"GET {resp.status_code}")
    body = resp.json()
    return base64.b64decode(body.get("content") or ""), body.get("sha")


def put_file_with_sha(
    owner: str, repo: str, branch: str, path: str, data: bytes, sha: str | None, message: str
) -> bool:
    """Create (``sha`` None) or replace (``sha`` = the version read) one file.

    Returns False when someone else wrote it first (409, or 422 about the sha): the
    caller re-reads and retries. Other failures raise GitHubUnavailable.
    """
    pat = get_settings().github_pat
    if not pat:
        raise GitHubUnavailable("no GitHub token configured")
    api = f"https://api.github.com/repos/{owner}/{repo}/contents/{path}"
    headers = {"Authorization": f"token {pat}", "Accept": "application/vnd.github+json"}
    payload = {
        "message": message,
        "content": base64.b64encode(data).decode("ascii"),
        "branch": branch,
    }
    if sha:
        payload["sha"] = sha
    try:
        resp = requests.put(api, headers=headers, timeout=60, json=payload)
    except requests.RequestException as exc:
        raise GitHubUnavailable(type(exc).__name__) from exc
    if resp.status_code in (200, 201):
        return True
    if resp.status_code == 409 or (resp.status_code == 422 and "sha" in _body(resp).lower()):
        return False
    raise GitHubUnavailable(f"PUT {resp.status_code}")
