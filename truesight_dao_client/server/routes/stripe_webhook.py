"""`POST /stripe/webhook` — the CANONICAL Stripe webhook endpoint (dao_protocol / Edgar side).

This is one half of a two-repo contract. The identical shape lives on Rails
(``sentiment_importer`` ``WebhookController#stripe`` at ``POST /stripe/webhook``):

    POST /stripe/webhook
      1. verify the ``stripe-signature`` header against THIS endpoint's own
         ``whsec_`` (each Stripe endpoint gets its own signing secret)
      2. parse ``event["type"]`` / ``event["data"]["object"]``
      3. hand the event to a background task (never inline) so the HTTP ack is
         fast — Stripe retries anything slower than ~20s
      4. return the shared response contract

Response contract, byte-for-byte identical on both sides::

    200 {"status": "ok", "received": true, "event_type": "<type>", "queued": true}
    400 {"status": "error", "error": "<reason>"}          # bad/absent signature or payload
    503 {"status": "error", "error": "webhook_secret_not_configured"}

Why an endpoint here at all: Stripe can deliver the SAME event type to multiple
endpoints, each with an independent signing secret and independent retry state.
So ``checkout.session.completed`` can go to Rails (Edgar SaaS / Agroverse
subscription events) AND here (the DAO order-sync audit log) without either one
proxying the other. That is strictly better than the previous design, where
Rails called ``http://127.0.0.1:8010/stripe/order_sync`` over loopback — a hop
that could never work, because ``seni_ror`` and ``dao_protocol`` are different
hosts and the failure was swallowed by a ``rescue``.

NOTE on the legacy ``/stripe/subscription_webhook`` path: it is deliberately NOT
aliased here. ``routes/stripe_subscription.py`` already registers that exact path and
is included FIRST in ``main.py``, so a second registration would be silently shadowed
by FastAPI's first-match routing -- a duplicate-path footgun, not a compatibility
feature. That route keeps working untouched, with its own signature verification.
"""

from __future__ import annotations

import json
import logging

from fastapi import APIRouter, BackgroundTasks, Request, Response
from fastapi.responses import JSONResponse

from .. import order_sync
from ..config import get_settings
from ..services.sandbox_sheet import (
    mark_subscription_cancelled,
    mark_subscription_failed,
    write_subscription_row,
)

logger = logging.getLogger(__name__)

router = APIRouter()

# Stripe sends the signature header in this casing.
SIGNATURE_HEADER = "stripe-signature"


# --------------------------------------------------------------------------- #
# core: verify -> parse -> dispatch -> respond
# --------------------------------------------------------------------------- #
def _error(reason: str, status_code: int = 400) -> JSONResponse:
    return JSONResponse({"status": "error", "error": reason}, status_code=status_code)


def verify_and_parse(
    payload: bytes, sig_header: str
) -> tuple[dict | None, JSONResponse | None]:
    """Verify the signature and return ``(event, error_response)``.

    Exactly one of the two is non-None. Never returns an event that has not
    been signature-verified.
    """
    if not sig_header:
        return None, _error("missing stripe-signature header")

    secret = (get_settings().stripe_webhook_secret or "").strip()
    if not secret:
        # Do NOT fall through to processing unverified events. Fail loudly enough
        # to be diagnosable, because a silent 400 here looks like a Stripe problem
        # while the real cause is a missing credential.
        logger.error(
            "[stripe_webhook] DAO_PROTOCOL_STRIPE_WEBHOOK_SECRET is not configured; "
            "refusing to process an unverified Stripe event"
        )
        return None, _error("webhook_secret_not_configured", status_code=503)

    try:
        import stripe

        event_obj = stripe.Webhook.construct_event(
            payload=payload,
            sig_header=sig_header,
            secret=secret,
        )
    except ValueError:
        return None, _error("invalid payload")
    except Exception as exc:  # stripe.error.SignatureVerificationError and friends
        if type(exc).__name__ == "SignatureVerificationError":
            return None, _error("invalid signature")
        raise

    # Convert StripeObject to a plain dict so .get() works reliably.
    return json.loads(str(event_obj)), None


