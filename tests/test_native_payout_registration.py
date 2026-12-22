"""[PAYOUT REGISTRATION] native port -- parse() + the privacy-guard invariants.

KAN-286. GAS source: tokenomics google_app_scripts/
1MnAsIQAxcSfZO_hALOtMFJ4y1k4OnqeXKMwYs6xev600rPNUYepqcXsT/
process_payout_registration_telegram_logs.js

These tests pin two things that must never regress:

1. parse() reads the payload exactly like parsePayoutRegistrationEventText_.
2. the raw PIX key never escapes into anything serialisable, loggable or
   join-able -- only into private_row(), the private-sheet write.

All PII-shaped fixtures are assembled at runtime from fragments so that no
PII-shaped literal is committed to this public repo.
"""

from __future__ import annotations

import json

import pytest

from truesight_dao_client.server.native import REGISTRY
from truesight_dao_client.server.native.payout_registration import (
    SPEC,
    STATUS_REJECTED_MISSING_PK_HASH,
    STATUS_REJECTED_NO_UPDATE_ID,
    TAG,
    dedupe_key,
    is_registration,
    mask_key,
    normalize_key,
    parse,
    parse_fields,
    rejection_reason,
)


def _raw_cpf() -> str:
    """A synthetic CPF, assembled so no PII-shaped literal is committed."""
    return "-".join(["111", "444", "777", "35"])


def _raw_email() -> str:
    return "planter" + "@" + "example.com"


def _raw_evp() -> str:
    return "-".join(["3f2504e0", "4f89", "11d3", "9a0c", "0305e82c3301"])


def _payload(**overrides) -> str:
    fields = {
        "Planting Identity (pk_hash)": "pk-abc123def",
        "Program": "CRF_ANAPU_SUNMINT_COHORT",
        "PIX Key Type": "CPF",
        "PIX Key": _raw_cpf(),
        "Submission Source": "payout_registration.html",
    }
    fields.update(overrides)
    lines = [TAG]
    lines += [f"- {k}: {v}" for k, v in fields.items()]
    lines += [
        "--------",
        "My Digital Signature: sig-should-not-be-parsed",
        "Request Transaction ID: req-should-not-be-parsed",
    ]
    return "\n".join(lines)


# ------------------------------------------------------------ tag detection


def test_tag_must_be_the_first_non_empty_line():
    assert is_registration(_payload())
    assert is_registration("\n\n" + TAG + "\n- PIX Key: x")
    assert not is_registration("hello there\n" + TAG + "\n- PIX Key: x")
    assert not is_registration("")
    assert not is_registration("mentioning " + TAG + " mid sentence")


# ------------------------------------------------------------------ parsing


def test_parse_extracts_the_canonical_labels():
    event = parse(_payload())
    assert event.pk_hash == "pk-abc123def"
    assert event.program_slug == "CRF_ANAPU_SUNMINT_COHORT"
    assert event.pix_key_type == "CPF"
    assert event.pix_key == _raw_cpf()
    assert event.submission_source == "payout_registration.html"


def test_the_terminator_stops_accumulation():
    fields = parse_fields(_payload())
    joined = " ".join(fields.values())
    assert "sig-should-not-be-parsed" not in joined
    assert "req-should-not-be-parsed" not in joined


def test_continuation_lines_fold_into_the_previous_field():
    text = "\n".join(
        [
            TAG,
            "- Submission Source: payout_registration.html",
            "extra detail on the next line",
        ]
    )
    assert (
        parse_fields(text)["submission_source"]
        == "payout_registration.html extra detail on the next line"
    )


def test_the_program_label_normalises_to_program_slug():
    assert parse(TAG + "\n- Program: X").program_slug == "X"
    assert parse(TAG + "\n- Program Slug: Y").program_slug == "Y"


@pytest.mark.parametrize(
    "raw",
    ["(pending governor assignment)", "(Pending Governor Assignment)", "n/a", "N/A"],
)
def test_pending_and_na_clean_to_empty(raw):
    event = parse("\n".join([TAG, "- Planting Identity (pk_hash): pk-abc", f"- PIX Key: {raw}"]))
    assert event.pix_key == ""
    assert event.pix_key_masked == ""


def test_a_missing_pk_hash_is_an_empty_field_not_an_exception():
    event = parse(TAG + "\n- PIX Key: " + _raw_cpf())
    assert event.pk_hash == ""
    assert event.pix_key == _raw_cpf()


# ------------------------------------------------------------------ masking


@pytest.mark.parametrize(
    "key,key_type,expected",
    [
        (_raw_cpf(), "CPF", "***.***.***-35"),
        ("11.222.333/0001-99", "CNPJ", "**.***.***/****-99"),
        (_raw_email(), "EMAIL", "p***@example.com"),
        ("+55 11 99999-8888", "PHONE", "*****8888"),
        (_raw_evp(), "EVP", "****...3301"),
        ("abcdefgh12", "", "****gh12"),
        ("zzz", "", "****"),
        ("", "CPF", ""),
    ],
)
def test_mask_branches(key, key_type, expected):
    assert mask_key(key, key_type) == expected


