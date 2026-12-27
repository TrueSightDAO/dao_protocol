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
    monkeypatch.setattr(
        github_upload, "upload_if_referenced", lambda *a, **k: uploads.append(a) or True
    )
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


# ---- generate (KAN-330 "Describe it") ----

import base64 as _b64  # noqa: E402
import io as _io  # noqa: E402

from PIL import Image as _Image  # noqa: E402


class _FakeRedis:
    def __init__(self):
        self.v = {}
        self.expires = {}

    def incr(self, k):
        self.v[k] = self.v.get(k, 0) + 1
        return self.v[k]

    def decr(self, k):
        self.v[k] = self.v.get(k, 0) - 1
        return self.v[k]

    def expire(self, k, ttl):
        self.expires[k] = ttl


def _png(w, h):
    buf = _io.BytesIO()
    _Image.new("RGB", (w, h), (120, 60, 30)).save(buf, format="PNG")
    return buf.getvalue()


class _GenResp:
    def __init__(self, status=200, payload=None, bad_json=False):
        self.status_code, self._p, self._bad = status, payload, bad_json

    def json(self):
        if self._bad:
            raise ValueError("not json")
        return self._p


def _gemini_ok(w=768, h=1344, key="inlineData"):
    data = _b64.b64encode(_png(w, h)).decode()
    return _GenResp(
        200, {"candidates": [{"content": {"parts": [{"text": "x"}, {key: {"data": data}}]}}]}
    )


def _gen_text(prompt="Lush rainforest with a cacao pod", ts=None, tag="[DESIGN GENERATE REQUEST]"):
    ts = ts if ts is not None else datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    lines = [tag, f"- Timestamp: {ts}"]
    if prompt is not None:
        lines.append(f"- Prompt: {prompt}")
    return "\n".join(lines) + "\n--------\nMy Digital Signature: KEY\nRequest Transaction ID: SIG"


@pytest.fixture
def gen(env, monkeypatch):
    st = {
        "redis": _FakeRedis(),
        "resp": _gemini_ok(),
        "calls": [],
        "per": 20,
        "glob": 300,
        "key": "gk",
    }

    def settings():
        return SimpleNamespace(
            designs_url_secret=SECRET,
            gemini_api_key=st["key"],
            designs_gen_daily_per_signer=st["per"],
            designs_gen_daily_global=st["glob"],
        )

    def post(url, headers, json, timeout):
        st["calls"].append((url, headers, json))
        r = st["resp"]
        if isinstance(r, Exception):
            raise r
        return r

    def conn():
        r = st["redis"]
        if isinstance(r, Exception):
            raise r
        return r

    monkeypatch.setattr(designs_module, "get_settings", settings)
    monkeypatch.setattr(designs_module.requests, "post", post)
    monkeypatch.setattr(designs_module.queue, "connection", conn)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    return st


def _gen(text=None):
    return client.post(
        "/dao/designs/generate", data={"text": text if text is not None else _gen_text()}
    )


def test_generate_ok_returns_600x1200_png_and_counts(gen):
    r = _gen()
    assert r.status_code == 200 and r.headers["access-control-allow-origin"] == "*"
    body = r.json()
    assert body["status"] == "ok" and body["remaining_today"] == 19
    raw = _b64.b64decode(body["image"].split(",", 1)[1])
    assert _Image.open(_io.BytesIO(raw)).size == (600, 1200)
    url, headers, sent = gen["calls"][0]
    assert url.endswith("gemini-2.5-flash-image:generateContent") and headers == {
        "x-goog-api-key": "gk"
    }
    prompt = sent["contents"][0]["parts"][0]["text"]
    assert prompt.startswith("Lush rainforest") and "no text, no letters, no logos" in prompt
    assert sent["generationConfig"]["imageConfig"] == {"aspectRatio": "9:16"}
    assert sorted(gen["redis"].v.values()) == [1, 1]
    assert set(gen["redis"].expires.values()) == {2 * 24 * 3600}


@pytest.mark.parametrize("w,h", [(1344, 768), (500, 1000), (300, 1200)])
def test_generate_crops_any_shape_to_label(gen, w, h):
    gen["resp"] = _gemini_ok(w, h, key="inline_data")
    raw = _b64.b64decode(_gen().json()["image"].split(",", 1)[1])
    assert _Image.open(_io.BytesIO(raw)).size == (600, 1200)


def test_generate_key_from_plain_env(gen, monkeypatch):
    gen["key"] = ""
    monkeypatch.setenv("GEMINI_API_KEY", "envkey")
    assert _gen().status_code == 200
    assert gen["calls"][0][1] == {"x-goog-api-key": "envkey"}


def test_generate_not_configured_503(gen):
    gen["key"] = ""
    assert _gen().status_code == 503 and gen["calls"] == []


