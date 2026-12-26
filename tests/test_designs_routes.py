"""KAN-327: private customer designs served through Edgar, plus the upload-route fixes."""

from __future__ import annotations

import hashlib
import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import requests
from fastapi.testclient import TestClient

from truesight_dao_client.server.main import create_app
from truesight_dao_client.server.native.base import Submitter
from truesight_dao_client.server.routes import dao as dao_routes
from truesight_dao_client.server.routes import designs as designs_module
from truesight_dao_client.server.services import github_upload

client = TestClient(create_app())

SECRET = "test-secret"
EMAIL = "a@example.com"
EH = hashlib.sha256(EMAIL.encode()).hexdigest()
OTHER_EH = hashlib.sha256(b"other@example.com").hexdigest()


def _signed(ts: str | None = None) -> str:
    ts = ts if ts is not None else datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    return (
        f"[DESIGNS LIST REQUEST]\n- Timestamp: {ts}\n--------\n"
        "My Digital Signature: KEY\nRequest Transaction ID: SIG"
    )


@pytest.fixture
def env(monkeypatch):
    state = {
        "secret": SECRET,
        "verify": {"success": True, "public_key": "KEY"},
        "submitter": Submitter(name="Ada", email=EMAIL, is_governor=False),
        "listing": [],
        "files": {},
        "raw": {},
    }

    def fake_verify(text):
        v = state["verify"]
        if isinstance(v, Exception):
            raise v
        return v

    monkeypatch.setattr(
        designs_module, "get_settings", lambda: SimpleNamespace(designs_url_secret=state["secret"])
    )
    monkeypatch.setattr(designs_module.verify, "verify", fake_verify)
    monkeypatch.setattr(designs_module, "_resolve_submitter", lambda r: state["submitter"])
    monkeypatch.setattr(github_upload, "list_design_directory", lambda o, r, p: state["listing"])
    monkeypatch.setattr(github_upload, "get_file_content", lambda o, r, p: state["files"].get(p))
    monkeypatch.setattr(github_upload, "get_raw_file", lambda o, r, p: state["raw"].get(p))
    return state


def _design(state, design_id, created_at, legacy=False, **extra):
    meta = {
        "design_id": design_id,
        "filename": f"{design_id}.png",
        "created_at": created_at,
        "dimensions": "4x2in",
        "orders": [{"quantity": 3}],
        **extra,
    }
    if legacy:
        meta["image_url"] = "https://raw.githubusercontent.com/x.png"
    state["listing"].append({"name": f"{design_id}.json"})
    state["files"][f"designs/{EH}/{design_id}.json"] = json.dumps(meta).encode()


def _list():
    return client.post("/dao/designs/list", data={"text": _signed()})


# ---- list ----


def test_list_ok_newest_first_with_signed_paths(env):
    _design(env, "d1", "2026-12-01T00:00:00Z")
    _design(env, "d2", "2026-12-20T00:00:00Z", legacy=True)
    env["listing"] += [{"name": "d1.png"}, {"name": "bad id!.json"}, "junk", {"name": "gone.json"}]
    r = _list()
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == "*"
    body = r.json()
    assert body["status"] == "ok"
    assert [d["design_id"] for d in body["designs"]] == ["d2", "d1"]
    d = body["designs"][0]
    assert d["orders"] == [{"quantity": 3}] and d["dimensions"] == "4x2in"
    assert "image_url" not in d and EMAIL not in r.text
    assert d["image_path"].startswith(f"/dao/designs/image/{EH}/d2.png?exp=")
    img = client.get(d["image_path"])
    assert img.status_code == 404  # signed OK, PNG simply not stored in this fixture


def test_list_skips_bad_rows(env):
    env["listing"] = [{"name": "a.json"}, {"name": "b.json"}, {"name": "c.json"}]
    env["files"][f"designs/{EH}/a.json"] = b"{not json"
    env["files"][f"designs/{EH}/b.json"] = b"[1, 2]"
    env["files"][f"designs/{EH}/c.json"] = json.dumps({"orders": "x"}).encode()
    r = _list()
    designs = r.json()["designs"]
    assert [d["design_id"] for d in designs] == ["c"]
    assert designs[0]["orders"] == [] and designs[0]["created_at"] == ""


@pytest.mark.parametrize("listing", [None, [], {"name": "file.json"}])
def test_list_empty_or_missing_folder(env, listing):
    env["listing"] = listing
    assert _list().json() == {"status": "ok", "designs": []}


