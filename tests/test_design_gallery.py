"""KAN-332: the opt-in public gallery (publish, review, pending, public list and files)."""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
import requests
from fastapi.testclient import TestClient

from truesight_dao_client.server.main import create_app
from truesight_dao_client.server.native.base import Submitter
from truesight_dao_client.server.routes import design_gallery as gallery
from truesight_dao_client.server.routes import designs as designs_module
from truesight_dao_client.server.services import github_upload

client = TestClient(create_app())

EMAIL = "artist@example.com"
EH = hashlib.sha256(EMAIL.encode()).hexdigest()
OTHER = "someone@example.com"
OTHER_EH = hashlib.sha256(OTHER.encode()).hexdigest()


def _ts() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _text(tag: str, **fields) -> str:
    lines = [tag, f"- Timestamp: {_ts()}"] + [f"- {k}: {v}" for k, v in fields.items()]
    return "\n".join(lines + ["--------", "My Digital Signature: KEY", "Request Transaction ID: S"])


class Store:
    """The gallery index file, versioned like GitHub (sha changes on every write)."""

    def __init__(self):
        self.data: bytes | None = None
        self.version = 0
        self.lose_races = 0  # next N writes lose to a concurrent writer
        self.read_error = False
        self.write_error = False
        self.messages: list[str] = []

    def get(self, owner, repo, path):
        assert path == gallery.INDEX_PATH
        if self.read_error:
            raise github_upload.GitHubUnavailable("down")
        if self.data is None:
            return None, None
        return self.data, f"sha{self.version}"

    def put(self, owner, repo, branch, path, data, sha, message):
        if self.write_error:
            raise github_upload.GitHubUnavailable("down")
        if self.lose_races:
            self.lose_races -= 1
            self.version += 1  # someone else wrote
            return False
        expected = None if self.data is None else f"sha{self.version}"
        if sha != expected:
            return False
        self.data, self.version = data, self.version + 1
        self.messages.append(message)
        return True

    def index(self):
        return json.loads(self.data) if self.data else {"v": 1, "designs": {}}

    def seed(self, design_id, eh=EH, status="approved", **extra):
        idx = self.index()
        idx["designs"][design_id] = {
            "eh": eh,
            "display_name": "Ada",
            "occasion": "birthday",
            "status": status,
            "requested_at": "2026-12-01T00:00:00Z",
            "reviewed_at": "2026-12-02T00:00:00Z" if status != "pending" else None,
            "has_bg": True,
            "has_layers": True,
            **extra,
        }
        self.data = json.dumps(idx).encode()
        self.version += 1


@pytest.fixture
def env(monkeypatch):
    store = Store()
    state = {
        "store": store,
        "submitter": Submitter(name="Ada", email=EMAIL, is_governor=False),
        "listing": {
            f"designs/{EH}": [{"name": "d1.png"}, {"name": "d1.bg.png"}, {"name": "d1.json"}]
        },
        "raw": {},
        "secret": "s3cret",
    }
    monkeypatch.setattr(
        designs_module, "get_settings", lambda: SimpleNamespace(designs_url_secret=state["secret"])
    )
    monkeypatch.setattr(
        designs_module.verify, "verify", lambda t: {"success": True, "public_key": "K"}
    )
    monkeypatch.setattr(designs_module, "_resolve_submitter", lambda r: state["submitter"])
    monkeypatch.setattr(github_upload, "get_file_with_sha", store.get)
    monkeypatch.setattr(github_upload, "put_file_with_sha", store.put)
    monkeypatch.setattr(
        github_upload, "list_design_directory", lambda o, r, p: state["listing"].get(p)
    )
    monkeypatch.setattr(github_upload, "get_raw_file", lambda o, r, p: state["raw"].get(p))
    monkeypatch.setattr(github_upload, "get_file_content", lambda o, r, p: None)
    gallery._cache.update(at=0.0, index=None)
    return state


def _governor(env):
    env["submitter"] = Submitter(name="Gov", email="gov@example.com", is_governor=True)


def _publish(**fields):
    base = {
        "Design ID": "d1",
        "Public": "yes",
        "Display Name": "Ada Lovelace",
        "Occasion": "Birthday",
    }
    base.update(fields)
    return client.post("/dao/designs/publish", data={"text": _text(gallery.PUBLISH_TAG, **base)})


# ---- publish / unpublish ----