@pytest.mark.parametrize(
    "key",
    [
        _raw_cpf(),
        "11.222.333/0001-99",
        _raw_email(),
        "+55 11 99999-8888",
        _raw_evp(),
        "secretvalue123",
    ],
)
def test_a_mask_never_contains_the_raw_value(key):
    masked = mask_key(key, "")
    assert masked != key
    assert key not in masked


def test_parse_derives_the_mask_when_the_payload_omits_it():
    assert parse(_payload()).pix_key_masked == "***.***.***-35"


def test_an_explicit_mask_wins_over_the_derived_one():
    event = parse(_payload(**{"PIX Key (masked)": "***.***.***-99"}))
    assert event.pix_key_masked == "***.***.***-99"


# ------------------------------------------------------ privacy invariants


def test_repr_and_str_never_carry_the_raw_key():
    event = parse(_payload())
    assert _raw_cpf() not in repr(event)
    assert _raw_cpf() not in str(event)


def test_safe_dict_omits_the_raw_key_but_private_row_keeps_it():
    event = parse(_payload())
    safe = event.safe_dict()
    assert "pix_key" not in safe
    assert _raw_cpf() not in json.dumps(safe)
    assert safe["pix_key_masked"] == "***.***.***-35"
    assert event.private_row()["pix_key"] == _raw_cpf()


def test_dedupe_key_is_the_pk_hash_and_never_the_pix_key():
    key = dedupe_key(_payload())
    assert key == "pk-abc123def"
    assert _raw_cpf() not in key


def test_dedupe_key_is_empty_when_the_payload_has_no_pk_hash():
    assert dedupe_key(TAG + "\n- PIX Key: " + _raw_cpf()) == ""


# ------------------------------------------------------------- rejection


def test_rejection_reason_follows_gas_order():
    event = parse(_payload())
    assert rejection_reason(event, telegram_update_id="5550") == ""
    assert rejection_reason(event) == STATUS_REJECTED_NO_UPDATE_ID
    no_pk = parse(TAG + "\n- PIX Key: x")
    assert rejection_reason(no_pk, telegram_update_id="5550") == STATUS_REJECTED_MISSING_PK_HASH


# ---------------------------------------------------- packaging / arming


def test_spec_is_declared_but_not_armed():
    assert SPEC.name == "payout_registration"
    assert SPEC.event_tags == (TAG,)
    assert SPEC.handler is None
    assert SPEC.replaces_actions == ()


def test_the_flow_is_registered_with_no_handler():
    """Registered so the package invariant holds, but handler=None keeps it inert.

    The runner reports a None handler as `failed`, so this flow cannot take a
    native path -- and `replaces_actions` is empty, so GAS keeps doing the work.
    """
    assert REGISTRY["payout_registration"] is SPEC
    assert SPEC.handler is None
    assert SPEC.replaces_actions == ()


# ------------------------------------------------------------ key normalising


def test_normalize_key_folds_labels_the_way_gas_does():
    assert normalize_key("Planting Identity (pk_hash)") == "planting_identity_pk_hash"
    assert normalize_key("  PIX Key Type  ") == "pix_key_type"
    assert normalize_key("PIX Key (masked)") == "pix_key_masked"
    assert normalize_key("") == ""


def test_an_unaliased_label_survives_under_its_normalised_name():
    """Unknown fields are kept, not dropped -- GAS's parser is generic."""
    assert parse_fields(TAG + "\n- Notes: hello")["notes"] == "hello"


def test_the_intake_identity_is_empty_until_it_is_wired_from_intake_meta():
    """update_id/message_id come from IntakeMeta, not the payload text."""
    event = parse(_payload())
    assert event.telegram_update_id == ""
    assert event.telegram_message_id == ""
    assert rejection_reason(event) == STATUS_REJECTED_NO_UPDATE_ID


# ------------------------------------------------------------- blank / empty


def test_blank_lines_inside_the_payload_are_skipped():
    """Editors add blank lines; parse_fields must not treat one as a continuation."""
    text = "\n".join(
        [
            TAG,
            "",
            "- Planting Identity (pk_hash): pk-abc123def",
            "",
            "- PIX Key Type: CPF",
            "",
        ]
    )
    fields = parse_fields(text)
    assert fields == {"pk_hash": "pk-abc123def", "pix_key_type": "CPF"}


def test_none_text_is_treated_as_empty_everywhere():
    """No caller may crash on a None payload: both readers take `text or \"\"`."""
    assert parse_fields(None) == {}
    assert is_registration(None) is False
    event = parse(None)
    assert event.pk_hash == ""
    assert event.pix_key == ""
    assert event.pix_key_masked == ""
    assert rejection_reason(event) == STATUS_REJECTED_NO_UPDATE_ID


def test_a_bare_dash_line_continues_the_previous_field_not_a_new_one():
    """A `-` line with no `Label: value` shape is prose, so it folds back."""
    text = "\n".join(
        [
            TAG,
            "- Submission Source: payout_registration.html",
            "- pending governor assignment",
        ]
    )
    assert (
        parse_fields(text)["submission_source"]
        == "payout_registration.html - pending governor assignment"
    )
