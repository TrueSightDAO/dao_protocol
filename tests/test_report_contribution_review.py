"""Unit tests for the [CONTRIBUTION REVIEW EVENT] CLI (module + payload shape)."""

from __future__ import annotations

import pytest

from truesight_dao_client import edgar_client
from truesight_dao_client.modules import report_contribution_review as rcr


def _attrs(**kw):
    base = {
        "action": "Approve",
        "scoring_hash_key": "abc123",
        "tdgs_issued": "12",
        "contributor_name": "Gary Teh",
    }
    base.update(kw)
    return rcr.build_attributes(**base)


def test_approve_builds_canonical_attribute_order():
    attrs = _attrs()
    assert attrs == [
        ("Action", "Approve"),
        ("Scoring Hash Key", "abc123"),
        ("TDGs Issued", "12.00"),
        ("Contributor Name", "Gary Teh"),
    ]


def test_approve_formats_amount_to_two_decimals():
    assert ("TDGs Issued", "3.50") in _attrs(tdgs_issued="3.5")


def test_action_is_case_insensitive_and_normalised():
    assert _attrs(action="approve")[0] == ("Action", "Approve")


@pytest.mark.parametrize(
    "kwargs,needle",
    [
        ({"action": "Approve", "tdgs_issued": None}, "tdgs_issued"),
        ({"action": "Approve", "tdgs_issued": "0"}, "positive"),
        ({"action": "Approve", "tdgs_issued": "-5"}, "positive"),
        ({"action": "Approve", "tdgs_issued": "lots"}, "numeric"),
        ({"action": "Approve", "contributor_name": None}, "contributor_name"),
        ({"action": "Approve", "contributor_name": "   "}, "contributor_name"),
        ({"action": "Reject", "rejection_reason": None}, "rejection_reason"),
        ({"action": "Skip", "scoring_hash_key": "  "}, "scoring_hash_key"),
        ({"action": "Maybe"}, "Invalid action"),
    ],
)
def test_invalid_events_are_rejected_locally(kwargs, needle):
    with pytest.raises(ValueError, match=needle):
        _attrs(**kwargs)


def test_reject_carries_one_line_reason():
    attrs = _attrs(action="Reject", rejection_reason="duplicate of 7085")
    assert ("Rejection Reason", "duplicate of 7085") in attrs
    assert not any(lbl == "TDGs Issued" for lbl, _ in attrs)


def test_skip_carries_no_extra_fields():
    assert _attrs(action="Skip") == [
        ("Action", "Skip"),
        ("Scoring Hash Key", "abc123"),
    ]


def _client() -> edgar_client.EdgarClient:
    pub, priv = edgar_client.generate_keypair()
    return edgar_client.EdgarClient(
        email="sophia@truesight.me", public_key_b64=pub, private_key_b64=priv
    )


def test_signed_text_matches_edgar_intake_contract():
    """The signed payload must look like what /dao/submit_contribution_review parses."""
    payload, request_txn_id, share_text = _client().sign(rcr.EVENT_NAME, _attrs())

    assert payload.startswith("[CONTRIBUTION REVIEW EVENT]\n")
    assert "- Action: Approve" in payload
    assert "- Scoring Hash Key: abc123" in payload
    assert "- TDGs Issued: 12.00" in payload
    assert "- Contributor Name: Gary Teh" in payload
    assert payload.endswith("\n--------")
    assert "My Digital Signature: " in share_text
    assert f"Request Transaction ID: {request_txn_id}" in share_text


def test_dry_run_prints_signed_text_and_posts_nothing(monkeypatch, capsys):
    client = _client()
    monkeypatch.setattr(
        edgar_client.EdgarClient, "from_env", classmethod(lambda cls, *a, **k: client)
    )
    monkeypatch.setattr(client.session, "post", _boom)

    assert (
        rcr.main(
            [
                "Approve",
                "--scoring-hash-key",
                "abc123",
                "--tdgs-issued",
                "12",
                "--contributor-name",
                "Gary Teh",
                "--dry-run",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "[CONTRIBUTION REVIEW EVENT]" in out
    assert "Request Transaction ID:" in out


def test_invalid_args_exit_2_without_submitting(monkeypatch, capsys):
    client = _client()
    monkeypatch.setattr(
        edgar_client.EdgarClient, "from_env", classmethod(lambda cls, *a, **k: client)
    )
    monkeypatch.setattr(client.session, "post", _boom)

    assert (
        rcr.main(["Approve", "--scoring-hash-key", "abc123", "--tdgs-issued", "12"])
        == 2
    )
    assert "contributor_name" in capsys.readouterr().err


def _boom(*a, **k):  # pragma: no cover - fails the test if a POST happens
    raise AssertionError("network POST is not expected")
