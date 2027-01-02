"""KAN-361: Instagram Graph API service (services/instagram.py)."""

from __future__ import annotations

import json

import pytest

from truesight_dao_client.server.config import get_settings
from truesight_dao_client.server.services import instagram as ig

IG = "17841461769445287"


@pytest.fixture
def token(monkeypatch):
    monkeypatch.setenv("DAO_PROTOCOL_INSTAGRAM_TOKEN", "tok")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


class Resp:
    def __init__(self, data, status=200):
        self._data = data
        self.status_code = status
        self.text = json.dumps(data)

    def json(self):
        return self._data


class FakeGraph:
    """Records calls; answers by (method, path suffix)."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def _answer(self, method, url, payload):
        self.calls.append((method, url, payload))
        for (m, suffix), answer in self.routes.items():
            if m == method and url.split("?")[0].endswith(suffix):
                return Resp(*answer) if isinstance(answer, tuple) else Resp(answer)
        raise AssertionError(f"unexpected {method} {url}")

    def get(self, url, params=None, timeout=None):
        return self._answer("GET", url, dict(params or {}))

    def post(self, url, data=None, headers=None, timeout=None):
        payload = data if isinstance(data, dict) else {"_headers": headers}
        return self._answer("POST", url, payload)


def install(monkeypatch, routes):
    fake = FakeGraph(routes)
    monkeypatch.setattr(ig.requests, "get", fake.get)
    monkeypatch.setattr(ig.requests, "post", fake.post)
    return fake


PRODUCTS = {
    "data": [
        {"product_id": "111", "review_status": "approved"},
        {"product_id": "222", "review_status": "pending"},
    ]
}


def test_not_configured(monkeypatch):
    monkeypatch.delenv("DAO_PROTOCOL_INSTAGRAM_TOKEN", raising=False)
    get_settings.cache_clear()
    with pytest.raises(ig.NotConfigured):
        ig.get("/me")
    get_settings.cache_clear()


def test_get_sends_token_and_version(token, monkeypatch):
    fake = install(monkeypatch, {("GET", "/me"): {"id": "1"}})
    assert ig.get("/me", {"fields": "id"}) == {"id": "1"}
    method, url, params = fake.calls[0]
    assert url == "https://graph.facebook.com/v23.0/me"
    assert params == {"fields": "id", "access_token": "tok"}


def test_error_message_has_no_token(token, monkeypatch):
    install(monkeypatch, {("GET", "/me"): ({"error": {"message": "Bad thing"}}, 400)})
    with pytest.raises(ig.InstagramError) as e:
        ig.get("/me")
    assert "Bad thing" in str(e.value) and "tok" not in str(e.value)


def test_list_media_paginates_and_limits(token, monkeypatch):
    pages = iter(
        [
            Resp({"data": [{"id": "3"}], "paging": {}}),
        ]
    )
    install(
        monkeypatch,
        {("GET", f"/{IG}/media"): {"data": [{"id": "1"}, {"id": "2"}], "paging": {"next": "N"}}},
    )
    monkeypatch.setattr(
        ig.requests,
        "get",
        lambda url, params=None, timeout=None: (
            next(pages)
            if url == "N"
            else Resp({"data": [{"id": "1"}, {"id": "2"}], "paging": {"next": "N"}})
        ),
    )
    assert [m["id"] for m in ig.list_media()] == ["1", "2", "3"]
    assert [m["id"] for m in ig.list_media(limit=1)] == ["1"]


def test_insights_reel_and_fallback(token, monkeypatch):
    calls = []

    def fake_get(path, params=None):
        calls.append(params["metric"])
        if "ig_reels_avg_watch_time" in params["metric"] or "views" in params["metric"]:
            raise ig.InstagramError("unsupported metric")
        return {"data": [{"name": "reach", "values": [{"value": 7}]}]}

    monkeypatch.setattr(ig, "get", fake_get)
    assert ig.media_insights({"id": "1", "media_product_type": "REELS"}) == {"reach": 7}
    assert len(calls) == 3  # reels set -> feed set -> minimal set


def test_insights_all_fail(token, monkeypatch):
    def boom(path, params=None):
        raise ig.InstagramError("nope")

    monkeypatch.setattr(ig, "get", boom)
    with pytest.raises(ig.InstagramError):
        ig.media_insights({"id": "9", "media_product_type": "FEED"})


def test_default_collaborators(monkeypatch):
    monkeypatch.setenv("DAO_PROTOCOL_INSTAGRAM_DEFAULT_COLLABORATORS", "@garyjob, kiki ")
    get_settings.cache_clear()
    assert ig.default_collaborators() == ["garyjob", "kiki"]
    monkeypatch.delenv("DAO_PROTOCOL_INSTAGRAM_DEFAULT_COLLABORATORS")
    get_settings.cache_clear()
    assert ig.default_collaborators() == ["garyjob"]


def test_validate_plan(tmp_path):
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x")
    ok = {"kind": "reel", "video_file": str(video), "caption": "hi", "collaborators": ["a"]}
    assert ig.validate_plan(ok) == []
    bad = dict(ok, video_file=str(tmp_path / "missing.mp4"), caption="x" * 2201)
    bad["collaborators"] = ["a", "b", "c", "d"]
    errs = ig.validate_plan(bad)
    assert any("caption" in e for e in errs) and any("collaborators" in e for e in errs)
    assert any("not found" in e for e in errs)
    assert ig.validate_plan({"kind": "reel"})[0].startswith("a reel needs")
    assert ig.validate_plan({"kind": "reel", "video_url": "u", "caption": "#a " * 31})
    assert ig.validate_plan({"kind": "image"})
    assert ig.validate_plan({"kind": "image", "image_url": "u", "products": list("123456")})
    assert ig.validate_plan({"kind": "carousel", "items": ["a"]})
    assert ig.validate_plan({"kind": "carousel", "items": ["a", "b"], "products": ["1"]})
    assert ig.validate_plan({"kind": "carousel", "items": ["a", "b"]}) == []


def test_check_products(token, monkeypatch):
    install(monkeypatch, {("GET", f"/{IG}/catalog_product_search"): PRODUCTS})
    assert ig.check_products([]) == []
    errs = ig.check_products(["111", "222", "333"])
    assert len(errs) == 2 and "pending" in errs[0] and "333" in errs[1]


def test_publish_reel_from_url(token, monkeypatch):
    fake = install(
        monkeypatch,
        {
            ("GET", f"/{IG}/catalog_product_search"): PRODUCTS,
            ("POST", f"/{IG}/media"): {"id": "C1"},
            ("GET", "/C1"): {"status_code": "FINISHED"},
            ("POST", f"/{IG}/media_publish"): {"id": "M1"},
            ("GET", "/M1"): {"id": "M1", "permalink": "https://www.instagram.com/reel/abc/"},
        },
    )
    plan = {
        "kind": "reel",
        "video_url": "https://x/v.mp4",
        "caption": "Hello",
        "collaborators": ["garyjob"],
        "products": ["111"],
    }
    out = ig.publish(plan, sleep=lambda s: None)
    assert out["permalink"].endswith("/reel/abc/")
    create = next(c for c in fake.calls if c[0] == "POST" and c[1].endswith("/media"))[2]
    assert create["media_type"] == "REELS" and create["video_url"] == "https://x/v.mp4"
    assert json.loads(create["collaborators"]) == ["garyjob"]
    assert json.loads(create["product_tags"]) == [{"product_id": "111"}]
    assert create["share_to_feed"] == "true"
    assert "cover_url" not in create  # empty values are not sent


@pytest.fixture
def staging(monkeypatch, tmp_path):
    d = tmp_path / "staging"
    monkeypatch.setenv("DAO_PROTOCOL_INSTAGRAM_STAGING_DIR", str(d))
    monkeypatch.setenv("DAO_PROTOCOL_INSTAGRAM_PUBLIC_BASE_URL", "https://edgar.example/")
    get_settings.cache_clear()
    yield d
    get_settings.cache_clear()


def test_publish_reel_file_is_staged_and_served_by_url(token, staging, monkeypatch, tmp_path):
    video = tmp_path / "v.mp4"
    video.write_bytes(b"12345")
    seen = {}
    fake = install(
        monkeypatch,
        {
            ("POST", f"/{IG}/media"): {"id": "C2"},
            ("POST", f"/{IG}/media_publish"): {"id": "M2"},
            ("GET", "/M2"): {"id": "M2", "permalink": "p"},
        },
    )
    real_get = fake.get

    def get(url, params=None, timeout=None):
        if url.endswith("/C2"):  # while Meta processes, the staged copy is served
            create = next(c for c in fake.calls if c[1].endswith(f"/{IG}/media"))[2]
            name = create["video_url"].rsplit("/", 1)[1]
            seen["url"] = create["video_url"]
            seen["bytes"] = ig.staged_video(name).read_bytes()
            return Resp({"status_code": "FINISHED"})
        return real_get(url, params=params, timeout=timeout)

    monkeypatch.setattr(ig.requests, "get", get)
    out = ig.publish(
        {"kind": "reel", "video_file": str(video), "caption": ""}, sleep=lambda s: None
    )
    assert out["permalink"] == "p"
    assert seen["url"].startswith("https://edgar.example/instagram/staged/")
    assert seen["bytes"] == b"12345"
    create = next(c for c in fake.calls if c[1].endswith(f"/{IG}/media"))[2]
    assert "upload_type" not in create
    assert list(staging.glob("*.mp4")) == []  # deleted after publishing


def test_staged_copy_deleted_when_processing_fails(token, staging, monkeypatch, tmp_path):
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x")
    install(
        monkeypatch,
        {
            ("POST", f"/{IG}/media"): {"id": "C9"},
            ("GET", "/C9"): {"status_code": "ERROR", "status": "bad"},
        },
    )
    with pytest.raises(ig.InstagramError, match="ERROR"):
        ig.publish({"kind": "reel", "video_file": str(video)}, sleep=lambda s: None)
    assert list(staging.glob("*.mp4")) == []


def test_stage_video_sweeps_expired_leftovers(staging, tmp_path):
    import os
    import time

    staging.mkdir(parents=True)
    old = staging / ("a" * 32 + ".mp4")
    old.write_bytes(b"old")
    os.utime(old, (time.time() - 3 * 3600,) * 2)
    fresh = staging / ("b" * 32 + ".mp4")
    fresh.write_bytes(b"fresh")
    src = tmp_path / "v.mp4"
    src.write_bytes(b"v")
    path, url = ig.stage_video(str(src))
    assert not old.exists() and fresh.exists() and path.read_bytes() == b"v"
    assert url == "https://edgar.example/instagram/staged/" + path.name


def test_staged_video_lookup(staging):
    import os
    import time

    staging.mkdir(parents=True)
    good = staging / ("c" * 32 + ".mp4")
    good.write_bytes(b"v")
    assert ig.staged_video(good.name) == good
    assert ig.staged_video("../secret.mp4") is None
    assert ig.staged_video("C" * 32 + ".mp4") is None
    assert ig.staged_video("d" * 32 + ".mp4") is None  # missing
    os.utime(good, (time.time() - 3 * 3600,) * 2)
    assert ig.staged_video(good.name) is None  # expired


def test_staged_route(staging):
    from fastapi.testclient import TestClient

    from truesight_dao_client.server.main import create_app

    staging.mkdir(parents=True)
    (staging / ("e" * 32 + ".mp4")).write_bytes(b"video")
    client = TestClient(create_app())
    r = client.get("/instagram/staged/" + "e" * 32 + ".mp4")
    assert r.status_code == 200 and r.content == b"video"
    assert r.headers["content-type"] == "video/mp4"
    assert client.get("/instagram/staged/nope.mp4").status_code == 404


def test_publish_waits_then_fails_on_error(token, monkeypatch):
    statuses = iter([{"status_code": "IN_PROGRESS"}, {"status_code": "ERROR", "status": "bad"}])
    install(monkeypatch, {("POST", f"/{IG}/media"): {"id": "C3"}})
    real_get = ig.get
    monkeypatch.setattr(
        ig, "get", lambda path, params=None: next(statuses) if path == "/C3" else real_get(path)
    )
    sleeps = []
    with pytest.raises(ig.InstagramError, match="ERROR"):
        ig.publish({"kind": "reel", "video_url": "u", "caption": ""}, sleep=sleeps.append)
    assert sleeps == [ig.POLL_S]


def test_wait_ready_times_out(token, monkeypatch):
    monkeypatch.setattr(ig, "get", lambda path, params=None: {"status_code": "IN_PROGRESS"})
    monkeypatch.setattr(ig, "POLL_MAX_S", 10)
    with pytest.raises(ig.InstagramError, match="still IN_PROGRESS"):
        ig._wait_ready("C", sleep=lambda s: None)


def test_publish_refuses_invalid_plan(token, monkeypatch):
    fake = install(monkeypatch, {("GET", f"/{IG}/catalog_product_search"): PRODUCTS})
    with pytest.raises(ig.InstagramError, match="pending"):
        ig.publish({"kind": "reel", "video_url": "u", "products": ["222"]})
    assert all(c[0] == "GET" for c in fake.calls)  # nothing was created


def test_publish_image_tags_have_positions(token, monkeypatch):
    fake = install(
        monkeypatch,
        {
            ("GET", f"/{IG}/catalog_product_search"): PRODUCTS,
            ("POST", f"/{IG}/media"): {"id": "C4"},
            ("GET", "/C4"): {"status_code": "FINISHED"},
            ("POST", f"/{IG}/media_publish"): {"id": "M4"},
            ("GET", "/M4"): {"id": "M4"},
        },
    )
    ig.publish(
        {"kind": "image", "image_url": "https://x/i.jpg", "caption": "c", "products": ["111"]},
        sleep=lambda s: None,
    )
    create = next(c for c in fake.calls if c[1].endswith(f"/{IG}/media"))[2]
    assert json.loads(create["product_tags"]) == [{"product_id": "111", "x": 0.5, "y": 0.5}]


def test_publish_carousel(token, monkeypatch):
    ids = iter(["K1", "K2", "P1"])
    created = []
    fake = install(
        monkeypatch,
        {
            ("GET", "/K2"): {"status_code": "FINISHED"},
            ("GET", "/P1"): {"status_code": "FINISHED"},
            ("POST", f"/{IG}/media_publish"): {"id": "M5"},
            ("GET", "/M5"): {"id": "M5"},
        },
    )
    real_post = fake.post

    def post(url, data=None, headers=None, timeout=None):
        if url.endswith(f"/{IG}/media"):
            created.append(dict(data))
            return Resp({"id": next(ids)})
        return real_post(url, data=data, headers=headers, timeout=timeout)

    monkeypatch.setattr(ig.requests, "post", post)
    ig.publish(
        {"kind": "carousel", "items": ["https://x/a.jpg", "https://x/b.mp4"], "caption": "c"},
        sleep=lambda s: None,
    )
    assert created[0] == {
        "is_carousel_item": "true",
        "image_url": "https://x/a.jpg",
        "access_token": "tok",
    }
    assert created[1]["media_type"] == "VIDEO"
    assert created[2]["media_type"] == "CAROUSEL" and created[2]["children"] == "K1,K2"


def test_publish_unknown_kind(token, monkeypatch):
    install(monkeypatch, {})
    with pytest.raises(ig.InstagramError, match="unknown"):
        ig.publish({"kind": "story"})


def test_publishing_quota(token, monkeypatch):
    install(
        monkeypatch,
        {
            ("GET", f"/{IG}/content_publishing_limit"): {
                "data": [
                    {"quota_usage": 2, "config": {"quota_total": 100, "quota_duration": 86400}}
                ]
            }
        },
    )
    assert ig.publishing_quota() == {"used": 2, "total": 100, "window_s": 86400}


# -- console script ------------------------------------------------------------------------


def test_cli_dry_run_posts_nothing(token, monkeypatch, tmp_path, capsys):
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x")
    cap = tmp_path / "cap.txt"
    cap.write_text("Caption #cacao\n", encoding="utf-8")
    monkeypatch.setattr(ig, "check_products", lambda ids: [])
    monkeypatch.setattr(ig, "publishing_quota", lambda: {"used": 0})
    monkeypatch.setattr(ig, "publish", lambda plan: pytest.fail("published on a dry run"))
    ig.cli_main(
        ["publish-reel", "--video-file", str(video), "--caption-file", str(cap), "--product", "1"]
    )
    out = json.loads(capsys.readouterr().out)
    assert out["dry_run"] is True
    assert out["plan"]["collaborators"] == ["garyjob"]
    assert out["plan"]["caption_preview"] == "Caption #cacao"


def test_cli_confirm_publishes(token, monkeypatch, capsys):
    seen = {}
    monkeypatch.setattr(ig, "check_products", lambda ids: [])
    monkeypatch.setattr(ig, "publish", lambda plan: seen.update(plan) or {"id": "M"})
    ig.cli_main(
        [
            "publish-image",
            "--image-url",
            "https://x/i.jpg",
            "--caption",
            "c",
            "--no-collaborators",
            "--collaborator",
            "@kiki",
            "--confirm",
        ]
    )
    assert seen["collaborators"] == ["kiki"] and seen["kind"] == "image"
    assert json.loads(capsys.readouterr().out) == {"published": {"id": "M"}}


def test_cli_invalid_plan_exits_2(token, monkeypatch, capsys):
    monkeypatch.setattr(ig, "check_products", lambda ids: [])
    with pytest.raises(SystemExit) as e:
        ig.cli_main(["publish-carousel", "--item", "a", "--confirm"])
    assert e.value.code == 2
    assert json.loads(capsys.readouterr().out)["ok"] is False


def test_cli_reel_options(token, monkeypatch):
    plan = {}
    monkeypatch.setattr(ig, "check_products", lambda ids: [])
    monkeypatch.setattr(ig, "publish", lambda p: plan.update(p) or {})
    ig.cli_main(
        [
            "publish-reel",
            "--video-url",
            "https://x/v.mp4",
            "--reels-tab-only",
            "--thumb-offset-ms",
            "1500",
            "--confirm",
        ]
    )
    assert plan["share_to_feed"] is False and plan["thumb_offset_ms"] == 1500


def test_cli_reads(token, monkeypatch, capsys):
    monkeypatch.setattr(ig, "get", lambda path, params=None: {"path": path, "params": params})
    ig.cli_main(["get", "/{ig_user_id}", "fields=username"])
    assert json.loads(capsys.readouterr().out) == {
        "path": f"/{IG}",
        "params": {"fields": "username"},
    }
    monkeypatch.setattr(
        ig,
        "list_media",
        lambda limit=None: [
            {"id": "1", "caption": "Line one\nmore", "media_product_type": "REELS"}
        ],
    )
    monkeypatch.setattr(ig, "media_insights", lambda m: {"views": 5})
    ig.cli_main(["media", "--limit", "1"])
    row = json.loads(capsys.readouterr().out)[0]
    assert row["caption"] == "Line one" and row["insights"] == {"views": 5}
    monkeypatch.setattr(
        ig, "catalog_products", lambda q="": [{"product_id": "1", "product_name": "Bar", "x": 1}]
    )
    ig.cli_main(["products"])
    assert json.loads(capsys.readouterr().out)[0]["product_name"] == "Bar"
    monkeypatch.setattr(ig, "publishing_quota", lambda: {"used": 1})
    ig.cli_main(["quota"])
    assert json.loads(capsys.readouterr().out) == {"used": 1}


def test_cli_bad_get_params(token):
    with pytest.raises(SystemExit):
        ig.cli_main(["get", "/me", "novalue"])
    with pytest.raises(SystemExit):
        ig.cli_main(["get", "/me?x=1"])


def test_cli_error_exit_1(token, monkeypatch, capsys):
    def boom():
        raise ig.InstagramError("down")

    monkeypatch.setattr(ig, "publishing_quota", boom)
    with pytest.raises(SystemExit) as e:
        ig.cli_main(["quota"])
    assert e.value.code == 1 and "down" in capsys.readouterr().err


def test_non_json_error_body(token, monkeypatch):
    class Bad(Resp):
        def json(self):
            raise ValueError("not json")

    monkeypatch.setattr(ig.requests, "get", lambda url, params=None, timeout=None: Bad({}, 502))
    with pytest.raises(ig.InstagramError, match="HTTP 502"):
        ig.get("/me")


def test_catalog_products_query_and_pages(token, monkeypatch):
    seen = []

    def fake_get(url, params=None, timeout=None):
        seen.append((url, params))
        if url == "NEXT":
            return Resp({"data": [{"product_id": "2"}]})
        return Resp({"data": [{"product_id": "1"}], "paging": {"next": "NEXT"}})

    monkeypatch.setattr(ig.requests, "get", fake_get)
    assert [p["product_id"] for p in ig.catalog_products("bar")] == ["1", "2"]
    assert seen[0][1]["q"] == "bar" and seen[0][1]["catalog_id"] == "1714757439459452"


def test_validate_reel_too_many_products():
    plan = {"kind": "reel", "video_url": "u", "products": [str(i) for i in range(31)]}
    assert any("30 product tags" in e for e in ig.validate_plan(plan))


def test_publish_with_location(token, monkeypatch):
    fake = install(
        monkeypatch,
        {
            ("POST", f"/{IG}/media"): {"id": "C9"},
            ("GET", "/C9"): {"status_code": "PUBLISHED"},
            ("POST", f"/{IG}/media_publish"): {"id": "M9"},
            ("GET", "/M9"): {"id": "M9"},
        },
    )
    ig.publish({"kind": "reel", "video_url": "u", "location_id": "42"}, sleep=lambda s: None)
    create = next(c for c in fake.calls if c[1].endswith(f"/{IG}/media"))[2]
    assert create["location_id"] == "42"


def test_cli_duplicate_collaborator_and_insight_error(token, monkeypatch, capsys):
    plan = {}
    monkeypatch.setattr(ig, "check_products", lambda ids: [])
    monkeypatch.setattr(ig, "publish", lambda p: plan.update(p) or {})
    ig.cli_main(["publish-reel", "--video-url", "u", "--collaborator", "garyjob", "--confirm"])
    assert plan["collaborators"] == ["garyjob"]
    capsys.readouterr()

    def boom(m):
        raise ig.InstagramError("no insights")

    monkeypatch.setattr(ig, "list_media", lambda limit=None: [{"id": "1"}, {"id": "2"}])
    monkeypatch.setattr(ig, "media_insights", boom)
    ig.cli_main(["media"])
    rows = json.loads(capsys.readouterr().out)
    assert rows[0]["insights_error"] == "no insights"
    ig.cli_main(["media", "--no-insights"])
    assert "insights" not in json.loads(capsys.readouterr().out)[0]


# -- Facebook Page Reels (cross-post) ------------------------------------------------------

PAGE = "134405056427787"


def _fb_routes(extra=None):
    routes = {
        ("GET", f"/{PAGE}"): {"access_token": "page-tok"},
        ("POST", f"/{PAGE}/video_reels"): {"video_id": "V1", "post_id": "P9"},
        ("POST", "/video-upload/v23.0/V1"): {"success": True},
        ("GET", "/V1"): {"status": {"uploading_phase": {"status": "complete"}}},
    }
    routes.update(extra or {})
    return routes


def test_facebook_reel_start_upload_finish(token, monkeypatch):
    statuses = iter(
        [
            {"status": {"uploading_phase": {"status": "in_progress"}}},
            {"status": {"uploading_phase": {"status": "complete"}}},
        ]
    )
    fake = install(monkeypatch, _fb_routes())
    real_get = fake.get

    def get(url, params=None, timeout=None):
        if url.endswith("/V1"):
            fake.calls.append(("GET", url, dict(params)))
            return Resp(next(statuses))
        return real_get(url, params=params, timeout=timeout)

    monkeypatch.setattr(ig.requests, "get", get)
    sleeps = []
    out = ig.publish_facebook_reel("https://edgar/x.mp4", "cap", sleep=sleeps.append)
    assert out == {
        "video_id": "V1",
        "post_id": "P9",
        "permalink": "https://www.facebook.com/reel/V1",
    }
    assert sleeps == [ig.POLL_S]
    reels = [c[2] for c in fake.calls if c[1].endswith(f"/{PAGE}/video_reels")]
    assert reels[0] == {"upload_phase": "start", "access_token": "page-tok"}
    assert reels[1]["upload_phase"] == "finish" and reels[1]["video_state"] == "PUBLISHED"
    assert reels[1]["description"] == "cap" and reels[1]["video_id"] == "V1"
    upload = next(c for c in fake.calls if "/video-upload/" in c[1])[2]["_headers"]
    assert upload == {"Authorization": "OAuth page-tok", "file_url": "https://edgar/x.mp4"}
    status_call = next(c for c in fake.calls if c[0] == "GET" and c[1].endswith("/V1"))
    assert status_call[2]["access_token"] == "page-tok"


def test_facebook_needs_page_token(token, monkeypatch):
    install(monkeypatch, {("GET", f"/{PAGE}"): {"id": PAGE}})
    with pytest.raises(ig.InstagramError, match="no Page access token"):
        ig.page_token()


@pytest.mark.parametrize(
    "status",
    [
        {"uploading_phase": {"status": "error"}},
        {"video_status": "error", "uploading_phase": {"status": "in_progress"}},
    ],
)
def test_facebook_upload_error(token, monkeypatch, status):
    install(monkeypatch, _fb_routes({("GET", "/V1"): {"status": status}}))
    with pytest.raises(ig.InstagramError, match="upload failed"):
        ig.publish_facebook_reel("https://e/x.mp4", "c", sleep=lambda s: None)


def test_facebook_upload_times_out(token, monkeypatch):
    install(monkeypatch, _fb_routes({("GET", "/V1"): {}}))
    monkeypatch.setattr(ig, "POLL_MAX_S", 10)
    with pytest.raises(ig.InstagramError, match="still uploading"):
        ig.publish_facebook_reel("https://e/x.mp4", "c", sleep=lambda s: None)


def _ig_reel_routes():
    return {
        ("POST", f"/{IG}/media"): {"id": "C7"},
        ("GET", "/C7"): {"status_code": "FINISHED"},
        ("POST", f"/{IG}/media_publish"): {"id": "M7"},
        ("GET", "/M7"): {"id": "M7", "permalink": "ig-p"},
    }


def test_publish_reel_also_posts_to_facebook(token, staging, monkeypatch, tmp_path):
    video = tmp_path / "v.mp4"
    video.write_bytes(b"v")
    fake = install(monkeypatch, {**_ig_reel_routes(), **_fb_routes()})
    out = ig.publish(
        {"kind": "reel", "video_file": str(video), "caption": "hi", "facebook": True},
        sleep=lambda s: None,
    )
    assert out["permalink"] == "ig-p"
    assert out["facebook"]["permalink"] == "https://www.facebook.com/reel/V1"
    upload = next(c for c in fake.calls if "/video-upload/" in c[1])[2]["_headers"]
    assert upload["file_url"].startswith("https://edgar.example/instagram/staged/")
    assert list(staging.glob("*.mp4")) == []  # kept until Facebook fetched it, then deleted


def test_facebook_failure_keeps_instagram_post(token, monkeypatch):
    install(
        monkeypatch,
        {**_ig_reel_routes(), ("GET", f"/{PAGE}"): ({"error": {"message": "nope"}}, 400)},
    )
    out = ig.publish(
        {"kind": "reel", "video_url": "https://x/v.mp4", "facebook": True},
        sleep=lambda s: None,
    )
    assert out["permalink"] == "ig-p" and "nope" in out["facebook"]["error"]


def test_cli_warns_when_facebook_fails(token, monkeypatch, capsys):
    monkeypatch.setattr(ig, "check_products", lambda ids: [])
    seen = {}

    def fake_publish(plan):
        seen.update(plan)
        return {"permalink": "ig-p", "facebook": {"error": "boom"}}

    monkeypatch.setattr(ig, "publish", fake_publish)
    ig.cli_main(["publish-reel", "--video-url", "https://x/v.mp4", "--confirm"])
    assert seen["facebook"] is True
    assert "Facebook failed: boom" in capsys.readouterr().err
    ig.cli_main(["publish-reel", "--video-url", "https://x/v.mp4", "--no-facebook", "--confirm"])
    assert seen["facebook"] is False


def test_facebook_caption_gets_product_links(token, monkeypatch):
    install(
        monkeypatch,
        {
            ("GET", "/111"): {"name": "Cacao A", "url": "https://shop/a"},
            ("GET", "/222"): {"name": "", "url": "https://shop/b"},
            ("GET", "/333"): {"name": "No link"},
        },
    )
    assert ig._with_product_links("cap", ["111", "222", "333"]) == (
        "cap\n\nCacao A: https://shop/a\n222: https://shop/b"
    )
    assert ig._with_product_links("", ["111"]) == "Cacao A: https://shop/a"
    assert ig._with_product_links("cap", ["333"]) == "cap"


def test_publish_reel_facebook_description_has_links(token, monkeypatch):
    fake = install(
        monkeypatch,
        {
            **_ig_reel_routes(),
            **_fb_routes(),
            ("GET", f"/{IG}/catalog_product_search"): PRODUCTS,
            ("GET", "/111"): {"name": "Cacao A", "url": "https://shop/a"},
        },
    )
    ig.publish(
        {
            "kind": "reel",
            "video_url": "https://x/v.mp4",
            "caption": "hi",
            "products": ["111"],
            "facebook": True,
        },
        sleep=lambda s: None,
    )
    finish = [c[2] for c in fake.calls if c[1].endswith(f"/{PAGE}/video_reels")][1]
    assert finish["description"] == "hi\n\nCacao A: https://shop/a"


def test_list_discovered_media_pages_with_cursor(monkeypatch):
    calls = []
    pages = [
        {
            "business_discovery": {
                "media": {
                    "data": [{"id": "1"}, {"id": "2"}],
                    "paging": {"cursors": {"after": "C1"}},
                }
            }
        },
        {
            "business_discovery": {
                "media": {"data": [{"id": "3"}], "paging": {"cursors": {"after": "C2"}}}
            }
        },
        {"business_discovery": {"media": {"data": []}}},
    ]

    def fake_get(path, params=None):
        calls.append(params["fields"])
        return pages[len(calls) - 1]

    monkeypatch.setattr(ig, "get", fake_get)
    monkeypatch.setattr(ig, "ig_user_id", lambda: "IG")
    out = ig.list_discovered_media("garyjob", limit=120)
    assert [m["id"] for m in out] == ["1", "2", "3"]
    assert calls[0].startswith("business_discovery.username(garyjob){media.limit(50){")
    assert "view_count" in calls[0]
    assert "media.limit(50).after(C1){" in calls[1]


def test_list_discovered_media_stops_at_limit_and_without_cursor(monkeypatch):
    page = {
        "business_discovery": {
            "media": {
                "data": [{"id": str(i)} for i in range(3)],
                "paging": {"cursors": {"after": "C"}},
            }
        }
    }
    seen = []
    monkeypatch.setattr(ig, "get", lambda path, params=None: seen.append(params) or page)
    monkeypatch.setattr(ig, "ig_user_id", lambda: "IG")
    assert len(ig.list_discovered_media("x", limit=2)) == 2
    assert "media.limit(2){" in seen[0]["fields"]
    seen.clear()
    nocursor = {"business_discovery": {"media": {"data": [{"id": "1"}]}}}
    monkeypatch.setattr(ig, "get", lambda path, params=None: seen.append(1) or nocursor)
    assert len(ig.list_discovered_media("x", limit=10)) == 1 and len(seen) == 1
    monkeypatch.setattr(ig, "get", lambda path, params=None: {})
    assert ig.list_discovered_media("x") == []