def test_publish_goes_to_review_with_files_recorded(env):
    r = _publish()
    assert r.status_code == 200 and r.headers["access-control-allow-origin"] == "*"
    assert r.json()["publication"] == {
        "status": "pending",
        "display_name": "Ada Lovelace",
        "occasion": "birthday",
    }
    entry = env["store"].index()["designs"]["d1"]
    assert entry["eh"] == EH and entry["has_bg"] is True and entry["has_layers"] is False
    assert EMAIL not in env["store"].data.decode()
    assert env["store"].messages == ["Publish request d1"]


def test_publish_rejects_bad_input(env):
    assert _publish(**{"Design ID": "bad id!"}).status_code == 400
    assert _publish(Public="maybe").status_code == 400
    assert _publish(**{"Display Name": ""}).status_code == 400
    assert _publish(**{"Display Name": "x" * 41}).status_code == 400
    assert _publish(**{"Display Name": "mail me a@b.co"}).status_code == 400
    assert _publish(**{"Display Name": "a\x07b"}).status_code == 400
    assert _publish(Occasion="party").status_code == 400
    assert env["store"].data is None


def test_publish_needs_the_right_tag_and_a_valid_signature(env, monkeypatch):
    r = client.post("/dao/designs/publish", data={"text": _text("[SOMETHING ELSE]")})
    assert r.status_code == 400
    monkeypatch.setattr(designs_module.verify, "verify", lambda t: {"success": False})
    assert _publish().status_code == 401


def test_publish_only_your_own_design(env):
    env["listing"] = {f"designs/{EH}": [{"name": "other.png"}]}
    assert _publish().status_code == 404
    env["listing"] = {f"designs/{EH}": None}
    assert _publish().status_code == 404
    env["listing"] = {f"designs/{EH}": [{"name": "d1.png"}, "junk"]}
    env["store"].seed("d1", eh=OTHER_EH)
    assert _publish().status_code == 403


def test_republish_unchanged_keeps_approval_changed_goes_back_to_review(env):
    env["store"].seed("d1", display_name="Ada Lovelace", occasion="birthday")
    assert _publish().json()["publication"]["status"] == "approved"
    r = _publish(**{"Display Name": "Ada  L."})
    assert r.json()["publication"] == {
        "status": "pending",
        "display_name": "Ada L.",
        "occasion": "birthday",
    }
    env["store"].seed("d1", status="rejected", display_name="Ada Lovelace")
    assert _publish().json()["publication"]["status"] == "pending"  # ask again after a rejection


def test_unpublish_is_immediate_and_owner_only(env):
    env["store"].seed("d1")
    assert client.get("/dao/designs/public").json()["total"] == 1
    r = _publish(Public="no")
    assert r.status_code == 200 and r.json()["publication"] is None
    assert client.get("/dao/designs/public").json()["total"] == 0
    assert client.get("/dao/designs/public/d1.png").status_code == 404
    assert _publish(Public="no").status_code == 200  # nothing to remove
    env["store"].seed("d1", eh=OTHER_EH)
    assert _publish(Public="no").status_code == 403


def test_publish_and_unpublish_fail_closed_when_github_is_down(env):
    env["store"].write_error = True
    assert _publish().status_code == 503
    assert _publish(Public="no").status_code == 503


def test_lost_races_are_retried_then_given_up(env):
    env["store"].lose_races = 2
    assert _publish().status_code == 200
    env["store"].lose_races = 10
    assert _publish(**{"Display Name": "New"}).status_code == 503


def test_malformed_index_fails_closed(env):
    env["store"].data = b'{"v": 1, "designs": []}'
    assert _publish().status_code == 503
    assert client.get("/dao/designs/public").status_code == 503


# ---- review / pending ----


def _review(decision="approve", design_id="d1"):
    return client.post(
        "/dao/designs/review",
        data={"text": _text(gallery.REVIEW_TAG, **{"Design ID": design_id, "Decision": decision})},
    )


def test_review_and_pending_need_their_own_signed_tag(env):
    _governor(env)
    for route in ("/dao/designs/review", "/dao/designs/pending"):
        assert client.post(route, data={"text": _text(gallery.PUBLISH_TAG)}).status_code == 400


def test_only_governors_review(env):
    env["store"].seed("d1", status="pending")
    assert _review().status_code == 403
    assert (
        client.post("/dao/designs/pending", data={"text": _text(gallery.PENDING_TAG)}).status_code
        == 403
    )


