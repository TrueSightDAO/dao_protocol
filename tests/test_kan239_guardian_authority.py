"""KAN-239: the TWO-TIER authority model for guardian names.

Gary specified (2026-12-13):

    "sentinels and governors can go ahead insert as well as update the guardian
    name too. It is just that owners sending signed request is more restrictive
    since they don't have as much rights on the platform. They can send signed
    request before the guardian names are assigned to the trees they own, once
    assigned they cannot update the guardian names"

    +----------------+------------------+-------------------+
    | signer         | insert (unnamed) | update (named)    |
    +----------------+------------------+-------------------+
    | Governor       | yes              | yes               |
    | Sentinel       | yes              | yes               |
    | Tree owner     | yes              | NO                |
    | anyone else    | NO               | NO                |
    +----------------+------------------+-------------------+

This file covers the authority tiers. The format layer and the basic
single-tier ownership gate live in ``test_kan251_guardian_email_gate.py``.
"""

from __future__ import annotations

import inspect

import pytest

from truesight_dao_client import validators

QR = "2024OSCAR_20260121_12"
OWNER = "parent@example.com"
GUARDIAN = "grandparent@example.com"


def _record(**over) -> dict:
    """A healthy registry record; override any field under test."""
    rec = {
        "Owner Email": OWNER,
        "Tree Guardian Name": "",
        "Tree Guardian Email": GUARDIAN,
    }
    rec.update(over)
    return rec


@pytest.fixture
def registry(monkeypatch):
    """Install a fake registry lookup. Returns a setter."""

    def _install(record):
        validators._fetch_qr_registry.cache_clear()
        monkeypatch.setattr(validators, "_fetch_qr_registry", lambda code: record)

    return _install


# ---------------------------------------------------------------------------
# owner: insert only
# ---------------------------------------------------------------------------


def test_owner_may_insert_guardian_name_while_tree_is_unnamed(registry):
    registry(_record(**{"Tree Guardian Name": ""}))
    validators.qr_update_ownership_gate(
        {"QR Code": QR, "Tree Guardian Name": "Kid"}, OWNER
    )


def test_owner_may_not_update_an_already_named_tree(registry):
    """The rule Gary specified: once assigned, an owner cannot change it."""
    registry(_record(**{"Tree Guardian Name": "Older Sibling"}))
    with pytest.raises(ValueError, match="already dedicated"):
        validators.qr_update_ownership_gate(
            {"QR Code": QR, "Tree Guardian Name": "Kid"}, OWNER
        )


def test_owner_rejection_names_the_existing_guardian(registry):
    """The error must say WHAT it is dedicated to, so the UI can explain it."""
    registry(_record(**{"Tree Guardian Name": "Older Sibling"}))
    with pytest.raises(ValueError) as excinfo:
        validators.qr_update_ownership_gate(
            {"QR Code": QR, "Tree Guardian Name": "Kid"}, OWNER
        )
    assert "Older Sibling" in str(excinfo.value)
    assert "governor" in str(excinfo.value)


def test_owner_insert_is_case_and_whitespace_tolerant(registry):
    registry(_record(**{"Owner Email": "  Parent@Example.COM  "}))
    validators.qr_update_ownership_gate(
        {"QR Code": QR, "Tree Guardian Name": "Kid"}, "parent@example.com"
    )


# ---------------------------------------------------------------------------
# governor / sentinel: insert AND update
# ---------------------------------------------------------------------------


def test_governor_may_update_an_already_named_tree(registry):
    registry(_record(**{"Tree Guardian Name": "Older Sibling"}))
    validators.qr_update_ownership_gate(
        {"QR Code": QR, "Tree Guardian Name": "Kid"}, OWNER, is_governor=True
    )


def test_sentinel_may_update_an_already_named_tree(registry):
    registry(_record(**{"Tree Guardian Name": "Older Sibling"}))
    validators.qr_update_ownership_gate(
        {"QR Code": QR, "Tree Guardian Name": "Kid"}, OWNER, is_sentinel=True
    )


def test_governor_may_insert_on_an_unnamed_tree(registry):
    registry(_record(**{"Tree Guardian Name": ""}))
    validators.qr_update_ownership_gate(
        {"QR Code": QR, "Tree Guardian Name": "Kid"}, OWNER, is_governor=True
    )