def test_generate_requires_its_tag(gen):
    r = _gen(_gen_text(tag="[DESIGNS LIST REQUEST]"))
    assert r.status_code == 400 and gen["calls"] == []


def test_generate_auth_failures(gen, env):
    env["verify"] = designs_module.verify.VerificationError("bad")
    assert _gen().status_code == 401
    env["verify"] = {"success": True}
    env["submitter"] = None
    assert _gen().status_code == 403
    assert gen["calls"] == []


@pytest.mark.parametrize(
    "prompt, msg", [(None, "describe"), ("   ", "describe"), ("x" * 501, "under 500")]
)
def test_generate_prompt_validation(gen, prompt, msg):
    r = _gen(_gen_text(prompt=prompt))
    assert r.status_code == 400 and msg in r.json()["error"] and gen["calls"] == []


def test_generate_per_signer_limit(gen):
    gen["per"] = 2
    assert _gen().status_code == 200 and _gen().status_code == 200
    r = _gen()
    assert r.status_code == 429 and "today's 2" in r.json()["error"]
    assert len(gen["calls"]) == 2
    assert sorted(gen["redis"].v.values()) == [2, 2]  # the refused try was given back


def test_generate_global_limit(gen):
    gen["glob"] = 1
    assert _gen().status_code == 200
    r = _gen()
    assert r.status_code == 429 and "busy today" in r.json()["error"]


def test_generate_budget_store_down_fails_closed(gen):
    gen["redis"] = ConnectionError("redis down")
    r = _gen()
    assert r.status_code == 503 and gen["calls"] == []


@pytest.mark.parametrize(
    "resp, msg",
    [
        (requests.RequestException("boom"), "unavailable"),
        (_GenResp(500, {}), "unavailable"),
        (_GenResp(200, bad_json=True), "unavailable"),
        (_GenResp(200, {"candidates": [{"content": {"parts": [{"text": "sorry"}]}}]}), "rewording"),
        (_GenResp(200, {"candidates": []}), "rewording"),
        (_GenResp(200, {}), "rewording"),
        (
            _GenResp(
                200,
                {
                    "candidates": [
                        {"content": {"parts": [{"inlineData": {"data": "bm90IGFuIGltYWdl"}}]}}
                    ]
                },
            ),
            "rewording",
        ),
    ],
)
def test_generate_failures_release_the_reservation(gen, resp, msg):
    gen["resp"] = resp
    r = _gen()
    assert r.status_code == 502 and msg in r.json()["error"]
    assert all(v == 0 for v in gen["redis"].v.values())


def test_generate_unexpected_error_releases(gen, monkeypatch):
    def boom(prompt, key, base=None):
        raise RuntimeError("x")

    monkeypatch.setattr(designs_module, "_generate", boom)
    r = _gen()
    assert r.status_code == 502 and all(v == 0 for v in gen["redis"].v.values())


def test_release_never_raises(gen):
    gen["redis"] = ConnectionError("down")
    designs_module._release(["a", "b"])  # logs, does not raise


# ---- generate: edit mode ("Adjust this background") ----

import hashlib as _hl  # noqa: E402


def _edit_post(base_bytes, signed_sha=None, change="make the leaves darker", send=True):
    sha = signed_sha if signed_sha is not None else _hl.sha256(base_bytes).hexdigest()
    text = _gen_text(prompt=change).replace(
        "\n--------", f"\n- Base Image SHA256: {sha}\n--------", 1
    )
    files = {"base": ("bg.png", base_bytes, "image/png")} if send else None
    return client.post("/dao/designs/generate", data={"text": text}, files=files)


def test_edit_sends_the_image_then_the_keep_everything_instruction(gen):
    base = _png(600, 1200)
    r = _edit_post(base)
    assert r.status_code == 200 and r.json()["remaining_today"] == 19
    parts = gen["calls"][0][2]["contents"][0]["parts"]
    assert parts[0]["inlineData"]["mimeType"] == "image/png"
    sent = _Image.open(_io.BytesIO(_b64.b64decode(parts[0]["inlineData"]["data"])))
    assert sent.size == (768, 1344)
    assert parts[1]["text"].startswith(
        "Edit this chocolate bar label artwork: make the leaves darker."
    )
    assert "Keep everything else the same" in parts[1]["text"] and "no text" in parts[1]["text"]


