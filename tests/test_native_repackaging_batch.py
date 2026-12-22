"""[KAN-302] [REPACKAGING BATCH EVENT] native port -- parse parity with the Apps Script.

Every expectation is taken from ``processRepackagingBatchesFromTelegramChatLogs_`` in
agroverse-inventory ``gas/repackaging-currency-ingest/Code.gs``. This PR covers the
skeleton + ``parse()`` only: the flow registers with ``handler=None`` and its tests
touch no sheet, so nothing here can write.
"""

from __future__ import annotations

import base64
import json

import pytest

from truesight_dao_client.server.native import base, repackaging_batch as rb

REQUEST_ID = "e963c8ff-4520-4b52-a5c7-3abfaae963fb"
PAYLOAD = {
    "request_id": REQUEST_ID,
    "holder_key": "gary",
    "inputs": [{"currencies": ["A1"], "weight_g": 1000}],
    "outputs": [{"suggested_currency": "X", "weight_g": 500}],
}


def _b64(obj) -> str:
    return base64.b64encode(json.dumps(obj).encode("utf-8")).decode("ascii")


def _msg(request_id=REQUEST_ID, payload=PAYLOAD, b64=None) -> str:
    body = b64 if b64 is not None else _b64(payload)
    return "\n".join(
        [
            "[REPACKAGING BATCH EVENT]",
            "- Holder: Gary Teh",
            f"- Request ID: {request_id}",
            f"- Batch Payload (base64 JSON): {body}",
            "--------",
        ]
    )


# --- registration ----------------------------------------------------------------


def test_flow_is_registered_with_no_write_path_and_replaces_its_gas_action():
    assert rb.SPEC.name == "repackaging_batch"
    assert rb.SPEC.event_tags == ("[REPACKAGING BATCH EVENT]",)
    assert rb.SPEC.replaces_actions == ("processRepackagingBatchesFromTelegramChatLogs",)
    assert rb.SPEC.handler is None, "PR 1 must not arm a write path"
    assert rb.SPEC.claim is None and rb.SPEC.release is None
    assert base.REGISTRY.get("repackaging_batch", rb.SPEC) is rb.SPEC


def test_the_sheet_coordinates_match_the_apps_script_constants():
    assert rb.OPS_SHEET_ID == "1qbZZhf-_7xzmDTriaJVWj6OZshyQsFkdsAV8-pyzASQ"
    assert rb.MAIN_LEDGER_ID == "1GE7PUq-UT6x2rBN-Q2ksogbWpgyuh2SaxJyG_uEK6PU"
    assert rb.CHAT_LOGS_FIRST_ROW == 3
    assert rb.CHAT_LOGS_TEXT_COL0 == 6
    assert rb.CC_COL_REQUEST_ID == 1
    assert (
        rb.CURRENCIES_COL_UNIT_COST,
        rb.CURRENCIES_COL_RAW_REQUEST,
        rb.CURRENCIES_COL_COMPOSITION_URL,
    ) == (1, 13, 14)


# --- parse -----------------------------------------------------------------------


def test_parse_decodes_the_payload_and_reads_the_request_id():
    r = rb.parse(_msg())
    assert r.is_batch_event and r.is_actionable
    assert r.request_id == REQUEST_ID
    assert r.payload_request_id == REQUEST_ID
    assert r.payload == PAYLOAD
    assert r.errors == [] and r.warnings == []


def test_non_batch_text_is_skipped_and_never_an_error():
    r = rb.parse("[SALES EVENT]\n- Request ID: req-1\n- Batch Payload (base64 JSON): abc\n")
    assert r.is_batch_event is False
    assert r.errors == []
    assert r.is_actionable is False
    assert rb.parse(None).is_batch_event is False
    assert rb.parse("").is_actionable is False


def test_the_tag_check_is_a_case_sensitive_substring_like_the_apps_script():
    assert rb.parse("[repackaging batch event]\n- Request ID: x\n").is_batch_event is False
    assert rb.parse("noise [REPACKAGING BATCH EVENT] noise").is_batch_event is True


def test_a_missing_request_id_is_reported_before_anything_else():
    r = rb.parse("[REPACKAGING BATCH EVENT]\n- Batch Payload (base64 JSON): !!!\n")
    assert r.is_batch_event is True
    assert r.errors == ["no Request ID"]
    assert r.is_actionable is False


