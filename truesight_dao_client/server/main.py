"""FastAPI application factory + uvicorn entrypoint for the dao_protocol server.

Run locally::

    pip install -e .[server]
    truesight-dao-protocol-server                 # uses DAO_PROTOCOL_* env / .env
    # or:
    uvicorn truesight_dao_client.server.main:app --port 8010

PR1 mounts only the health router. Later slices register the dao / shipping /
meta_checkout / newsletter / email_agent / proxy / qr_code routers here.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

from .. import __version__
from .config import Settings, get_settings
from .routes import (
    asset_verify,
    dao_forms,
    dao,
    design_gallery,
    designs,
    etsy,
    events_catalog,
    instagram_staging,
    health,
    proxy,
    qr_code_check,
    qr_codes,
    query,
    shipping,
    shop_checkout,
    stripe_order_sync,
    stripe_subscription,
    stripe_webhook,
    subscription_obligation,
    tracking,
    watermark,
)


def _configure_logging() -> None:
    """Make app-namespace INFO visible on stderr without fighting uvicorn (KAN-233).

    The pre-existing `email_registration timing` INFO line never reached journald: nothing
    configured logging for this app, so with no handler on ROOT Python fell back to
    ``logging.lastResort`` -- which emits only WARNING and above. Every app INFO was dropped.

    Two traps this deliberately avoids:

    * ``logging.basicConfig()`` only installs a handler when ROOT has none, so calling it
      AFTER uvicorn has configured logging silently no-ops. We therefore set the app
      logger's level explicitly (that is the part uvicorn never does for us) and only
      install a root handler when ROOT genuinely has none.
    * ``propagate = False`` would suppress duplicates, but it also hides the records from
      pytest's ``caplog`` (which hooks ROOT) and from uvicorn's root handler. Records are
      propagated instead; ancestor *logger* levels do not re-filter propagated records,
      and the root handlers are NOTSET, so INFO passes.

    Idempotent so repeated ``create_app()`` calls (tests, reload) don't stack handlers.
    """
    app_logger = logging.getLogger("dao_protocol")
    if getattr(app_logger, "_dao_protocol_logging_configured", False):
        return
    app_logger.setLevel(logging.INFO)
    root = logging.getLogger()
    if not root.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s"))
        root.addHandler(handler)
    app_logger._dao_protocol_logging_configured = True


def _configure_bugsnag(settings: Settings) -> bool:
    """Configure Bugsnag if an API key is set. Empty key → no-op (SDK not even imported)."""
    if not settings.bugsnag_api_key:
        return False
    import bugsnag  # imported lazily so the package is only required when a key is set

    bugsnag.configure(
        api_key=settings.bugsnag_api_key,
        release_stage=settings.environment,
        app_version=__version__,
        project_root="/home/ubuntu/dao_protocol",
    )
    return True


def create_app() -> FastAPI:
    _configure_logging()
    settings = get_settings()
    app = FastAPI(
        title="TrueSight DAO protocol service",
        version=__version__,
        description=(
            "DAO/Agroverse integration surface extracted from the Rails Edgar "
            "app. See agentic_ai_context/EDGAR_DAO_EXTRACTION_PLAN.md."
        ),
    )
    if _configure_bugsnag(settings):
        from bugsnag.asgi import BugsnagMiddleware

        app.add_middleware(BugsnagMiddleware)

    # Mirror Edgar's global rack-cors (config/initializers/cors.rb): any origin, all methods,
    # no credentials, 2h preflight cache. Required for the agroverse.shop browser `fetch` to
    # /agroverse_shop/shipping_rates (PR4); harmless for the server-to-server routes.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
        allow_credentials=False,
        max_age=7200,
    )

    # Serve the static landing page at / (exact root only — API routes take precedence).
    static_dir = Path(__file__).resolve().parent / "static"
    index_html = static_dir / "index.html"

    @app.get("/", include_in_schema=False)
    async def root():
        return FileResponse(str(index_html))

    app.include_router(events_catalog.router, tags=["events_catalog"])
    app.include_router(health.router, tags=["health"])
    app.include_router(proxy.router, tags=["proxy"])
    app.include_router(tracking.router, tags=["tracking"])
    app.include_router(shipping.router, tags=["shipping"])
    app.include_router(asset_verify.router, tags=["asset_verify"])
    app.include_router(qr_codes.router, tags=["qr_codes"])
    app.include_router(dao_forms.router, tags=["dao_forms"])
    app.include_router(dao.router, tags=["dao"])
    app.include_router(designs.router, tags=["designs"])
    app.include_router(design_gallery.router, tags=["designs"])
    app.include_router(qr_code_check.router, tags=["qr_code_check"])
    app.include_router(shop_checkout.router, tags=["shop_checkout"])
    app.include_router(qr_code_check.router, prefix="/agroverse", tags=["qr_code_check"])
    app.include_router(stripe_order_sync.router, tags=["stripe_order_sync"])
    app.include_router(stripe_subscription.router, tags=["stripe_subscription"])
    app.include_router(stripe_webhook.router, tags=["stripe_webhook"])
    app.include_router(subscription_obligation.router, tags=["subscription_obligation"])
    app.include_router(query.router, tags=["dao_query"])
    app.include_router(etsy.router, tags=["etsy"])
    app.include_router(watermark.router, tags=["dao_watermark"])
    app.include_router(instagram_staging.router, tags=["instagram"])
    return app


# Module-level app for `uvicorn truesight_dao_client.server.main:app`.
app = create_app()


def main() -> None:
    """Console-script entrypoint (`truesight-dao-protocol-server`)."""
    import uvicorn

    settings = get_settings()
    uvicorn.run(
        "truesight_dao_client.server.main:app",
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level,
    )


if __name__ == "__main__":
    main()