def test_governor_approves_and_rejects(env):
    _governor(env)
    env["store"].seed("d1", status="pending")
    r = _review()
    assert r.status_code == 200 and r.json()["publication"]["status"] == "approved"
    assert env["store"].index()["designs"]["d1"]["reviewed_at"]
    assert _review("reject").json()["publication"]["status"] == "rejected"
    assert _review("maybe").status_code == 400
    assert _review(design_id="gone").status_code == 404
    env["store"].write_error = True
    assert _review().status_code == 503


def test_pending_list_for_governors(env):
    _governor(env)
    env["store"].seed("d2", status="pending", requested_at="2026-12-05T00:00:00Z")
    env["store"].seed("d1", status="pending", requested_at="2026-12-04T00:00:00Z")
    env["store"].seed("d3")
    r = client.post("/dao/designs/pending", data={"text": _text(gallery.PENDING_TAG)})
    rows = r.json()["designs"]
    assert [x["design_id"] for x in rows] == ["d1", "d2"]
    assert rows[0]["image_path"].startswith(f"/dao/designs/image/{EH}/d1.png?exp=")
    assert client.get(rows[0]["image_path"]).status_code == 404  # signed; PNG not in fixture
    env["store"].read_error = True
    assert (
        client.post("/dao/designs/pending", data={"text": _text(gallery.PENDING_TAG)}).status_code
        == 503
    )


def test_pending_needs_the_url_secret(env):
    _governor(env)
    env["secret"] = ""
    assert (
        client.post("/dao/designs/pending", data={"text": _text(gallery.PENDING_TAG)}).status_code
        == 503
    )


# ---- public list and files ----


def test_public_list_approved_only_newest_first_filtered_paged(env):
    env["store"].seed("old", reviewed_at="2026-12-01T00:00:00Z", has_bg=False, has_layers=False)
    env["store"].seed("new", reviewed_at="2026-12-09T00:00:00Z", occasion="wedding")
    env["store"].seed("wait", status="pending")
    env["store"].seed("no", status="rejected")
    r = client.get("/dao/designs/public")
    body = r.json()
    assert r.headers["access-control-allow-origin"] == "*"
    assert [x["design_id"] for x in body["designs"]] == ["new", "old"]
    assert body["total"] == 2 and "wedding" in body["occasions"]
    assert body["designs"][0]["background_path"] == "/dao/designs/public/new.bg.png"
    assert (
        body["designs"][1]["background_path"] is None and body["designs"][1]["layers_path"] is None
    )
    assert EH not in r.text and EMAIL not in r.text
    assert [
        x["design_id"] for x in client.get("/dao/designs/public?occasion=Wedding").json()["designs"]
    ] == ["new"]
    page = client.get("/dao/designs/public?offset=1&limit=1").json()
    assert [x["design_id"] for x in page["designs"]] == ["old"] and page["total"] == 2
    assert (
        client.get("/dao/designs/public?offset=-5&limit=0").json()["designs"][0]["design_id"]
        == "new"
    )


def test_public_list_is_cached_and_fails_closed(env):
    env["store"].seed("a")
    assert client.get("/dao/designs/public").json()["total"] == 1
    env["store"].read_error = True
    assert client.get("/dao/designs/public").json()["total"] == 1  # served from the cache
    gallery._cache.update(at=0.0, index=None)
    assert client.get("/dao/designs/public").status_code == 503


def test_public_files_only_for_approved_designs(env):
    env["store"].seed("d1")
    env["store"].seed("p1", status="pending")
    env["raw"][f"designs/{EH}/d1.png"] = b"PNG"
    env["raw"][f"designs/{EH}/d1.layers.json"] = json.dumps(
        {"v": 1, "logo": {"src": "data:image/png;base64,AAA"}, "texts": []}
    ).encode()
    r = client.get("/dao/designs/public/d1.png")
    assert r.status_code == 200 and r.content == b"PNG" and r.headers["content-type"] == "image/png"
    layers = client.get("/dao/designs/public/d1.layers.json")
    assert layers.json() == {"v": 1, "logo": None, "texts": []}
    assert client.get("/dao/designs/public/d1.bg.png").status_code == 404  # not stored
    assert client.get("/dao/designs/public/p1.png").status_code == 404
    assert client.get("/dao/designs/public/zz.png").status_code == 404
    assert client.get("/dao/designs/public/d1.json").status_code == 404
    env["raw"][f"designs/{EH}/d1.layers.json"] = b"{nope"
    assert client.get("/dao/designs/public/d1.layers.json").status_code == 404
    env["raw"][f"designs/{EH}/d1.layers.json"] = b"[1]"
    assert client.get("/dao/designs/public/d1.layers.json").status_code == 404
    gallery._cache.update(at=0.0, index=None)
    env["store"].read_error = True
    assert client.get("/dao/designs/public/d1.png").status_code == 503


