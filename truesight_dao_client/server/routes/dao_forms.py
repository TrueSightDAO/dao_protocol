"""GET /dao/dao-forms -- native port of the ``daoForms`` GAS web app (KAN-306, R3).

Mirrors ``doGet`` in ``web_app.js`` (scriptId
``1QtK-InsHH6SBtxoxc33-y4vQvuNkbhlkUi_9S1X-AaEgIlSlygM1iZtP``). Parameters are taken
from the raw query string the way GAS reads ``e.parameter``, so the dispatch order and
the "any non-empty value is truthy" rule stay identical.

The path was checked against ``routes/`` -- nothing else claims it.
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ..native import dao_forms as native
from ..native import dao_forms_providers as providers

router = APIRouter()

# The external-ledger provider holds no instance state (its module docstring explains why),
# so one shared instance behaves like the script's per-execution cache and cannot go stale
# between requests.
native.set_providers(providers.DaoFormsProviders())


@router.get("/dao/dao-forms")
def dao_forms(request: Request) -> JSONResponse:
    return JSONResponse(native.handle_query(dict(request.query_params)))
