"""`POST /stripe/order_sync?session_id=…` — the delegation target for Rails' shared
`/stripe_webhook` `checkout.session.completed` handler (PR6b). Runs the order-sync audit-log
(ledger-tagged path); meta/Wix stays on Rails. The webhook ENTRY remains on Rails (it also routes
trading-SaaS subscription events), so this is invoked by Rails, not a public Stripe webhook.

Because it is NOT signature-verified, it is gated on a SHARED TOKEN instead
(`DAO_PROTOCOL_ORDER_SYNC_SHARED_TOKEN`, header `X-Order-Sync-Token` or `?token=`). Without
that gate a caller can make this box perform an unbounded number of live Stripe API lookups
for free -- and, for a leaked and still-unpaid session id, force that session's row to be
written. Empty configured token -> 503 fail closed, never "allow".
"""

from __future__ import annotations

import hmac

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .. import order_sync
from ..config import get_settings

router = APIRouter()


TOKEN_HEADER = "x-order-sync-token"


def _authorization(request: Request) -> str:
    """Return the authorization state: ok, denied, or unconfigured.

    Tri-state on purpose: an unset token must NOT mean "open", or every deployment that
    forgot the env var silently exposes the route.
    """
    expected = (get_settings().order_sync_shared_token or "").strip()
    if not expected:
        return "unconfigured"
    supplied = (
        request.headers.get(TOKEN_HEADER) or request.query_params.get("token") or ""
    ).strip()
    if hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
        return "ok"
    return "denied"


@router.post("/stripe/order_sync")
async def stripe_order_sync(request: Request) -> JSONResponse:
    state = _authorization(request)
    if state == "unconfigured":
        return JSONResponse(
            {"status": "error", "error": "order_sync_token_not_configured"},
            status_code=503,
        )
    if state == "denied":
        return JSONResponse(
            {"status": "error", "error": "unauthorized"}, status_code=401
        )

    session_id = (request.query_params.get("session_id") or "").strip()
    if not session_id:
        try:
            form = await request.form()
            session_id = str(form.get("session_id") or "").strip()
        except Exception:
            session_id = ""
    if not session_id:
        return JSONResponse(
            {"status": "error", "error": "session_id required"}, status_code=400
        )
    try:
        return JSONResponse(order_sync.sync(session_id))
    except Exception as exc:
        return JSONResponse({"status": "error", "error": str(exc)}, status_code=500)
