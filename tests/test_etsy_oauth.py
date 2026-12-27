"""KAN-340: Etsy OAuth (PKCE) consent, token storage/refresh, callback route."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
import time
import urllib.parse

import pytest
from fastapi.testclient import TestClient

from truesight_dao_client.server.config import get_settings
from truesight_dao_client.server.main import create_app
from truesight_dao_client.server.services import etsy


class _Resp:
    def __init__(self, status: int, payload: dict | None = None, text: str = ""):
        self.status_code = status
        self._payload = payload or {}
        self.text = text or json.dumps(self._payload)

    def json(self):
        return self._payload


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("DAO_PROTOCOL_ETSY_KEYSTRING", "kstr")
    monkeypatch.setenv("DAO_PROTOCOL_ETSY_SHARED_SECRET", "ssec")
    monkeypatch.setenv("DAO_PROTOCOL_ETSY_TOKEN_FILE", str(tmp_path / "etsy" / "etsy_token.json"))
    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()


@pytest.fixture
def posts(monkeypatch):
    calls: list[dict] = []
    replies: list[_Resp] = []

    def fake_post(url, data=None, headers=None, timeout=None):
        calls.append({"url": url, "data": data, "headers": headers})
        return replies.pop(0)

    monkeypatch.setattr(etsy.requests, "post", fake_post)
    return calls, replies


def _token(n: int = 1, expires_in: int = 3600) -> dict:
    return {"access_token": f"777.acc{n}", "refresh_token": f"777.ref{n}", "expires_in": expires_in}


def test_api_key_header_needs_both_parts(env, monkeypatch):
    assert etsy.api_key_header() == "kstr:ssec"
    monkeypatch.setenv("DAO_PROTOCOL_ETSY_SHARED_SECRET", "")
    get_settings.cache_clear()
    with pytest.raises(etsy.EtsyError):
        etsy.api_key_header()


def test_code_challenge_is_s256_base64url_without_padding():
    verifier = "abc"
    expected = base64.urlsafe_b64encode(hashlib.sha256(b"abc").digest()).rstrip(b"=").decode()
    assert etsy.code_challenge(verifier) == expected
    assert "=" not in etsy.code_challenge("x" * 128)


def test_start_consent_writes_private_pending_and_builds_url(env):
    url = etsy.start_consent(now=1000.0)
    pending = json.loads(etsy.pending_path().read_text())
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
    assert url.startswith(etsy.AUTH_URL + "?")
    assert q["client_id"] == "kstr"
    assert q["redirect_uri"] == "https://edgar.truesight.me/etsy/callback"
    assert q["state"] == pending["state"]
    assert q["code_challenge"] == etsy.code_challenge(pending["code_verifier"])
    assert q["code_challenge_method"] == "S256"
    assert set(q["scope"].split()) >= {
        "transactions_r",
        "transactions_w",
        "email_r",
        "shops_w",
        "listings_w",
    }
    assert stat.S_IMODE(os.stat(etsy.pending_path()).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(etsy.pending_path().parent).st_mode) == 0o700
    # The shared secret never goes into the consent URL.
    assert "ssec" not in url


def test_complete_consent_exchanges_code_and_stores_token(env, posts):
    calls, replies = posts
    etsy.start_consent(now=1000.0)
    pending = json.loads(etsy.pending_path().read_text())
    replies.append(_Resp(200, _token()))
    record = etsy.complete_consent("thecode", pending["state"], now=1010.0)
    assert record["user_id"] == "777"
    sent = calls[0]["data"]
    assert calls[0]["url"] == etsy.TOKEN_URL
    assert sent["grant_type"] == "authorization_code"
    assert sent["code"] == "thecode"
    assert sent["code_verifier"] == pending["code_verifier"]
    stored = json.loads(etsy.token_path().read_text())
    assert stored["refresh_token"] == "777.ref1"
    assert stored["expires_at"] == 1010.0 + 3600
    assert stat.S_IMODE(os.stat(etsy.token_path()).st_mode) == 0o600
    assert not etsy.pending_path().exists()


@pytest.mark.parametrize(
    "state,code,now,msg",
    [
        ("wrong", "c", 1010.0, "state"),
        ("", "c", 1010.0, "state"),
        (None, "c", 1000.0 + etsy.PENDING_TTL_S + 1, "expired"),
        (None, "", 1010.0, "no authorization code"),
    ],
)
def test_complete_consent_refuses(env, posts, state, code, now, msg):
    etsy.start_consent(now=1000.0)
    pending = json.loads(etsy.pending_path().read_text())
    with pytest.raises(etsy.EtsyError, match=msg):
        etsy.complete_consent(code, pending["state"] if state is None else state, now=now)
    assert not etsy.token_path().exists()
    assert posts[0] == []


def test_complete_consent_without_pending_is_refused(env, posts):
    with pytest.raises(etsy.EtsyError, match="no consent in progress"):
        etsy.complete_consent("c", "s")


def test_failed_exchange_stores_nothing_and_keeps_pending(env, posts):
    _, replies = posts
    etsy.start_consent(now=1000.0)
    state = json.loads(etsy.pending_path().read_text())["state"]
    replies.append(_Resp(400, {"error": "invalid_grant"}))
    with pytest.raises(etsy.EtsyError, match="HTTP 400"):
        etsy.complete_consent("c", state, now=1010.0)
    assert not etsy.token_path().exists()
    assert etsy.pending_path().exists()


def test_access_token_not_connected(env):
    with pytest.raises(etsy.NotConnected):
        etsy.access_token()


def test_access_token_reuses_until_margin_then_refreshes_and_rotates(env, posts):
    calls, replies = posts
    etsy._store_token(_token(1), now=0.0)
    assert etsy.access_token(now=3600 - etsy.REFRESH_MARGIN_S - 1) == "777.acc1"
    assert calls == []
    replies.append(_Resp(200, _token(2)))
    assert etsy.access_token(now=3600 - etsy.REFRESH_MARGIN_S + 1) == "777.acc2"
    assert calls[0]["data"] == {
        "grant_type": "refresh_token",
        "client_id": "kstr",
        "refresh_token": "777.ref1",
    }
    assert json.loads(etsy.token_path().read_text())["refresh_token"] == "777.ref2"


def test_failed_refresh_keeps_stored_token(env, posts):
    _, replies = posts
    etsy._store_token(_token(1), now=0.0)
    replies.append(_Resp(503))
    with pytest.raises(etsy.EtsyError, match="refresh failed"):
        etsy.access_token(now=10_000.0)
    assert json.loads(etsy.token_path().read_text())["refresh_token"] == "777.ref1"


def test_store_token_rejects_incomplete_response(env):
    with pytest.raises(etsy.EtsyError):
        etsy._store_token({"access_token": "a"}, now=0.0)


def test_get_and_post_send_key_and_bearer(env, monkeypatch):
    etsy._store_token(_token(1), now=time.time())
    seen = {}

    def fake_get(url, headers=None, params=None, timeout=None):
        seen["get"] = (url, headers, params)
        return _Resp(200, {"ok": 1})

    def fake_post(url, data=None, headers=None, timeout=None):
        seen["post"] = (url, headers, data)
        return _Resp(201, {"ok": 2})

    monkeypatch.setattr(etsy.requests, "get", fake_get)
    monkeypatch.setattr(etsy.requests, "post", fake_post)
    assert etsy.get("/application/shops/1/receipts", {"limit": 1}) == {"ok": 1}
    url, headers, params = seen["get"]
    assert url == etsy.API_BASE + "/application/shops/1/receipts"
    assert headers == {"x-api-key": "kstr:ssec", "Authorization": "Bearer 777.acc1"}
    assert etsy.post("/x", {"a": "b"}) == {"ok": 2}
    assert etsy.get("/application/openapi-ping", auth=False) == {"ok": 1}
    assert "Authorization" not in seen["get"][1]


def test_get_raises_on_error(env, monkeypatch):
    monkeypatch.setattr(etsy.requests, "get", lambda *a, **k: _Resp(403, text="nope"))
    with pytest.raises(etsy.EtsyError, match="HTTP 403"):
        etsy.get("/application/openapi-ping", auth=False)


def test_post_raises_on_error(env, monkeypatch):
    etsy._store_token(_token(1), now=time.time())
    monkeypatch.setattr(etsy.requests, "post", lambda *a, **k: _Resp(400, text="bad"))
    with pytest.raises(etsy.EtsyError, match="HTTP 400"):
        etsy.post("/x", {})


def test_status_shows_no_secrets(env):
    assert etsy.status() == {
        "connected": False,
        "shop_id": "63068289",
        "user_id": "",
        "consent_pending": False,
    }
    etsy.start_consent()
    etsy._store_token(_token(1), now=0.0)
    s = etsy.status()
    assert s["connected"] is True and s["consent_pending"] is True and s["user_id"] == "777"
    assert "acc1" not in json.dumps(s) and "ref1" not in json.dumps(s)


def test_auth_link_main_prints_url(env, capsys):
    etsy.auth_link_main()
    out = capsys.readouterr().out
    assert out.startswith(etsy.AUTH_URL)
    assert etsy.pending_path().exists()


# -- route ---------------------------------------------------------------------------------


@pytest.fixture
def client(env):
    return TestClient(create_app())


def test_callback_success(client, posts):
    _, replies = posts
    etsy.start_consent()
    state = json.loads(etsy.pending_path().read_text())["state"]
    replies.append(_Resp(200, _token()))
    r = client.get("/etsy/callback", params={"code": "c", "state": state})
    assert r.status_code == 200
    assert "Etsy is connected" in r.text
    assert etsy.status()["connected"] is True


def test_callback_bad_state(client, posts):
    etsy.start_consent()
    r = client.get("/etsy/callback", params={"code": "c", "state": "<script>"})
    assert r.status_code == 400
    assert "state does not match" in r.text
    assert "<script>" not in r.text


def test_callback_etsy_error_is_escaped(client):
    r = client.get(
        "/etsy/callback", params={"error": "access_denied", "error_description": "<b>no</b>"}
    )
    assert r.status_code == 400
    assert "&lt;b&gt;no&lt;/b&gt;" in r.text


def test_status_route(client):
    r = client.get("/etsy/status")
    assert r.status_code == 200
    assert r.json()["connected"] is False


def test_missing_keystring_refuses_consent(env, monkeypatch):
    monkeypatch.setenv("DAO_PROTOCOL_ETSY_KEYSTRING", "")
    get_settings.cache_clear()
    with pytest.raises(etsy.EtsyError, match="KEYSTRING"):
        etsy.start_consent()


# -- truesight-dao-etsy-api (read-only, shared by Envoy and Sophia over SSH) ---------------


@pytest.fixture
def gets(monkeypatch):
    calls = []

    def fake_get(path, params=None, auth=True):
        calls.append((path, params))
        if path.endswith("/boom"):
            raise etsy.EtsyError("Etsy GET failed: HTTP 404")
        return {"count": 1, "results": [{"receipt_id": 1}]}

    monkeypatch.setattr(etsy, "get", fake_get)
    return calls


def test_api_main_fills_shop_id_and_params(env, gets, capsys):
    etsy.api_main(["/application/shops/{shop_id}/receipts", "limit=2", "offset=0"])
    assert gets == [
        (f"/application/shops/{etsy.shop_id()}/receipts", {"limit": "2", "offset": "0"})
    ]
    assert json.loads(capsys.readouterr().out)["count"] == 1


def test_api_main_without_params(env, gets, capsys):
    etsy.api_main(["/application/shops/{shop_id}"])
    assert gets[0][1] is None


@pytest.mark.parametrize(
    "argv",
    [
        ["/v3/public/oauth/token"],
        ["/application/../public/oauth/token"],
        ["/application/shops/1/receipts?limit=1"],
        ["/application/shops/1", "limit"],
        ["/application/shops/1", "=1"],
    ],
)
def test_api_main_refuses(env, gets, argv):
    with pytest.raises(SystemExit) as e:
        etsy.api_main(argv)
    assert e.value.code == 2 and gets == []


def test_api_main_reports_etsy_error(env, gets, capsys):
    with pytest.raises(SystemExit) as e:
        etsy.api_main(["/application/boom"])
    assert e.value.code == 1 and "HTTP 404" in capsys.readouterr().err
