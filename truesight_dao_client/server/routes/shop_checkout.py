"""Agroverse Shop checkout-session creation \u2014 port of GAS `createCheckoutSession`.

`POST /agroverse_shop/create_checkout_session` \u2192 a Stripe `mode=payment` Checkout
Session, so the shop's conversion click no longer round-trips through Apps Script.

Deliberate departures from the GAS, all of them defect fixes:
  * errors are 4xx/5xx, not HTTP 200 with `{status:'error'}` \u2014 a caller keying off
    `response.ok` could not otherwise tell failure from success (the same trap fixed
    in `shipping.py`);
  * `shipping_options` is mandatory: GAS omitted it when EasyPost returned nothing,
    and Stripe reads an absent list as free shipping \u2014 the DAO absorbed the freight;
  * `quantity` is never defaulted with `or 1`, which would turn an explicit 0 into 1
    and bill a zero-quantity line item.
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ..config import get_settings
from ..services import easypost as easypost_service
from ..services import stripe_client
from .shipping import ORIGIN_ADDRESS, _destination, _to_float

router = APIRouter()

# Same hosts the GAS hardcoded. An unknown `environment` falls back to the live
# site rather than to a relative URL, which Stripe would reject.
_BASE_URLS = {
    "development": "https://beta.agroverse.shop",
    "production": "https://www.agroverse.shop",
}
_DEFAULT_BASE_URL = "https://www.agroverse.shop"

# Must stay in lockstep with js/checkout-shipping-calculator.js, which computes the
# same package weight client-side for the rates call.
_BASE_BOX_WEIGHT_OZ = 11.5
_PER_ITEM_WEIGHT_OZ = 0.65


def _error(message: str, status_code: int) -> JSONResponse:
    return JSONResponse({"status": "error", "error": message}, status_code=status_code)


def _absolute_image(image: object, base_url: str) -> str:
    """Make a cart item's image absolute + https, or drop it.

    Stripe rejects the entire session on one malformed image URL, so a bad value
    degrades to "no image" instead of failing the conversion click.
    """
    if not image:
        return ""
    url = str(image)
    if not url.startswith(("http://", "https://")):
        # A non-http scheme (`javascript:`, `data:`, `ftp:`) carries a ":" before any
        # "/". Drop it: prefixing turned `javascript:alert(1)` into a plausible-looking
        # https URL instead of discarding it, so "invalid image" silently became an image.
        if ":" in url.split("/", 1)[0]:
            return ""
        url = base_url + (url if url.startswith("/") else "/" + url)
    if url.startswith("http://"):
        url = "https://" + url[len("http://") :]
    return url if url.startswith("https://") else ""


@router.post("/agroverse_shop/create_checkout_session")
async def create_checkout_session(request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except (ValueError, UnicodeDecodeError):
        # json.JSONDecodeError is a ValueError. Narrow on purpose: a broad except
        # here would also swallow a Starlette/ASGI failure and report it as "bad JSON".
        return _error("Request body must be JSON", 400)
    if not isinstance(body, dict):
        return _error("Request body must be a JSON object", 400)

    cart = body.get("cart")
    if not isinstance(cart, dict):
        cart = {}
    items = cart.get("items")
    if not isinstance(items, list) or not items:
        return _error("Cart is empty", 400)

    environment = str(body.get("environment") or "production")
    base_url = _BASE_URLS.get(environment, _DEFAULT_BASE_URL)

    line_items: list[dict] = []
    total_quantity = 0
    product_weight_oz = 0.0
    for item in items:
        if not isinstance(item, dict):
            return _error("Each cart item must be an object", 400)
        try:
            price = float(item.get("price"))
        except (TypeError, ValueError):
            price = 0.0
        if price <= 0:
            label = item.get("name") or item.get("productId") or "item"
            return _error(
                f"Invalid price for product: {label}. Price must be greater than 0.",
                400,
            )
        raw_quantity = item.get("quantity")
        try:
            # NOT `item.get("quantity") or 1`: an explicit 0 would collapse to 1 and
            # a zero-quantity line item would be billed as one.
            quantity = int(raw_quantity) if raw_quantity is not None else 1
        except (TypeError, ValueError):
            quantity = 0
        if quantity <= 0:
            return _error("Cart item quantity must be greater than 0", 400)

        name = item.get("name") or "Product"
        product_data: dict = {"name": name, "description": name}
        image = _absolute_image(item.get("image"), base_url)
        if image:
            product_data["images"] = [image]

        line_items.append(
            {
                "quantity": quantity,
                "price_data": {
                    "currency": "usd",
                    "unit_amount": round(price * 100),
                    "product_data": product_data,
                },
            }
        )
        total_quantity += quantity
        product_weight_oz += _to_float(item.get("weight")) * quantity

    shipping_address = body.get("shippingAddress")
    to_address = _destination(
        shipping_address if isinstance(shipping_address, dict) else None
    )
    total_weight_oz = (
        product_weight_oz + _BASE_BOX_WEIGHT_OZ + (_PER_ITEM_WEIGHT_OZ * total_quantity)
    )
    shipping_options: list[dict] = []
    if to_address is not None:
        shipping_options = easypost_service.calculate_usps_rates(
            weight_oz=total_weight_oz,
            from_address=ORIGIN_ADDRESS,
            to_address=to_address,
            api_key=get_settings().easypost_api_key,
        )
    if not shipping_options:
        # Deliberately NOT continuing without rates. The GAS omitted
        # `shipping_options` in this case, which let Stripe charge zero freight and
        # silently moved the cost onto the DAO. Fail loudly instead.
        return _error(
            "Unable to calculate shipping options for this address. "
            "Please review the shipping address and try again.",
            400,
        )

    try:
        session = stripe_client.create_shop_checkout_session(
            line_items=line_items,
            shipping_options=shipping_options,
            success_url=base_url + "/order-status?session_id={CHECKOUT_SESSION_ID}",
            cancel_url=base_url + "/checkout",
            metadata={
                "cartSessionId": str(cart.get("sessionId") or ""),
                "environment": environment,
                "source": "agroverse_shop",
            },
        )
    except Exception as exc:  # noqa: BLE001 - surface Stripe's own message, not a traceback
        return _error(f"Stripe error: {exc}", 502)

    if session is None:
        # Same gate-off behaviour as the QR flow: no key configured -> no session.
        return _error("Stripe is not configured on this server", 503)

    return JSONResponse(
        {
            "status": "success",
            "checkoutUrl": getattr(session, "url", None),
            "sessionId": getattr(session, "id", None),
        }
    )