# ---- the owner's own list carries the publication state ----


def test_owner_list_shows_publication(env, monkeypatch):
    env["listing"][f"designs/{EH}"].append({"name": "d2.json"})
    files = {
        f"designs/{EH}/d1.json": json.dumps(
            {"design_id": "d1", "created_at": "2026-12-01"}
        ).encode(),
        f"designs/{EH}/d2.json": json.dumps(
            {"design_id": "d2", "created_at": "2026-12-02"}
        ).encode(),
    }
    monkeypatch.setattr(github_upload, "get_file_content", lambda o, r, p: files.get(p))
    env["store"].seed("d1", status="pending")
    env["store"].seed("x", eh=OTHER_EH)
    r = client.post("/dao/designs/list", data={"text": _text("[DESIGNS LIST REQUEST]")})
    rows = {x["design_id"]: x["publication"] for x in r.json()["designs"]}
    assert rows == {
        "d1": {"status": "pending", "display_name": "Ada", "occasion": "birthday"},
        "d2": None,
    }
    gallery._cache.update(at=0.0, index=None)
    env["store"].read_error = True
    r = client.post("/dao/designs/list", data={"text": _text("[DESIGNS LIST REQUEST]")})
    assert r.status_code == 200 and all(x["publication"] is None for x in r.json()["designs"])


# ---- github helpers ----


class _Resp:
    def __init__(self, status, body=None, text=""):
        self.status_code, self._body, self.text = status, body, text

    def json(self):
        return self._body


def test_github_helpers(monkeypatch):
    monkeypatch.setattr(github_upload, "get_settings", lambda: SimpleNamespace(github_pat=""))
    with pytest.raises(github_upload.GitHubUnavailable):
        github_upload.get_file_with_sha("o", "r", "p")
    with pytest.raises(github_upload.GitHubUnavailable):
        github_upload.put_file_with_sha("o", "r", "main", "p", b"x", None, "m")
    monkeypatch.setattr(github_upload, "get_settings", lambda: SimpleNamespace(github_pat="T"))

    gets = iter(
        [
            _Resp(404),
            _Resp(200, {"content": base64.b64encode(b"hi").decode(), "sha": "s1"}),
            _Resp(500),
            requests.ConnectionError("x"),
        ]
    )

    def fake_get(*a, **k):
        v = next(gets)
        if isinstance(v, Exception):
            raise v
        return v

    monkeypatch.setattr(github_upload.requests, "get", fake_get)
    assert github_upload.get_file_with_sha("o", "r", "p") == (None, None)
    assert github_upload.get_file_with_sha("o", "r", "p") == (b"hi", "s1")
    for _ in range(2):
        with pytest.raises(github_upload.GitHubUnavailable):
            github_upload.get_file_with_sha("o", "r", "p")

    sent = []
    puts = iter(
        [
            _Resp(201),
            _Resp(409),
            _Resp(422, text='{"message": "sha does not match"}'),
            _Resp(422, text="other"),
            requests.ConnectionError("x"),
        ]
    )

    def fake_put(url, headers, timeout, json):
        sent.append(json)
        v = next(puts)
        if isinstance(v, Exception):
            raise v
        return v

    monkeypatch.setattr(github_upload.requests, "put", fake_put)
    assert github_upload.put_file_with_sha("o", "r", "main", "p", b"x", None, "m") is True
    assert "sha" not in sent[0]
    assert github_upload.put_file_with_sha("o", "r", "main", "p", b"x", "s1", "m") is False
    assert sent[1]["sha"] == "s1"
    assert github_upload.put_file_with_sha("o", "r", "main", "p", b"x", "s1", "m") is False
    for _ in range(2):
        with pytest.raises(github_upload.GitHubUnavailable):
            github_upload.put_file_with_sha("o", "r", "main", "p", b"x", "s1", "m")