def test_governor_may_name_a_tree_that_has_no_owner_recorded(registry):
    """Governors carry platform-wide authority, so the empty-col-L block that
    stops an owner does not stop them."""
    registry(_record(**{"Owner Email": "", "Tree Guardian Name": ""}))
    validators.qr_update_ownership_gate(
        {"QR Code": QR, "Tree Guardian Name": "Kid"}, "", is_governor=True
    )


def test_sentinel_may_name_a_tree_that_has_no_owner_recorded(registry):
    registry(_record(**{"Owner Email": "", "Tree Guardian Name": ""}))
    validators.qr_update_ownership_gate(
        {"QR Code": QR, "Tree Guardian Name": "Kid"}, "", is_sentinel=True
    )


def test_governor_may_override_a_name_only_submission(registry):
    """The original hole was an EMPTY gated list, which returned before any
    check ran. A name-only event from a governor must still be recognised."""
    registry(_record(**{"Tree Guardian Name": "Older Sibling"}))
    validators.qr_update_ownership_gate(
        {"QR Code": QR, "Tree Guardian Name": "Kid"},
        "someone-else@example.com",
        is_governor=True,
    )


# ---------------------------------------------------------------------------
# everyone else: blocked
# ---------------------------------------------------------------------------


def test_non_owner_without_authority_is_blocked(registry):
    registry(_record(**{"Tree Guardian Name": ""}))
    with pytest.raises(ValueError, match="restricted to the QR code owner"):
        validators.qr_update_ownership_gate(
            {"QR Code": QR, "Tree Guardian Name": "Kid"}, "stranger@example.com"
        )


def test_owner_is_blocked_when_no_owner_email_is_recorded(registry):
    registry(_record(**{"Owner Email": "", "Tree Guardian Name": ""}))
    with pytest.raises(ValueError, match="no Owner Email recorded"):
        validators.qr_update_ownership_gate(
            {"QR Code": QR, "Tree Guardian Name": "Kid"}, OWNER
        )


# ---------------------------------------------------------------------------
# ordering + placeholder edge cases
# ---------------------------------------------------------------------------


def test_registry_outage_fails_open_before_the_insert_once_check(registry):
    """Pins the ORDERING: an outage returns {} from _fetch_qr_registry, which
    must not be read as 'unnamed' (that would let an owner overwrite a
    dedicated tree during an Edgar blip) nor become a hard reject."""
    registry({})
    validators.qr_update_ownership_gate(
        {"QR Code": QR, "Tree Guardian Name": "Kid"}, OWNER
    )


def test_placeholder_name_never_triggers_the_insert_once_rule(registry):
    """'--' means leave the stored value alone: not a gated write at all."""
    registry(_record(**{"Tree Guardian Name": "Older Sibling"}))
    validators.qr_update_ownership_gate(
        {"QR Code": QR, "Tree Guardian Name": "-- no change --"}, OWNER
    )


def test_blank_name_never_triggers_the_insert_once_rule(registry):
    registry(_record(**{"Tree Guardian Name": "Older Sibling"}))
    validators.qr_update_ownership_gate(
        {"QR Code": QR, "Tree Guardian Name": "  "}, OWNER
    )


def test_email_only_update_is_unaffected_by_the_name_rule(registry):
    """Changing only the guardian EMAIL is not a naming act, so neither an
    unnamed nor a named tree should block it."""
    registry(_record(**{"Tree Guardian Name": "Older Sibling"}))
    validators.qr_update_ownership_gate(
        {"QR Code": QR, "Tree Guardian Email": GUARDIAN}, OWNER
    )


def test_authority_defaults_to_false_and_is_keyword_only():
    """Backwards compatibility: a caller that has not been taught about tiers
    keeps the old strict rule, and the new params cannot be passed
    positionally by accident."""
    params = inspect.signature(validators.qr_update_ownership_gate).parameters
    assert params["is_governor"].default is False
    assert params["is_sentinel"].default is False
    assert params["is_governor"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["is_sentinel"].kind is inspect.Parameter.KEYWORD_ONLY