def test_list_bad_signature_401(env):
    env["verify"] = designs_module.verify.VerificationError("bad sig")
    r = _list()
    assert r.status_code == 401 and r.json()["error"] == "bad sig"


def test_list_verify_crash_401(env):
    env["verify"] = ValueError("boom")
    assert _list().status_code == 401


def test_list_verify_unsuccessful_401(env):
    env["verify"] = {"success": False}
    assert _list().status_code == 401


@pytest.mark.parametrize(
    "ts",
    [
        "",
        "not-a-date",
        (datetime.now(timezone.utc) - timedelta(minutes=11)).isoformat(),
        (datetime.now(timezone.utc) + timedelta(minutes=11)).isoformat(),
    ],
)
def test_list_stale_or_missing_timestamp_401(env, ts):
    r = client.post("/dao/designs/list", data={"text": _signed(ts)})
    assert r.status_code == 401


def test_list_naive_timestamp_treated_as_utc(env):
    naive = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    assert client.post("/dao/designs/list", data={"text": _signed(naive)}).status_code == 200


def test_list_malformed_form_body_is_rejected_as_unsigned(env):
    env["verify"] = designs_module.verify.VerificationError("")
    r = client.post(
        "/dao/designs/list", content=b"x", headers={"content-type": "multipart/form-data"}
    )
    assert r.status_code == 401


def test_list_json_body_is_rejected_as_unsigned(env):
    env["verify"] = designs_module.verify.VerificationError("")
    r = client.post("/dao/designs/list", json={"text": "x"})
    assert r.status_code == 401 and r.json()["error"] == "signature verification failed"


@pytest.mark.parametrize("sub", [None, Submitter(name="Ada", email="", is_governor=False)])
def test_list_no_active_signer_403(env, sub):
    env["submitter"] = sub
    assert _list().status_code == 403


def test_missing_secret_503_on_both(env):
    env["secret"] = ""
    assert _list().status_code == 503
    assert client.get(f"/dao/designs/image/{EH}/d1.png?exp=1&sig=x").status_code == 503


# ---- image ----


def _img_url(eh=EH, design_id="d1", exp=None, sig=None):
    exp = exp if exp is not None else int(time.time()) + 600
    sig = sig if sig is not None else designs_module._sign(eh, design_id, exp, SECRET)
    return f"/dao/designs/image/{eh}/{design_id}.png?exp={exp}&sig={sig}"


def test_image_ok(env):
    env["raw"][f"designs/{EH}/d1.png"] = b"\x89PNG"
    r = client.get(_img_url())
    assert r.status_code == 200 and r.content == b"\x89PNG"
    assert r.headers["content-type"] == "image/png"
    assert r.headers["cache-control"] == "private, max-age=3600"
    assert r.headers["access-control-allow-origin"] == "*"


def test_image_signed_path_helper_round_trips(env):
    env["raw"][f"designs/{EH}/d1.png"] = b"png"
    assert client.get(designs_module.signed_image_path(EH, "d1", SECRET)).status_code == 200


@pytest.mark.parametrize(
    "url",
    [
        _img_url(sig="0" * 64),  # wrong sig
        _img_url(sig=""),  # empty sig
        f"/dao/designs/image/{EH}/d1.png?exp=abc&sig=x",  # non-int exp
        f"/dao/designs/image/{'Z' * 64}/d1.png?exp=1&sig=x",  # bad eh
        f"/dao/designs/image/{EH}/bad%20id.png?exp=1&sig=x",  # bad design id
        _img_url(
            design_id="d2", sig=designs_module._sign(EH, "d1", int(time.time()) + 600, SECRET)
        ),
        _img_url(eh=OTHER_EH, sig=designs_module._sign(EH, "d1", int(time.time()) + 600, SECRET)),
    ],
)
def test_image_forbidden(env, url):
    assert client.get(url).status_code == 403


def test_image_expired(env):
    exp = int(time.time()) - 1
    r = client.get(_img_url(exp=exp))
    assert r.status_code == 403 and r.json()["error"] == "link expired"


def test_image_not_found(env):
    assert client.get(_img_url()).status_code == 404


# ---- upload route (routes/dao.py) ----

UPLOAD = (
    "[DESIGN UPLOAD EVENT]\n- Email: other@example.com\n- Design ID: d9\n"
    "- Filename: art.png\n- Timestamp: 2026-12-26T00:00:00Z\n"
    "- File: https://github.com/TrueSightDAO/agroverse-designs/blob/main/designs/{eh}/d9.png\n"
    "--------\nMy Digital Signature: KEY\nRequest Transaction ID: SIG"
)