def test_a_missing_payload_is_reported_once_the_request_id_is_known():
    r = rb.parse("[REPACKAGING BATCH EVENT]\n- Request ID: req-1\n")
    assert r.request_id == "req-1"
    assert r.errors == ["no Batch Payload"]


def test_the_request_id_stops_at_whitespace_and_carries_the_row_number():
    r = rb.parse("[REPACKAGING BATCH EVENT]\n- Request ID: req-1 trailing words\n", row_number=7)
    assert r.request_id == "req-1"
    assert r.row_number == 7


def test_a_request_id_on_the_next_line_is_still_captured_like_the_apps_script():
    r"""Parity quirk: `-\s*` may cross a newline in JavaScript too."""
    r = rb.parse("[REPACKAGING BATCH EVENT]\n- Request ID:\n req-9\n")
    assert r.request_id == "req-9"


def test_a_payload_that_is_not_base64_json_fails_cleanly():
    r = rb.parse(_msg(b64="aGVsbG8="))  # base64 of "hello"
    assert r.errors and r.errors[0].startswith("payload decode failed")
    assert r.payload is None
    assert r.is_actionable is False


def test_a_json_payload_that_is_not_an_object_fails_cleanly():
    r = rb.parse(_msg(b64=_b64([1, 2, 3])))
    assert r.errors == ["payload decode failed \u2014 payload is not a JSON object"]
    assert r.payload is None


def test_missing_base64_padding_is_repaired():
    unpadded = base64.b64encode(json.dumps(PAYLOAD).encode("utf-8")).decode("ascii").rstrip("=")
    r = rb.parse(_msg(b64=unpadded))
    assert r.is_actionable
    assert r.payload == PAYLOAD


def test_the_payload_capture_stops_at_whitespace_like_the_apps_script():
    body = _b64(PAYLOAD)
    r = rb.parse(
        "[REPACKAGING BATCH EVENT]\n- Request ID: req-1\n"
        f"- Batch Payload (base64 JSON): {body[:8]} {body[8:]}\n"
    )
    assert r.errors and r.errors[0].startswith("payload decode failed")


def test_request_id_falls_back_to_the_bullet_when_the_payload_omits_it():
    payload = {"holder_key": "gary"}
    r = rb.parse(_msg(request_id="req-1", payload=payload))
    assert r.request_id == "req-1"
    assert r.payload_request_id is None
    assert r.is_actionable
    assert r.payload["request_id"] == "req-1"


def test_a_payload_request_id_that_disagrees_is_a_warning_not_a_silent_pick():
    payload = dict(PAYLOAD, request_id="other-id")
    r = rb.parse(_msg(request_id="req-1", payload=payload))
    assert r.is_actionable
    assert r.request_id == "req-1"
    assert r.payload_request_id == "other-id"
    assert r.warnings and "request_id" in r.warnings[0]


def test_the_raw_message_is_never_mutated_by_the_fallback():
    payload = {"holder_key": "gary"}
    text = _msg(request_id="req-1", payload=payload)
    rb.parse(text)
    assert payload == {"holder_key": "gary"}
    assert rb.parse(text).payload["request_id"] == "req-1"


# --- dedupe (requestIdExists_) ---------------------------------------------------


@pytest.mark.parametrize(
    "existing,expected",
    [
        (["abc"], True),
        (["abc#0", "other"], True),
        (["abcd"], False),
        (["other#abc"], False),
        (["  abc  "], True),
        ([], False),
    ],
)
def test_request_id_present_matches_the_bare_id_or_the_hash_prefix_only(existing, expected):
    assert rb.request_id_present("abc", existing) is expected


def test_request_id_present_never_matches_an_empty_id():
    assert rb.request_id_present("", ["abc"]) is False
    assert rb.request_id_present(None, ["abc"]) is False
    assert rb.request_id_present("   ", [""]) is False


def test_dedupe_key_is_the_request_id_and_empty_for_non_batch_text():
    assert rb.dedupe_key(_msg(request_id="req-1")) == "req-1"
    assert rb.dedupe_key("nothing here") == ""
    assert rb.dedupe_key(None) == ""
