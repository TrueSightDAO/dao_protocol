"""GET /dao/qr-code-lookup -- native port of the ``qrCodes`` GAS web app (KAN-306, R2).

Mirrors ``doGetWebLedger_`` in ``qr_code_web_service.js``. Parameters are taken from the
raw query string the same way GAS reads ``e.parameter``, so the dispatch order and the
``=== "true"`` comparisons stay identical.

The path is NOT ``/dao/qr-codes``: that path already belongs to the Edgar query API
(``routes/query.py``), which serves the billing/movement view. This route is the
Apps-Script QR-code lookup service -- a different payload for the same subject.
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ..native import qr_codes as native

router = APIRouter()


@router.get("/dao/qr-code-lookup")
def qr_codes(request: Request) -> JSONResponse:
    return JSONResponse(native.handle_query(dict(request.query_params)))
