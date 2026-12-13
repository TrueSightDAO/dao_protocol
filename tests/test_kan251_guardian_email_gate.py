"""KAN-251: [QR CODE UPDATE EVENT] Tree Guardian Email validation + ownership gate.

Two layers under test, both new in this change:

1. ``validators.guardian_email_format`` -- rejects a malformed address before it
   reaches Edgar. Deliberately harsher than the GAS parser, which silently drops
   a bad value: a guardian address that LOOKS populated but is unusable breaks
   every future guardian notification, and only surfaces months later at
   certificate-send time.

2. ``validators.qr_update_ownership_gate`` -- KAN-239 ownership. The comparison
   is signer-vs-Owner-Email (col L), never signer-vs-current-guardian. A guardian
   is routinely a DIFFERENT person from the owner (a parent buys, a child is
   guardian), so gating on the current guardian would let whoever already holds
   that address keep it forever and would lock the owner out of correcting their
   own record.
"""

from __future__ import annotations

import pytest

from truesight_dao_client import validators

# --------------------------------------------------------------------------
# layer 1: format
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        "guardian@example.com",
        "first.last+tag@sub.example.co.uk",
        "a@b.co",
        "  padded@example.com  ",  # surrounding whitespace is tolerated
    ],
)
def test_guardian_email_format_accepts(value):
    validators.guardian_email_format(value)


@pytest.mark.parametrize(
    "value",
    [
        "not-an-email",
        "no-at-sign.example.com",
        "no-tld@example",
        "embedded space@example.com",
        "two@@example.com",
        "@example.com",
        "trailing@",
        "guardian@example.com\r\nBcc: evil@example.com",  # header injection
    ],
)
def test_guardian_email_format_rejects(value):
    with pytest.raises(ValueError):
        validators.guardian_email_format(value)


def test_guardian_email_format_rejects_empty_and_overlong():
    for value in ("", "   ", None):
        with pytest.raises(ValueError, match="cannot be empty"):
            validators.guardian_email_format(value)
    with pytest.raises(ValueError, match="implausibly long"):
        validators.guardian_email_format("a" * 250 + "@example.com")


def test_label_constant_matches_the_sheet_header():
    # The sheet header, the GAS parse line and this constant must agree; a
    # drifting label silently stops the gate from ever firing.
    assert validators.GUARDIAN_EMAIL_LABEL == "Tree Guardian Email"


def test_both_guardian_controls_are_owner_gated():
    # KAN-239 covers the NAME too. Gating only the email left the companion
    # field writable by any signer -- see the name-only test below.
    assert validators._OWNER_GATED_UPDATE_CONTROLS == (
        "Tree Guardian Email",
        "Tree Guardian Name",
    )


# --------------------------------------------------------------------------
# layer 2: ownership gate
# --------------------------------------------------------------------------

OWNER = "parent@example.com"
GUARDIAN = "child@example.com"
QR = "2024OSCAR_20260121_12"


def _record(**overrides):
    rec = {
        "qr_code": QR,
        "Owner Email": OWNER,
        "Tree Guardian Email": GUARDIAN,
    }
    rec.update(overrides)
    return rec


@pytest.fixture
def registry(monkeypatch):
    """Install a fake registry lookup. Returns a setter."""

    def _install(record):
        validators._fetch_qr_registry.cache_clear()
        monkeypatch.setattr(validators, "_fetch_qr_registry", lambda code: record)

    return _install


def test_owner_may_set_guardian_email(registry):
    registry(_record())
    validators.qr_update_ownership_gate(
        {"QR Code": QR, "Tree Guardian Email": GUARDIAN}, OWNER
    )


def test_owner_email_comparison_is_case_and_whitespace_insensitive(registry):
    registry(_record(**{"Owner Email": "  Parent@Example.COM  "}))
    validators.qr_update_ownership_gate(
        {"QR Code": QR, "Tree Guardian Email": GUARDIAN}, "parent@example.com"
    )


def test_stranger_may_not_set_guardian_email(registry):
    registry(_record())
    with pytest.raises(ValueError, match="restricted to the QR code owner"):
        validators.qr_update_ownership_gate(
            {"QR Code": QR, "Tree Guardian Email": "attacker@example.com"},
            "attacker@example.com",
        )


def test_current_guardian_is_not_authorised(registry):
    """The pairing test: guardian != owner, and the guardian must NOT pass.

    This is the whole point of gating on col L. If this ever starts passing,
    the gate has been rewritten to compare against the current guardian value.
    """
    registry(_record())
    with pytest.raises(ValueError, match="restricted to the QR code owner"):
        validators.qr_update_ownership_gate(
            {"QR Code": QR, "Tree Guardian Email": "newchild@example.com"}, GUARDIAN
        )


def test_unspecified_guardian_email_is_not_gated(registry):
    """Apart from guardian email, other QR updates stay as permissive as before."""
    registry(_record())
    for fields in (
        {"QR Code": QR},
        {"QR Code": QR, "Tree Guardian Email": ""},
        {"QR Code": QR, "Tree Guardian Email": "   "},
        {"QR Code": QR, "Buyer Name": "Someone"},  # not an owner-gated control
    ):
        validators.qr_update_ownership_gate(fields, "anyone@example.com")


