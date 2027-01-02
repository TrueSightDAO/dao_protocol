"""Runtime configuration for the dao_protocol server.

Settings are read from the environment (prefix ``DAO_PROTOCOL_``) or a local
``.env``. PR1 only needs the bind + metadata fields; later slices extend this
with the Sheets service-account path, Stripe / EasyPost / GitHub secrets, and
GAS shared secrets (kept here so there is one typed place to add them).
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Where the service-account JSONs were first provisioned: the Edgar web box.
# Kept as the final fallback so existing seni_ror deploys keep resolving even
# without any creds-dir configuration.
_LEGACY_CREDS_DIR = "/home/ubuntu/sentiment_importer/config"

# Other hosts that run this server keep the SAME filenames under a DIFFERENT
# directory (the autopilot EC2 ships them under config/google). We probe these
# in order so the server "just works" wherever it is deployed, instead of
# raising FileNotFoundError on a path that only exists on the Edgar box.
# The project's own checkout: a dao_protocol deploy ships its service-account
# JSONs under ``<repo>/config/google``. Resolved relative to THIS file so it
# works wherever the repo is checked out. Without it the server only found its
# own keys because ``DAO_PROTOCOL_GOOGLE_CREDS_DIR`` happened to be set in the
# box .env -- a deploy missing that line fell straight through to the legacy
# Edgar-box path, and /qr-code-check answered with a raw
# ``/home/ubuntu/sentiment_importer/config/...`` path (2026-12-05).
_PROJECT_CREDS_DIR = str(Path(__file__).resolve().parents[2] / "config" / "google")

_BUILTIN_CREDS_DIRS = (
    _PROJECT_CREDS_DIR,
    "/opt/truesight_autopilot/config/google",
    _LEGACY_CREDS_DIR,
)

# Field name -> credential filename. The filename is stable across hosts; only
# the containing directory changes, which is what we resolve below.
_SA_FILENAMES = {
    "google_sa_json": "edgar_dapp_listener_key.json",
    "google_sa_json_qr_lookup": "cypher_defense_gdrive_key.json",
    "google_sa_json_qr_sales": "agroverse_qr_code_gdrive_key.json",
    # KAN-274: Gmail OAuth (authorized-user) token the order notification sends with.
    "gmail_token_json": "admin_gmail_token.json",
    # KAN-361: custodian SA of the Content Marketing Schedule sheet (Published Content Index).
    "google_sa_json_content": "agroverse_ledger_manager_gdrive_key.json",
    # Main Ledger 'Currencies' writes: the tab is protected and agroverse-ledger-manager is
    # an editor; the default listener SA is not (found 2026-12-29: currency definition
    # failed with "You are trying to edit a protected cell").
    "google_sa_json_ledger": "agroverse_ledger_manager_gdrive_key.json",
}


def _resolve_sa_path(filename: str, creds_dirs: list[str]) -> str:
    """Return the first ``{dir}/{filename}`` that exists.

    If none exist, fall back to the legacy Edgar-box path so error messages name
    a concrete location rather than an empty string.

    KAN-281: a probe dir that is not readable by this process must not abort the
    search. ``Path.is_file()`` re-raises ``PermissionError`` (a subclass of
    OSError) on Python 3.10 rather than returning False, so a probe dir like
    ``/home/ubuntu/sentiment_importer/config`` -- owned by another user -- made
    every Settings() instantiation raise EACCES on a host that is not the Edgar
    box (e.g. a GitHub runner). Skipping unreadable candidates is strictly more
    forgiving: the search continues to the next dir, and if nothing is found the
    legacy fallback string is still returned.
    """
    for d in creds_dirs:
        if not d:
            continue
        candidate = Path(d) / filename
        try:
            if candidate.is_file():
                return str(candidate)
        except OSError:
            continue
    return str(Path(_LEGACY_CREDS_DIR) / filename)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="DAO_PROTOCOL_",
        env_file=".env",
        extra="ignore",
    )

    # --- service metadata ---------------------------------------------------
    service_name: str = "dao_protocol"
    environment: str = "development"  # development | production

    # --- bind --------------------------------------------------------------
    # Bind on all interfaces: the nginx reverse proxy (krake_ng) lives on a
    # SEPARATE host and reaches this service across the private network, the
    # same way it already proxies to the Rails app on :3002. The security
    # group — not a localhost bind — is what restricts who can hit :8010.
    host: str = "0.0.0.0"
    port: int = 8010

    log_level: str = "info"

    # Directory holding the service-account JSONs. Honors the autopilot's
    # ``GOOGLE_CREDS_DIR`` convention; ``DAO_PROTOCOL_GOOGLE_CREDS_DIR`` takes
    # precedence. When set, ``{dir}/<key>.json`` is preferred over the built-in
    # probe dirs. Leave empty to auto-resolve (see _resolve_google_sa_paths).
    google_creds_dir: str = ""

    # Service-account JSON paths. Leave UNSET to auto-resolve the filename from
    # google_creds_dir → GOOGLE_CREDS_DIR → built-in dirs (autopilot, then the
    # legacy Edgar box). Set DAO_PROTOCOL_GOOGLE_SA_JSON to pin an exact path
    # verbatim (operator override wins over auto-resolution).
    #   - google_sa_json          → Google Sheets writes (newsletter/email-agent tracking, etc.)
    #   - google_sa_json_qr_lookup → QR-code lookup tab (different perms)
    #   - google_sa_json_qr_sales  → QR-code sales tab (different perms)
    google_sa_json: str = ""
    google_sa_json_qr_lookup: str = ""
    google_sa_json_qr_sales: str = ""
    google_sa_json_content: str = ""
    google_sa_json_ledger: str = ""

    # EasyPost API key for USPS shipping rate quotes (PR4). NOT hardcoded — set
    # DAO_PROTOCOL_EASYPOST_API_KEY in the box's .env (gitignored). Empty → rate calc returns [].
    easypost_api_key: str = ""

    # Stripe secret key for the QR-code / meta-checkout flows (PR6). From DAO_PROTOCOL_STRIPE_SECRET_KEY
    # (box .env). Empty → MINTED-QR checkout returns an error (gate-off safe).
    stripe_secret_key: str = ""

    # Stripe webhook signing secret for subscription webhook verification. From
    # DAO_PROTOCOL_STRIPE_WEBHOOK_SECRET (box .env). Empty → webhook verification will fail.
    stripe_webhook_secret: str = ""

    # Shared token for POST /stripe/order_sync -- Rails' delegation target (PR6b). That
    # route takes no Stripe signature, so without this any caller can make this box issue
    # an unbounded number of sk_live_ Stripe API calls (and pre-fire an unpaid session's
    # row). Compared in constant time; empty -> fail closed (503).
    # From DAO_PROTOCOL_ORDER_SYNC_SHARED_TOKEN.
    order_sync_shared_token: str = ""

    # KAN-274: the admin "New order received!" notification the Stripe order-sync audit log
    # sends (parity with the Apps Script `sendOrderNotificationEmail`). The Apps Script
    # hard-codes its recipient; nothing is hard-coded here — leave these unset and the
    # notification is skipped and logged (the audit row is still written).
    # Sent through the Gmail API with an authorized-user OAuth token (gmail.send or
    # gmail.modify scope) for the admin mailbox, as its "+edgar" alias.
    # From DAO_PROTOCOL_ORDER_NOTIFICATION_{EMAIL,FROM} + DAO_PROTOCOL_GMAIL_{TOKEN_JSON,TIMEOUT_S}.
    # GMAIL_TOKEN_JSON defaults to `admin_gmail_token.json` in the Google creds dir.
    order_notification_email: str = ""
    order_notification_from: str = "Edgar <admin+edgar@truesight.me>"
    gmail_token_json: str = ""
    gmail_timeout_s: float = 20.0
    # "Your tree has been planted" emails to the QR owner and tree guardian, sent when a QR is
    # linked to a tree (native [TREE PLANTING LINK EVENT]). Same Gmail token as above.
    # DAO_PROTOCOL_TREE_NOTIFICATION_FROM.
    tree_notification_from: str = "TrueSight DAO <admin+edgar@truesight.me>"

    # GitHub PAT for /dao attachment uploads to TrueSightDAO repos (DAO_PROTOCOL_GITHUB_PAT).
    github_pat: str = ""

    # HMAC secret for the short-lived signed /dao/designs/image URLs (KAN-327). The
    # agroverse-designs repo is private, so the PNG route is authorised by a signed URL.
    # Empty -> both design routes return 503 (fail closed). DAO_PROTOCOL_DESIGNS_URL_SECRET,
    # set on Edgar's .env only; never commit a value.
    designs_url_secret: str = ""

    # KAN-330 "Describe it": Nano Banana label backgrounds. The key is read from
    # DAO_PROTOCOL_GEMINI_API_KEY, else the plain GEMINI_API_KEY in Edgar's .env.
    # Limits are per UTC day: per verified signer (Gary 2026-12-26: 20) and overall.
    gemini_api_key: str = ""
    designs_gen_daily_per_signer: int = 20
    designs_gen_daily_global: int = 300

    # GitHub repo for the review-queue cache files (DAO_PROTOCOL_GITHUB_REVIEW_QUEUE_REPO).
    # Defaults to treasury-cache in the TrueSightDAO org.
    github_review_queue_repo: str = "TrueSightDAO/treasury-cache"

    # GitHub repo + PAT for the public attestation ledger emit hook (A4).
    # DAO_PROTOCOL_GITHUB_LEDGER_REPO / DAO_PROTOCOL_GITHUB_LEDGER_PAT (box .env).
    # Falls back to github_pat when github_ledger_pat is empty.
    github_ledger_repo: str = "TrueSightDAO/verify_public_signatures"
    github_ledger_pat: str = ""

    # GAS webhook URL for review processing (DAO_PROTOCOL_GAS_REVIEW_WEBHOOK_URL).
    # Edgar calls GET <url>?exec=processApprovalRejections after a review event.
    gas_review_webhook_url: str = ""

    # Agroverse inventory-snapshot GAS (ASSET RECEIPT dispatch → refresh inventory JSON). GET
    # ?action=&token=. From DAO_PROTOCOL_AGROVERSE_INVENTORY_{GAS_WEBAPP_URL,PUBLISH_SECRET,GAS_ACTION}.
    agroverse_inventory_gas_webapp_url: str = ""
    agroverse_inventory_publish_secret: str = ""
    agroverse_inventory_gas_action: str = "recalculateAndPublishInventory"

    # Email-onboarding GAS mailer ([EMAIL REGISTERED] → sendEmailVerification). From
    # DAO_PROTOCOL_EMAIL_VERIFICATION_{GAS_WEBHOOK_URL,GAS_SECRET}.
    email_verification_gas_webhook_url: str = ""
    email_verification_gas_secret: str = ""

    # Bugsnag error tracking (DAO_PROTOCOL_BUGSNAG_API_KEY). Empty → SDK not loaded, no
    # middleware, zero overhead. `release_stage` defaults to `environment` above.
    bugsnag_api_key: str = ""

    # KAN-340: Etsy Open API v3 (AgroverseCacao shop). Keystring + shared secret come from
    # the Etsy developer portal; the OAuth token is stored in ``etsy_token_file`` (default
    # ``<repo>/config/etsy/etsy_token.json``, git-ignored, 0600) after the one-time consent.
    etsy_keystring: str = ""
    etsy_shared_secret: str = ""
    etsy_shop_id: str = "63068289"
    etsy_redirect_uri: str = "https://edgar.truesight.me/etsy/callback"
    etsy_token_file: str = ""

    # KAN-361: Instagram Graph API (Facebook-login flavour) for @agroverse.shop. The token is
    # a never-expiring System User token ("content-engine" in the Agroverse business
    # portfolio, app "Agroverse Content Engine"); also kept in Sophia's vault as
    # INSTAGRAM_FACEBOOK_PAGE_API. Never logged.
    instagram_token: str = ""
    instagram_user_id: str = "17841461769445287"  # @agroverse.shop (IG business account)
    instagram_catalog_id: str = "1714757439459452"  # "Agroverse Shop Products"
    instagram_graph_version: str = "v23.0"
    # Added as Collaborator on every post unless the caller opts out (KAN-361 goal).
    instagram_default_collaborators: str = "garyjob"
    # Other professional IG accounts whose public stats the daily metrics job also tracks
    # (business_discovery: views on Reels, likes, comments; no reach/saves/watch time).
    instagram_tracked_accounts: str = "garyjob"
    instagram_tracked_media_limit: int = 100
    # A local --video-file is staged here and handed to Meta as a video_url served by this
    # API (/instagram/staged/<token>.mp4). Meta's resumable upload rejects Reels longer than
    # about 30 s ("ProcessingFailedError", found 2026-12-29), so local files never use it.
    # Reels are also posted to the Agroverse Facebook Page (Page Reels API, Page token
    # fetched with the same System User token) unless --no-facebook.
    facebook_page_id: str = "134405056427787"
    instagram_staging_dir: str = "/var/tmp/truesight_ig_staging"
    instagram_public_base_url: str = "https://edgar.truesight.me"
    instagram_staging_ttl_s: int = 2 * 60 * 60

    # KAN-339: shipped email for non-Stripe sales (jobs/shipped_emails.py). The job does
    # nothing until ``shipped_email_since`` (YYYYMMDD) is set: only sales on or after it
    # are emailed, so a deploy can never mail the whole sales history.
    shipped_email_since: str = ""
    shipped_email_from: str = "Agroverse <admin+edgar@truesight.me>"

    # Peppered blind index for owner emails (POST /dao/my-trees-hash, KAN-236). MUST be the
    # same secret lineage-assets CI uses to build trees/<token>.json, else this endpoint
    # hands out tokens that match no cache file. Empty -> fail closed (503); never emit a
    # reversible unpeppered token. From DAO_PROTOCOL_OWNER_EMAIL_PEPPER.
    owner_email_pepper: str = ""

    # Watermark GPS reader (A1.1, POST /dao/read_watermark_gps). A READ-ONLY helper the
    # DApp calls before signing when EXIF + navigator.geolocation are both empty. Bounded
    # so a slow/failed read can never block a submission: the DApp treats any non-"ok"
    # response as "no coords" and proceeds. From
    # DAO_PROTOCOL_READ_WATERMARK_{TIMEOUT_S,MAX_BYTES}.
    read_watermark_timeout_s: float = 8.0
    read_watermark_max_bytes: int = 12_000_000

    # GAS webhook call tuning. A cold-started Apps Script call can exceed the historical
    # 30 s ceiling, so the timeout/attempts are env-overridable rather than hard-coded —
    # operators can widen them per GAS latency without a code change.
    # From DAO_PROTOCOL_WEBHOOK_{TIMEOUT_S,MAX_ATTEMPTS}.
    webhook_timeout_s: int = 45
    webhook_max_attempts: int = 4

    @model_validator(mode="after")
    def _resolve_google_sa_paths(self) -> "Settings":
        """Fill any unset service-account path by locating its filename on disk.

        Precedence per key: an explicit ``DAO_PROTOCOL_GOOGLE_SA_JSON*`` override
        (respected verbatim) → ``google_creds_dir`` → ``GOOGLE_CREDS_DIR`` env →
        built-in dirs (autopilot, then legacy Edgar box). This lets the same
        server boot on the Edgar box, the autopilot EC2, or the dao_protocol host
        without each one hardcoding a path that only exists somewhere else.
        """
        creds_dirs = [
            self.google_creds_dir,
            os.environ.get("GOOGLE_CREDS_DIR", ""),
            *_BUILTIN_CREDS_DIRS,
        ]
        for field, filename in _SA_FILENAMES.items():
            # An explicit, non-empty operator override is used as-is.
            if field in self.model_fields_set and getattr(self, field):
                continue
            setattr(self, field, _resolve_sa_path(filename, creds_dirs))
        return self

    @model_validator(mode="after")
    def _guard_sk_live_in_development(self) -> "Settings":
        """Safety backstop: refuse to boot in development mode with a live Stripe key."""
        if self.environment == "development" and self.stripe_secret_key.startswith("sk_live_"):
            raise ValueError(
                "REFUSED: environment=development but stripe_secret_key starts with sk_live_. "
                "Set DAO_PROTOCOL_STRIPE_SECRET_KEY to a test key (sk_test_...) or switch to "
                "environment=production."
            )
        return self


@lru_cache
def get_settings() -> Settings:
    """Cached settings singleton."""
    return Settings()
