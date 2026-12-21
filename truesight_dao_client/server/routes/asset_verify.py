"""GET /dao/asset-verify -- native port of the GAS ``assetVerify`` web app (KAN-306).

Same JSON body as the Apps Script (``routes.js`` -> ``Routes.gas.assetVerify``):

    ?signature=<pubkeyBase64>            -> {"contributor_name": ...}
    ?signature=<pubkeyBase64>&full=true  -> voting rights + total assets block
    ?                                    -> {"error": "Signature parameter missing"}

``full`` is compared to the exact string ``"true"``: GAS does
``e.parameter.full === 'true'``, so ``full=1`` is NOT a full response.
"""

from __future__ import annotations

from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse

from ..native import asset_verify as native

router = APIRouter()


@router.get("/dao/asset-verify")
def asset_verify(
    signature: str | None = Query(default=None),
    full: str | None = Query(default=None),
) -> JSONResponse:
    return JSONResponse(native.respond_for_signature(signature, full == "true"))