def _handle_checkout_session_completed(data: dict) -> bool:
    """DAO order-sync audit log (the ledger-tagged path)."""
    session_id = str(data.get("id") or "").strip()
    if not session_id:
        logger.warning("[stripe_webhook] checkout.session.completed with no session id")
        return False
    result = order_sync.sync(session_id)
    logger.info(
        "[stripe_webhook] order_sync(%s) -> %s", session_id, result.get("status")
    )
    return True


def _handle_checkout_subscription(data: dict) -> bool:
    """First charge of an Agroverse subscription arrives as checkout.session.completed."""
    customer_email = (data.get("customer_details") or {}).get("email", "") or data.get(
        "customer_email", ""
    )
    subscription_id = str(data.get("subscription") or "")
    if not subscription_id:
        return False
    write_subscription_row(
        customer_email=customer_email,
        subscription_id=subscription_id,
        invoice_id=str(data.get("invoice") or ""),
        status="active",
    )
    return True


def _handle_invoice_paid(data: dict) -> bool:
    subscription_id = str(data.get("subscription") or "")
    if not subscription_id:
        return False
    write_subscription_row(
        customer_email=str(data.get("customer_email") or data.get("customer") or ""),
        subscription_id=subscription_id,
        invoice_id=str(data.get("id") or ""),
        status="active",
    )
    return True


def _handle_invoice_failed(data: dict) -> bool:
    subscription_id = str(data.get("subscription") or "")
    if not subscription_id:
        return False
    mark_subscription_failed(
        subscription_id=subscription_id, invoice_id=str(data.get("id") or "")
    )
    return True


def _handle_subscription_deleted(data: dict) -> bool:
    subscription_id = str(data.get("id") or "")
    if not subscription_id:
        return False
    mark_subscription_cancelled(subscription_id=subscription_id)
    return True


# One entry per event type we act on. Anything absent is acked and ignored --
# Stripe treats a non-2xx as a delivery failure and retries for days.
HANDLERS = {
    "checkout.session.completed": (
        _handle_checkout_session_completed,
        _handle_checkout_subscription,
    ),
    # An asynchronous payment method confirms AFTER checkout.session.completed,
    # with the same session id and payment_status "paid" by then. The order-sync
    # path skips unpaid sessions, so this is the event that actually writes the
    # row for those orders.
    "checkout.session.async_payment_succeeded": (_handle_checkout_session_completed,),
    "invoice.paid": (_handle_invoice_paid,),
    "invoice.payment_succeeded": (_handle_invoice_paid,),
    "invoice.payment_failed": (_handle_invoice_failed,),
    "customer.subscription.deleted": (_handle_subscription_deleted,),
}


def dispatch(event: dict) -> bool:
    """Run every handler registered for this event type. True if any acted."""
    event_type = event.get("type", "")
    data = (event.get("data") or {}).get("object") or {}
    handled = False
    for handler in HANDLERS.get(event_type, ()):
        try:
            handled = handler(data) or handled
        except Exception:
            # One failing handler must not stop the others, and must not make us
            # non-2xx (that would trigger a Stripe retry storm). Log loudly.
            logger.exception(
                "[stripe_webhook] handler %s failed for %s",
                handler.__name__,
                event_type,
            )
    if not handled:
        logger.info("[stripe_webhook] %s acked, no handler acted", event_type)
    return handled


async def _process(request: Request, background_tasks: BackgroundTasks) -> Response:
    payload = await request.body()
    event, err = verify_and_parse(payload, request.headers.get(SIGNATURE_HEADER, ""))
    if err is not None:
        return err

    event_type = event.get("type", "")
    background_tasks.add_task(dispatch, event)
    return JSONResponse(
        {"status": "ok", "received": True, "event_type": event_type, "queued": True}
    )


@router.post("/stripe/webhook")
async def stripe_webhook(
    request: Request, background_tasks: BackgroundTasks
) -> Response:
    return await _process(request, background_tasks)
