"""Tests for the canonical `/stripe/webhook` contract (dao_protocol side).

No network: stripe's signature verification and every downstream handler is mocked.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from truesight_dao_client.server.main import create_app
from truesight_dao_client.server.routes import stripe_webhook

client = TestClient(create_app())


class _FakeStripeEvent:
    """Mimics stripe's StripeObject: str() yields JSON, as the real class does.

    ``verify_and_parse`` normalises via ``json.loads(str(event_obj))``, so the stub
    must serialise -- a bare SimpleNamespace would not, and the test would be
    exercising a code path production never takes.
    """

    def __init__(self, payload: dict):
        self._payload = payload

    def __str__(self) -> str:
        return json.dumps(self._payload)


class SignatureVerificationError(Exception):
    """Stand-in matched by class NAME (the module avoids importing stripe.error)."""


def _settings(secret="whsec_test"):
    return SimpleNamespace(stripe_webhook_secret=secret)


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setattr(stripe_webhook, "get_settings", lambda: _settings())


def _event(event_type="checkout.session.completed", obj=None):
    # NOTE: `obj or {...}` would substitute a valid id for the empty dict, silently
    # breaking the "no session id" case. Test `is None` explicitly.
    payload = {"id": "cs_live_1"} if obj is None else obj
    return {"id": "evt_1", "type": event_type, "data": {"object": payload}}


# --------------------------------------------------------------------------- #
# verify_and_parse
# --------------------------------------------------------------------------- #
def test_missing_signature_header_is_400():
    event, err = stripe_webhook.verify_and_parse(b"{}", "")
    assert event is None
    assert err.status_code == 400


def test_unconfigured_secret_is_503_not_a_silent_pass(monkeypatch):
    """A missing whsec_ must not fall through to processing an unverified event."""
    monkeypatch.setattr(stripe_webhook, "get_settings", lambda: _settings(secret=""))
    event, err = stripe_webhook.verify_and_parse(b"{}", "t=1,v1=abc")
    assert event is None
    assert err.status_code == 503


def test_bad_signature_is_400(monkeypatch):
    import stripe

    def _boom(**kwargs):
        raise SignatureVerificationError("bad")

    monkeypatch.setattr(stripe.Webhook, "construct_event", _boom)
    event, err = stripe_webhook.verify_and_parse(b"{}", "t=1,v1=bad")
    assert event is None
    assert err.status_code == 400


def test_invalid_payload_is_400(monkeypatch):
    import stripe

    def _boom(**kwargs):
        raise ValueError("bad json")

    monkeypatch.setattr(stripe.Webhook, "construct_event", _boom)
    event, err = stripe_webhook.verify_and_parse(b"{}", "t=1,v1=abc")
    assert event is None
    assert err.status_code == 400


def test_verified_event_is_returned_as_plain_dict(monkeypatch):
    """The real StripeObject serialises to JSON; the module must yield a dict."""
    import stripe

    fake = _FakeStripeEvent({"type": "invoice.paid", "id": "evt_1"})
    monkeypatch.setattr(stripe.Webhook, "construct_event", lambda **kwargs: fake)
    event, err = stripe_webhook.verify_and_parse(b"{}", "t=1,v1=abc")
    assert err is None
    assert isinstance(event, dict)
    assert event["type"] == "invoice.paid"


# --------------------------------------------------------------------------- #
# endpoint contract
# --------------------------------------------------------------------------- #
def test_webhook_acks_and_queues(monkeypatch):
    monkeypatch.setattr(
        stripe_webhook, "verify_and_parse", lambda payload, sig: (_event(), None)
    )
    monkeypatch.setattr(stripe_webhook, "dispatch", lambda ev: True)
    r = client.post(
        "/stripe/webhook", content=b"{}", headers={"stripe-signature": "t=1,v1=x"}
    )
    assert r.status_code == 200
    assert r.json() == {
        "status": "ok",
        "received": True,
        "event_type": "checkout.session.completed",
        "queued": True,
    }


def test_webhook_rejects_unsigned(monkeypatch):
    monkeypatch.setattr(
        stripe_webhook,
        "verify_and_parse",
        lambda payload, sig: (
            None,
            stripe_webhook._error("missing stripe-signature header"),
        ),
    )
    r = client.post("/stripe/webhook", content=b"{}")
    assert r.status_code == 400
    assert r.json()["status"] == "error"


def test_unhandled_event_still_acks(monkeypatch):
    """Stripe retries anything non-2xx, so unknown types must be acked."""
    monkeypatch.setattr(
        stripe_webhook,
        "verify_and_parse",
        lambda payload, sig: (_event("customer.created"), None),
    )
    monkeypatch.setattr(stripe_webhook, "dispatch", lambda ev: False)
    r = client.post(
        "/stripe/webhook", content=b"{}", headers={"stripe-signature": "t=1,v1=x"}
    )
    assert r.status_code == 200
    assert r.json()["queued"] is True


def test_canonical_path_is_registered():
    paths = {getattr(r, "path", None) for r in create_app().routes}
    assert "/stripe/webhook" in paths


def test_legacy_subscription_path_still_registered_and_not_shadowed():
    """`/stripe/subscription_webhook` must stay owned by stripe_subscription.

    It is intentionally NOT aliased in this module -- a duplicate registration would
    be silently shadowed by FastAPI first-match routing.
    """
    from truesight_dao_client.server.routes import stripe_subscription

    assert not any(
        getattr(r, "path", None) == "/stripe/subscription_webhook"
        for r in stripe_webhook.router.routes
    )
    assert any(
        getattr(r, "path", None) == "/stripe/subscription_webhook"
        for r in stripe_subscription.router.routes
    )


# --------------------------------------------------------------------------- #
# dispatch
# --------------------------------------------------------------------------- #
def test_checkout_session_completed_runs_order_sync(monkeypatch):
    seen = {}
    monkeypatch.setattr(
        stripe_webhook.order_sync,
        "sync",
        lambda sid: seen.update({"sid": sid}) or {"status": "created"},
    )
    assert (
        stripe_webhook.dispatch(
            _event("checkout.session.completed", {"id": "cs_live_9"})
        )
        is True
    )
    assert seen["sid"] == "cs_live_9"


def test_checkout_session_without_id_is_not_handled(monkeypatch):
    monkeypatch.setattr(
        stripe_webhook.order_sync, "sync", lambda sid: {"status": "created"}
    )
    assert stripe_webhook.dispatch(_event("checkout.session.completed", {})) is False


def test_handler_exception_does_not_stop_other_handlers(monkeypatch):
    """A failing order_sync must still let the subscription write run, and 2xx."""

    def _boom(sid):
        raise RuntimeError("sheet down")

    monkeypatch.setattr(stripe_webhook.order_sync, "sync", _boom)
    wrote = {}
    monkeypatch.setattr(
        stripe_webhook, "write_subscription_row", lambda **kw: wrote.update(kw)
    )
    assert (
        stripe_webhook.dispatch(_event(obj={"id": "cs_1", "subscription": "sub_1"}))
        is True
    )
    assert wrote["subscription_id"] == "sub_1"


def test_subscription_deleted_marks_cancelled(monkeypatch):
    seen = {}
    monkeypatch.setattr(
        stripe_webhook, "mark_subscription_cancelled", lambda **kw: seen.update(kw)
    )
    assert (
        stripe_webhook.dispatch(
            _event("customer.subscription.deleted", {"id": "sub_9"})
        )
        is True
    )
    assert seen["subscription_id"] == "sub_9"
