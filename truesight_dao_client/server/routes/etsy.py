"""KAN-340: Etsy OAuth callback + connection status.

``GET /etsy/callback`` is where Etsy sends the shop owner after "Allow". It only completes
a consent that was started on the box (``truesight-dao-etsy-auth-link``); see
``services/etsy.py``. ``GET /etsy/status`` reports whether Edgar is connected, with no
secret values.
"""

from __future__ import annotations

import html
import logging

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

from ..services import etsy

logger = logging.getLogger("dao_protocol.routes.etsy")

router = APIRouter()


def _page(title: str, message: str, status: int) -> HTMLResponse:
    body = (
        "<!DOCTYPE html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{html.escape(title)}</title></head>"
        "<body style='font-family:system-ui,sans-serif;max-width:32rem;margin:3rem auto;"
        "padding:0 1rem;line-height:1.5'>"
        f"<h1 style='font-size:1.4rem'>{html.escape(title)}</h1><p>{html.escape(message)}</p>"
        "</body></html>"
    )
    return HTMLResponse(body, status_code=status)


@router.get("/etsy/callback", response_class=HTMLResponse)
def etsy_callback(
    code: str = "", state: str = "", error: str = "", error_description: str = ""
) -> HTMLResponse:
    if error:
        return _page("Etsy did not connect", f"Etsy said: {error_description or error}", 400)
    try:
        record = etsy.complete_consent(code, state)
    except etsy.EtsyError as exc:
        logger.warning("etsy callback refused: %s", exc)
        return _page("Etsy did not connect", str(exc), 400)
    return _page(
        "Etsy is connected",
        f"Edgar can now read AgroverseCacao orders and add tracking (Etsy user {record['user_id']}). "
        "You can close this page.",
        200,
    )


@router.get("/etsy/status")
def etsy_status() -> dict:
    return etsy.status()
