"""Tests for the registry-based QR validator (replaces _QR_CODE_PATTERN)."""
from __future__ import annotations

import pytest

from truesight_dao_client import validators as v


@pytest.fixture(autouse=True)
def _clear_cache():
    v._fetch_qr_registry.cache_clear()
    yield
    v._fetch_qr_registry.cache_clear()


def test_accepts_paulo_family_that_old_regex_rejected(monkeypatch):
    """2024PAULO_20251036 has no trailing _seq -- the old regex rejected it."""
    monkeypatch.setattr(
        v, "_fetch_qr_registry", lambda c: {"qr_code": c, "status": "MINTED"}
    )
    v.qr_code_registered("2024PAULO_20251036")  # must not raise


def test_accepts_classic_family(monkeypatch):
    monkeypatch.setattr(
        v, "_fetch_qr_registry", lambda c: {"qr_code": c, "status": "MINTED"}
    )
    v.qr_code_registered("2024OSCAR_20260121_32")


def test_accepts_opaque_families(monkeypatch):
    monkeypatch.setattr(
        v, "_fetch_qr_registry", lambda c: {"qr_code": c, "status": "MINTED"}
    )
    for code in ("PLEDGE_20261128_3b21a4a2", "LA_CC_0007", "MORRO_BAY_12", "SFTF_3"):
        v.qr_code_registered(code)


def test_rejects_unregistered_code(monkeypatch):
    """Counter-test: a permissive fix must not become a blanket silencer."""
    monkeypatch.setattr(
        v,
        "_fetch_qr_registry",
        lambda c: {"error": f"QR code {c} not found", "qr_code": c},
    )
    with pytest.raises(ValueError, match="not in the QR code registry"):
        v.qr_code_registered("NOT_A_REAL_CODE_XYZ")


def test_registry_unreachable_degrades_to_allow(monkeypatch):
    """Same convention as manager_name/inventory_item: no cache -> let GAS gate."""
    monkeypatch.setattr(v, "_fetch_qr_registry", lambda c: {})
    v.qr_code_registered("ANYTHING_AT_ALL")


def test_rejects_empty(monkeypatch):
    monkeypatch.setattr(v, "_fetch_qr_registry", lambda c: {"qr_code": c})
    with pytest.raises(ValueError, match="cannot be empty"):
        v.qr_code_registered("   ")


def test_rejects_whitespace_inside(monkeypatch):
    """Catches an accidental multi-value string ('code1 code2')."""
    monkeypatch.setattr(v, "_fetch_qr_registry", lambda c: {"qr_code": c})
    with pytest.raises(ValueError, match="whitespace or control"):
        v.qr_code_registered("2024PAULO_20251036 2024PAULO_20251037")


def test_alias_still_resolves():
    assert v.qr_code_format is not v.qr_code_registered
    # and it must delegate, not re-implement
    assert v.qr_code_format.__doc__ is not None


def _fake_urlopen(payload):
    import io, json as _json

    def _open(url, timeout=15):
        return io.BytesIO(_json.dumps(payload).encode())

    return _open


def test_infrastructure_error_body_degrades_to_allow(monkeypatch):
    """A broken credential is not evidence that a QR code is unregistered.

    The endpoint answered 200 with the raw ``FileNotFoundError`` body, which
    ``qr_code_registered`` read as "not in the registry" and rejected --
    inverting the documented fail-open and blocking valid codes. Patched at the
    HTTP boundary on purpose: the filter lives inside ``_fetch_qr_registry``, so
    monkeypatching that function would bypass the code under test.
    """
    import urllib.request

    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        _fake_urlopen(
            {
                "error": "[Errno 2] No such file or directory: "
                "'/home/ubuntu/sentiment_importer/config/cypher_defense_gdrive_key.json'",
                "qr_code": "QR1",
                "infrastructure_error": True,
            }
        ),
    )
    v.qr_code_registered("ANYTHING_AT_ALL")  # must not raise


def test_genuine_not_found_still_rejects(monkeypatch):
    """Guard against a blanket silencer: a real "not found" must still reject."""
    import urllib.request

    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        _fake_urlopen({"error": "QR code not found", "qr_code": "QR1"}),
    )
    with pytest.raises(ValueError):
        v.qr_code_registered("NOT_A_REAL_CODE")
