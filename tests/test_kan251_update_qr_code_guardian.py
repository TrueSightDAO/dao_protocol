"""KAN-251: the canonical_label surface for tree guardian / buyer fields.

Two classes of bug this locks down:

1. FRONT-END OMISSION. The GAS parser has accepted ``Tree Guardian Name`` (col
   AD), ``Tree Guardian Email`` (col AJ) and ``Buyer Name`` (col AI) since #673,
   but neither ``modules/update_qr_code.py`` nor the catalog listed them. A field
   the server accepts but the client cannot name forces operators to hand-craft
   ``--attr`` payloads -- and a typo there is silently ignored by the GAS line
   parser rather than rejected.

2. CLIENT/SERVER DIVERGENCE. The client validates the guardian address at sign
   time so a malformed one fails here with Edgar's own message instead of making
   a round trip and coming back a 400. If the two ever disagree, this fails.
"""

from __future__ import annotations

import ast
import inspect
import json
from pathlib import Path

import pytest

from truesight_dao_client.modules import update_qr_code
from truesight_dao_client.validators import GUARDIAN_EMAIL_LABEL, guardian_email_format

_CATALOG_PATH = (
    Path(__file__).resolve().parent.parent
    / "truesight_dao_client"
    / "server"
    / "data"
    / "events_catalog.json"
)
_PLACEHOLDER = "-- No change --"


def _catalog_entry() -> dict:
    return json.loads(_CATALOG_PATH.read_text())["events"]["QR CODE UPDATE EVENT"]


def _module_labels() -> list[str]:
    """Read ``canonical_labels`` out of the module's own source, via the AST.

    Parsed rather than imported: ``build_event_cli`` returns a closure and does
    not expose the list, and scraping the text with ``str.index`` breaks the
    moment ``ruff format`` reflows the call (which it did). The AST survives
    reformatting.
    """
    tree = ast.parse(inspect.getsource(update_qr_code))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            for kw in node.keywords:
                if kw.arg == "canonical_labels" and isinstance(kw.value, ast.List):
                    return [
                        elt.value
                        for elt in kw.value.elts
                        if isinstance(elt, ast.Constant)
                    ]
    raise AssertionError("canonical_labels=[...] not found in update_qr_code")


# --------------------------------------------------------------------------
# catalog
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "label",
    ["Tree Guardian Name", "Tree Guardian Email", "Buyer Name"],
)
def test_kans251_labels_are_catalogued(label):
    assert label in _catalog_entry()["canonical_labels"]


def test_guardian_email_label_constant_matches_the_catalog():
    # One spelling across sheet header, GAS parse line, client and catalog.
    assert GUARDIAN_EMAIL_LABEL in _catalog_entry()["canonical_labels"]


def test_catalog_still_requires_only_qr_code():
    assert _catalog_entry()["required_fields"] == ["QR Code"]


def test_catalog_still_validates_as_json():
    assert isinstance(json.loads(_CATALOG_PATH.read_text())["version"], int)


# --------------------------------------------------------------------------
# client module
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "label",
    ["Tree Guardian Name", "Tree Guardian Email", "Buyer Name"],
)
def test_client_declares_the_new_labels(label):
    assert label in _module_labels()


def test_client_and_catalog_label_lists_agree():
    """Drift guard -- the failure modes are omission and divergence."""
    assert _module_labels() == _catalog_entry()["canonical_labels"]


# --------------------------------------------------------------------------
# client-side format validation
# --------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["", "   ", None, _PLACEHOLDER])
def test_placeholder_and_blank_are_not_validated(value):
    """These mean 'leave the stored address alone'; they are not addresses."""
    update_qr_code._guardian_email_or_placeholder(value)


@pytest.mark.parametrize(
    "value", ["not-an-email", "no-tld@example", "embedded space@example.com"]
)
def test_malformed_guardian_email_is_rejected_with_edgar_message(value):
    with pytest.raises(ValueError) as exc:
        update_qr_code._guardian_email_or_placeholder(value)
    # Same function Edgar calls, so the operator sees one message, not two.
    with pytest.raises(ValueError) as expected:
        guardian_email_format(value)
    assert str(exc.value) == str(expected.value)


def test_valid_guardian_email_passes():
    update_qr_code._guardian_email_or_placeholder("guardian@example.com")


def test_only_guardian_email_is_format_checked_client_side():
    """The KAN-239 ownership gate must stay server-side.

    It needs the verified signer identity and the live registry; a CLI has
    neither, so wiring it here would let it be quietly faked.
    """
    src = inspect.getsource(update_qr_code)
    assert "qr_update_ownership_gate" not in src
    assert "Tree Guardian Email" in src  # format check IS present