@pytest.fixture
def signer(monkeypatch):
    holder = {"sub": Submitter(name="Ada", email=EMAIL, is_governor=False)}
    monkeypatch.setattr(dao_routes, "_resolve_submitter", lambda r: holder["sub"])
    return holder


def test_design_json_goes_to_the_signers_folder_not_the_typed_one(monkeypatch, signer):
    written = []
    monkeypatch.setattr(github_upload, "write_design_json", lambda *a: written.append(a) or True)
    assert dao_routes._write_design_json(UPLOAD.format(eh=EH), {"success": True}) is True
    owner, repo, branch, path, meta = written[0]
    assert (owner, repo, branch) == ("TrueSightDAO", "agroverse-designs", "main")
    assert path == f"designs/{EH}/d9.json"
    assert meta["email_hash"] == EH and meta["image_path"] == f"designs/{EH}/d9.png"
    assert "image_url" not in meta and meta["filename"] == "art.png"
    assert meta["dimensions"] == "4x2in" and meta["orders"] == []
    assert meta["created_at"] == "2026-12-26T00:00:00Z"


def test_design_json_skipped_without_active_signer(monkeypatch, signer):
    monkeypatch.setattr(github_upload, "write_design_json", lambda *a: pytest.fail("wrote"))
    signer["sub"] = None
    assert dao_routes._write_design_json(UPLOAD.format(eh=EH), None) is False


def test_design_json_skipped_without_design_id(monkeypatch, signer):
    monkeypatch.setattr(github_upload, "write_design_json", lambda *a: pytest.fail("wrote"))
    assert dao_routes._write_design_json("[DESIGN UPLOAD EVENT]\n- Email: x", {}) is False


def test_design_json_write_error_is_swallowed(monkeypatch, signer):
    def boom(*a):
        raise requests.RequestException("down")

    monkeypatch.setattr(github_upload, "write_design_json", boom)
    assert dao_routes._write_design_json(UPLOAD.format(eh=EH), {}) is False


def test_upload_guard(signer):
    allowed = dao_routes._design_upload_allowed
    assert allowed("[CONTRIBUTION EVENT] https://github.com/x/y/blob/main/z", None) is True
    assert allowed(UPLOAD.format(eh=EH), {}) is True
    assert allowed(UPLOAD.format(eh=OTHER_EH), {}) is False
    assert allowed(UPLOAD.format(eh=EH + "/../" + OTHER_EH), {}) is False
    signer["sub"] = None
    assert allowed(UPLOAD.format(eh=EH), {}) is False


@pytest.mark.parametrize("folder, expected", [(OTHER_EH, 0), (EH, 1)])
def test_submit_route_uploads_only_into_the_signers_folder(monkeypatch, signer, folder, expected):
    uploads = []
    monkeypatch.setattr(dao_routes.verify, "verify", lambda t: {"success": True, "public_key": "K"})
    monkeypatch.setattr(github_upload, "upload_if_referenced", lambda *a: uploads.append(a) or True)
    monkeypatch.setattr(dao_routes.telegram_raw_log, "add_record", lambda *a, **k: None)
    monkeypatch.setattr(dao_routes, "_dispatch_verified", lambda *a, **k: None)
    monkeypatch.setattr(dao_routes.sigs, "find_by_public_key", lambda pk: None)
    monkeypatch.setattr(github_upload, "write_design_json", lambda *a: True)
    client.post(
        "/dao/submit_contribution",
        data={"text": UPLOAD.format(eh=folder)},
        files={"attachment": ("art.png", b"png", "image/png")},
    )
    assert len(uploads) == expected


# ---- github_upload.get_raw_file ----


class _Resp:
    def __init__(self, status, content=b""):
        self.status_code, self.content = status, content


@pytest.mark.parametrize(
    "pat, outcome, expected",
    [
        ("", None, None),
        ("p", _Resp(200, b"bytes"), b"bytes"),
        ("p", _Resp(404), None),
        ("p", requests.RequestException("down"), None),
    ],
)
def test_get_raw_file(monkeypatch, pat, outcome, expected):
    seen = {}

    def fake_get(url, headers, timeout):
        seen["accept"] = headers["Accept"]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(github_upload, "get_settings", lambda: SimpleNamespace(github_pat=pat))
    monkeypatch.setattr(github_upload.requests, "get", fake_get)
    assert github_upload.get_raw_file("o", "r", "p.png") == expected
    if pat:
        assert seen["accept"] == "application/vnd.github.raw"
