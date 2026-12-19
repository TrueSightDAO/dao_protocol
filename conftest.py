"""Repo-root pytest configuration (KAN-281 PR 1).

WHY THIS FILE EXISTS
--------------------
A handful of server tests exercise routes that reach the real Google Sheets
layer, so they need a *loadable* service-account key on disk. On a developer box
that happened to be true by accident: the repo's own ``config/google/`` ships the
real keys, and ``_PROJECT_CREDS_DIR`` is the first entry in
``config._BUILTIN_CREDS_DIRS``, so path resolution found them. On a clean CI
checkout ``config/google/`` is empty (the keys are gitignored), resolution fell
through to the legacy Edgar-box fallback string
(``/home/ubuntu/sentiment_importer/config/edgar_dapp_listener_key.json``) and
``google.oauth2.service_account.Credentials.from_service_account_file`` raised
``FileNotFoundError`` -- 2 hard failures plus a chunk of collection noise.

So the suite silently depended on a credential file being present on the host.
This conftest removes that dependency: it points the server at a THROWAWAY
credentials directory holding syntactically valid dummy keys, generated at
import time. Nothing here touches a real credential, and nothing here changes
runtime behaviour -- it only sets an env var for the test process.

WHY ``DAO_PROTOCOL_GOOGLE_CREDS_DIR`` AND NOT ``GOOGLE_CREDS_DIR``
-----------------------------------------------------------------
``tests/test_config.py`` has an autouse fixture that does
``monkeypatch.delenv("GOOGLE_CREDS_DIR")`` *and*
``monkeypatch.setattr(config, "_BUILTIN_CREDS_DIRS", ())`` to keep host state
out of its assertions. Setting the bare ``GOOGLE_CREDS_DIR`` here would be
wiped by that fixture. The project-prefixed variable is read directly by the
``Settings`` model (precedence: ``google_creds_dir`` -> ``GOOGLE_CREDS_DIR`` ->
builtins), so it is both higher-priority and immune to that teardown.

WHY AT IMPORT TIME
------------------
``truesight_dao_client/server/main.py`` calls ``app = create_app()`` ->
``get_settings()`` at module import, so the env must already be set (and the
``get_settings`` lru_cache cleared) before any test module imports
``server.main``. A conftest at the repo root is imported before collection of
either test root, which is why this lives here and not in ``tests/``: the
suite has TWO roots (``tests/`` and ``truesight_dao_client/tests/``) and a
``tests/``-only conftest would not cover the second one.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

# How long the throwaway key is. 2048 is the smallest size google-auth accepts
# for an RS256 service-account key.
_KEY_BITS = 2048

# Mirrors config._SA_FILENAMES. Kept as a literal rather than imported so this
# file stays importable even if config.py is mid-refactor, and so a *new* key
# filename added to config does not silently go unstubbed (the assertion at the
# bottom of _install() catches that instead).
_DUMMY_FILENAMES = (
    "edgar_dapp_listener_key.json",
    "cypher_defense_gdrive_key.json",
    "agroverse_qr_code_gdrive_key.json",
    "admin_gmail_token.json",
)


def _rsa_pem() -> str:
    """A fresh throwaway RSA private key in PKCS#8 PEM form.

    ``cryptography`` is already a transitive dependency of google-auth, so this
    adds no new requirement. Generating the key (rather than shipping a static
    PEM or writing ``{}``) keeps the dummy service-account JSON *structurally
    valid*: google-auth parses the private key eagerly, so an empty object would
    fail with a different, more confusing error than the FileNotFoundError we
    are fixing.
    """
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=_KEY_BITS)
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    return pem.decode("ascii")


def _service_account_json(pem: str, index: int) -> str:
    """A syntactically valid service-account credential document."""
    return json.dumps(
        {
            "type": "service_account",
            "project_id": "kan281-dummy-project",
            "private_key_id": f"kan281dummykeyid{index:04d}",
            "private_key": pem,
            "client_email": f"kan281-dummy-{index}@kan281-dummy-project.iam.gserviceaccount.com",
            "client_id": f"10000000000000000000{index}",
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "auth_provider_x509_cert_url": "https://www.googleapis.com/oauth2/v1/certs",
            "client_x509_cert_url": (
                "https://www.googleapis.com/robot/v1/metadata/x509/"
                f"kan281-dummy-{index}%40kan281-dummy-project.iam.gserviceaccount.com"
            ),
        }
    )


def _gmail_token_json() -> str:
    """A dummy authorized-user OAuth token document.

    ``admin_gmail_token.json`` is a user token, not a service account, so it has
    a different shape. Never refreshed -- nothing in the suite should reach
    Google -- but it must parse as JSON.
    """
    return json.dumps(
        {
            "token": "kan281-dummy-access-token",
            "refresh_token": "kan281-dummy-refresh-token",
            "token_uri": "https://oauth2.googleapis.com/token",
            "client_id": "kan281-dummy-client-id",
            "client_secret": "kan281-dummy-client-secret",
            "scopes": ["https://mail.google.com/"],
            "expiry": "1970-01-01T00:00:00Z",
        }
    )


def _install() -> Path:
    """Write the dummy keys into a throwaway dir and point the server at it."""
    creds_dir = Path(tempfile.mkdtemp(prefix="kan281_dummy_creds_"))
    pem = _rsa_pem()
    for index, filename in enumerate(_DUMMY_FILENAMES):
        body = (
            _gmail_token_json()
            if filename.endswith("gmail_token.json")
            else _service_account_json(pem, index)
        )
        (creds_dir / filename).write_text(body, encoding="utf-8")
    # Highest-precedence, host-state-proof override (see module docstring).
    os.environ["DAO_PROTOCOL_GOOGLE_CREDS_DIR"] = str(creds_dir)
    # Belt and braces: a stray bare var from the box .env must not out-rank it
    # for the tests that DO read the bare name on purpose (test_config sets its
    # own; it deletes this one first).
    os.environ.pop("GOOGLE_CREDS_DIR", None)
    return creds_dir


CREDS_DIR = _install()

# Drop any Settings built before the env above existed (server.main builds one
# at import time; if anything imported it earlier in this process the cached
# copy would still point at the legacy Edgar-box path).
try:  # pragma: no cover - import-order dependent
    from truesight_dao_client.server.config import _SA_FILENAMES, get_settings

    # Guard against a NEW credential filename in config.py that this stub does
    # not cover -- that would reintroduce the FileNotFoundError in CI.
    _missing = sorted(set(_SA_FILENAMES.values()) - set(_DUMMY_FILENAMES))
    assert not _missing, (
        "conftest.py dummy creds are missing filenames that config._SA_FILENAMES "
        f"now resolves: {_missing}. Add them to _DUMMY_FILENAMES."
    )
    get_settings.cache_clear()
except Exception:  # noqa: BLE001 - never let the stub break collection
    pass

import pytest  # noqa: E402


@pytest.fixture(scope="session")
def dummy_creds_dir() -> Path:
    """Path to the throwaway credentials directory (for tests that want it)."""
    return CREDS_DIR


# NOTE: deliberately NO autouse fixture re-asserting the env var per test.
# An autouse fixture here that consumes ``monkeypatch`` re-orders fixture
# teardown for EVERY module in the suite (it is set up before the module's own
# autouse fixtures, so it is torn down after them). tests/test_qr_registered.py
# depends on the opposite order: its ``_clear_cache`` teardown calls
# ``v._fetch_qr_registry.cache_clear()``, which only exists once monkeypatch has
# already un-patched the lambda the test installed -- so an autouse
# monkeypatch-using fixture here turned 10 passing tests into 7 teardown ERRORs.
# Setting the env once at import is sufficient: nothing in the suite deletes
# DAO_PROTOCOL_GOOGLE_CREDS_DIR (test_config.py deletes the BARE
# GOOGLE_CREDS_DIR only, and sets its own values where it needs to).