# --------------------------------------------------------------------------
# KAN-239: Tree Guardian NAME is owner-gated too
# --------------------------------------------------------------------------
GUARDIAN_NAME = "Green Gulch Farm Zen Center"


def test_name_only_update_is_gated_without_the_email_label(registry):
    """THE HOLE: an event carrying ONLY the name must still be gated.

    Before the fix this produced an empty `gated` list, so the gate returned
    before comparing signer to owner -- any holder of an active key could
    rename any tree. This is the regression test for that bypass.
    """
    registry(_record())
    with pytest.raises(ValueError, match="restricted to the QR code owner"):
        validators.qr_update_ownership_gate(
            {"QR Code": QR, "Tree Guardian Name": GUARDIAN_NAME},
            "attacker@example.com",
        )


def test_owner_may_set_guardian_name(registry):
    registry(_record())
    validators.qr_update_ownership_gate(
        {"QR Code": QR, "Tree Guardian Name": GUARDIAN_NAME}, OWNER
    )


def test_stranger_may_not_set_guardian_name(registry):
    registry(_record())
    with pytest.raises(ValueError, match="restricted to the QR code owner"):
        validators.qr_update_ownership_gate(
            {"QR Code": QR, "Tree Guardian Name": GUARDIAN_NAME},
            "attacker@example.com",
        )


def test_guardian_may_not_rename_the_tree(registry):
    """The guardian is NOT authorised: gating is signer-vs-col-L owner only.

    Gating on the current guardian value would let whoever holds it keep it
    forever and lock the owner out of correcting their own record.
    """
    registry(_record())
    with pytest.raises(ValueError, match="restricted to the QR code owner"):
        validators.qr_update_ownership_gate(
            {"QR Code": QR, "Tree Guardian Name": "Renamed By Guardian"}, GUARDIAN
        )


def test_placeholder_guardian_name_is_not_gated(registry):
    """A "--"-prefixed name is the client's "leave it alone" convention."""
    registry(_record())
    for placeholder in ("-- No change --", "--" + " no change " + "--"):
        validators.qr_update_ownership_gate(
            {"QR Code": QR, "Tree Guardian Name": placeholder},
            "anyone@example.com",
        )


def test_blank_guardian_name_is_not_gated(registry):
    registry(_record())
    for blank in ("", "   ", None):
        validators.qr_update_ownership_gate(
            {"QR Code": QR, "Tree Guardian Name": blank}, "anyone@example.com"
        )


def test_both_labels_gated_together(registry):
    """Name and email supplied together are reported together."""
    registry(_record())
    with pytest.raises(ValueError) as exc:
        validators.qr_update_ownership_gate(
            {
                "QR Code": QR,
                "Tree Guardian Email": "x@example.com",
                "Tree Guardian Name": GUARDIAN_NAME,
            },
            "attacker@example.com",
        )
    msg = str(exc.value)
    assert "Tree Guardian Email" in msg and "Tree Guardian Name" in msg


def test_unsigned_submission_is_rejected(registry):
    registry(_record())
    for submitter in (None, "", "   "):
        with pytest.raises(ValueError, match="requires a signed submission"):
            validators.qr_update_ownership_gate(
                {"QR Code": QR, "Tree Guardian Email": GUARDIAN}, submitter
            )


def test_missing_qr_code_is_rejected(registry):
    registry(_record())
    with pytest.raises(ValueError, match="QR Code is required"):
        validators.qr_update_ownership_gate({"Tree Guardian Email": GUARDIAN}, OWNER)


def test_record_without_owner_email_is_rejected(registry):
    registry(_record(**{"Owner Email": ""}))
    with pytest.raises(ValueError, match="no Owner Email recorded"):
        validators.qr_update_ownership_gate(
            {"QR Code": QR, "Tree Guardian Email": GUARDIAN}, OWNER
        )


def test_registry_outage_fails_open(registry):
    """A transient edgar outage must not become a hard reject of valid work.

    Matches qr_code_registered: the registry layer fails open, GAS is the strict
    gate. Inverting this would block owners from their own records whenever
    edgar blipped.
    """
    registry({})
    validators.qr_update_ownership_gate(
        {"QR Code": QR, "Tree Guardian Email": GUARDIAN}, "anyone@example.com"
    )


def test_registry_error_body_is_not_an_ownership_verdict(registry):
    """'I could not read this QR code' is not 'you do not own it'."""
    registry({"error": "not found", "qr_code": QR})
    validators.qr_update_ownership_gate(
        {"QR Code": QR, "Tree Guardian Email": GUARDIAN}, "anyone@example.com"
    )


def test_guardian_email_is_never_derived_from_owner_email(registry):
    """AJ and col L hold DIFFERENT people. No implicit copy in either direction."""
    registry(_record(**{"Tree Guardian Email": ""}))
    # An unguarded update must not backfill AJ from the owner.
    validators.qr_update_ownership_gate({"QR Code": QR}, OWNER)
    # And clearing it must not be read as "set it to the owner".
    validators.qr_update_ownership_gate(
        {"QR Code": QR, "Tree Guardian Email": ""}, "someone-else@example.com"
    )