def test_pad_round_trip_does_not_drift():
    # A label with a red left column and blue right column survives pad -> crop.
    left = _Image.new("RGB", (600, 1200), (0, 255, 0))
    left.paste(_Image.new("RGB", (30, 1200), (255, 0, 0)), (0, 0))
    left.paste(_Image.new("RGB", (30, 1200), (0, 0, 255)), (570, 0))
    buf = _io.BytesIO()
    left.save(buf, format="PNG")
    padded = designs_module._pad_to_9x16(buf.getvalue())
    back = _Image.open(_io.BytesIO(designs_module._to_label_png(padded)))
    assert back.size == (600, 1200)
    r, g, b = back.getpixel((5, 600))
    assert r > 200 and g < 60  # left edge still red, not cropped away
    r, g, b = back.getpixel((594, 600))
    assert b > 200 and g < 60  # right edge still blue


def test_edit_refusals(gen):
    base = _png(600, 1200)
    assert "missing" in _edit_post(base, send=False).json()["error"]
    assert "does not match" in _edit_post(base, signed_sha="0" * 64).json()["error"]
    junk = b"not an image at all"
    assert "not an image" in _edit_post(junk).json()["error"]
    big = b"\x89PNG" + b"0" * (6 * 1024 * 1024)
    assert "too large" in _edit_post(big).json()["error"]
    assert gen["calls"] == [] and all(v == 0 for v in gen["redis"].v.values())


def test_generate_malformed_form_is_rejected(gen):
    r = client.post(
        "/dao/designs/generate", content=b"x", headers={"content-type": "multipart/form-data"}
    )
    assert r.status_code == 400 and gen["calls"] == []


# ---- KAN-329: companion files (background + layers) and cacao ----


def test_list_exposes_companion_files_and_cacao(env):
    _design(env, "d1", "2026-12-20T00:00:00Z", cacao="70%")
    _design(env, "d0", "2026-12-01T00:00:00Z", cacao="99%")
    env["listing"] += [{"name": "d1.bg.png"}, {"name": "d1.layers.json"}]
    d1, d0 = _list().json()["designs"]
    assert d1["cacao"] == "70%" and d0["cacao"] == ""
    assert d1["background_path"].startswith(f"/dao/designs/file/{EH}/d1.bg.png?exp=")
    assert d1["layers_path"].startswith(f"/dao/designs/file/{EH}/d1.layers.json?exp=")
    assert d0["background_path"] is None and d0["layers_path"] is None
    env["raw"][f"designs/{EH}/d1.bg.png"] = b"bgpng"
    env["raw"][f"designs/{EH}/d1.layers.json"] = b'{"v":1}'
    bg = client.get(d1["background_path"])
    assert bg.status_code == 200 and bg.content == b"bgpng"
    assert (
        bg.headers["content-type"] == "image/png"
        and bg.headers["access-control-allow-origin"] == "*"
    )
    ly = client.get(d1["layers_path"])
    assert ly.status_code == 200 and ly.headers["content-type"] == "application/json"


def _file_url(eh=EH, name="d1.bg.png", exp=None, sig=None):
    exp = exp if exp is not None else int(time.time()) + 600
    sig = sig if sig is not None else designs_module._sign_file(eh, name, exp, SECRET)
    return f"/dao/designs/file/{eh}/{name}?exp={exp}&sig={sig}"


@pytest.mark.parametrize(
    "url",
    [
        _file_url(sig="0" * 64),
        _file_url(sig=""),
        f"/dao/designs/file/{EH}/d1.bg.png?exp=abc&sig=x",
        f"/dao/designs/file/{'Z' * 64}/d1.bg.png?exp=1&sig=x",
        f"/dao/designs/file/{EH}/d1.json?exp=1&sig=x",  # not a companion file
        f"/dao/designs/file/{EH}/d1.png?exp=1&sig=x",
        # an image signature must not unlock a companion file
        _file_url(sig=designs_module._sign(EH, "d1", int(time.time()) + 600, SECRET)),
    ],
)
def test_file_forbidden(env, url):
    assert client.get(url).status_code == 403


def test_file_expired_missing_and_unconfigured(env):
    r = client.get(_file_url(exp=int(time.time()) - 1))
    assert r.status_code == 403 and r.json()["error"] == "link expired"
    assert client.get(_file_url()).status_code == 404
    env["secret"] = ""
    assert client.get(_file_url()).status_code == 503


@pytest.mark.parametrize("typed, stored", [("70%", "70%"), ("81%", "81%"), ("95%", ""), (None, "")])
def test_design_json_stores_cacao(monkeypatch, signer, typed, stored):
    written = []
    monkeypatch.setattr(github_upload, "write_design_json", lambda *a: written.append(a) or True)
    text = UPLOAD.format(eh=EH)
    if typed:
        text = text.replace("- Dimensions", f"- Cacao: {typed}\n- Dimensions", 1)
        text = text.replace("- Filename:", f"- Cacao: {typed}\n- Filename:", 1)
    dao_routes._write_design_json(text, {})
    assert written[0][4]["cacao"] == stored
