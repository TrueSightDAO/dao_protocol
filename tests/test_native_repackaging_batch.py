"""[KAN-302] [REPACKAGING BATCH EVENT] native port -- parse, dedupe, claim/release.

Every expectation is taken from ``processRepackagingBatchesFromTelegramChatLogs_`` in
agroverse-inventory ``gas/repackaging-currency-ingest/Code.gs``. ``handler`` is still
``None`` (PR 2), so nothing here can write a ledger leg; the only writes exercised are
the claim marker row and its release.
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


def _event(request_id: str = "req-1") -> str:
    """A self-consistent event: the payload carries the same id as the bullet."""
    return _msg(request_id=request_id, payload=dict(PAYLOAD, request_id=request_id))


def _meta(request_id: str = "req-1", text: str | None = None) -> base.IntakeMeta:
    return base.IntakeMeta(
        text=text if text is not None else _event(request_id),
        update_id="Edgar_u_001",
        message_id="Edgar_m_002",
    )


# --- registration ----------------------------------------------------------------


def test_flow_registers_claim_and_release_but_still_has_no_write_path():
    assert rb.SPEC.name == "repackaging_batch"
    assert rb.SPEC.event_tags == ("[REPACKAGING BATCH EVENT]",)
    assert rb.SPEC.replaces_actions == ("processRepackagingBatchesFromTelegramChatLogs",)
    assert rb.SPEC.handler is None, "handler lands in PR 2 -- it must not look like success"
    assert rb.SPEC.claim is rb.claim
    assert rb.SPEC.release is rb.release
    assert rb.SPEC.seen is rb.seen
    assert base.REGISTRY.get("repackaging_batch", rb.SPEC) is rb.SPEC


def test_the_sheet_coordinates_match_the_apps_script_constants():
    assert rb.OPS_SHEET_ID == "1qbZZhf-_7xzmDTriaJVWj6OZshyQsFkdsAV8-pyzASQ"
    assert rb.MAIN_LEDGER_ID == "1GE7PUq-UT6x2rBN-Q2ksogbWpgyuh2SaxJyG_uEK6PU"
    assert rb.CHAT_LOGS_FIRST_ROW == 3
    assert rb.CHAT_LOGS_TEXT_COL0 == 6
    assert rb.CC_COL_REQUEST_ID == 1
    assert rb.CURRENCY_CREATION_WIDTH == 6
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
    r"""Parity quirk: ``-\s*`` may cross a newline in JavaScript too."""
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


# --- the claim marker ------------------------------------------------------------


def test_claim_marker_is_a_key_the_apps_script_dedupe_matches():
    marker = rb.claim_marker(REQUEST_ID)
    assert marker == f"{REQUEST_ID}#EDGAR CLAIMED"
    assert rb.STATUS_CLAIMED == "EDGAR CLAIMED"
    # requestIdExists_: value.indexOf(requestId + '#') === 0 -> the cron backs off
    assert marker.startswith(REQUEST_ID + "#")
    assert rb.request_id_present(REQUEST_ID, [marker]) is True
    assert rb.claim_marker("  req-1  ") == "req-1#EDGAR CLAIMED"
    assert rb.claim_marker(None) == "#EDGAR CLAIMED"


def test_is_claim_key_only_matches_our_own_suffix():
    assert rb.is_claim_key("req-1#EDGAR CLAIMED") is True
    assert rb.is_claim_key("  req-1#EDGAR CLAIMED  ") is True
    assert rb.is_claim_key("req-1#0") is False
    assert rb.is_claim_key("req-1") is False
    assert rb.is_claim_key(None) is False
    assert rb.is_claim_key("") is False


def test_claimed_matches_only_the_exact_marker():
    assert rb.claimed("req-1", ["req-1#EDGAR CLAIMED"]) is True
    assert rb.claimed("req-1", ["  req-1#EDGAR CLAIMED  "]) is True
    assert rb.claimed("req-1", ["req-1#0"]) is False
    assert rb.claimed("req-1", ["req-1"]) is False
    assert rb.claimed("req-1", []) is False
    assert rb.claimed("", ["#EDGAR CLAIMED"]) is False


@pytest.mark.parametrize(
    "existing,expected",
    [
        (["req-1"], True),  # the bare id -- the Apps Script's own key
        (["req-1#0"], True),  # a per-output row -- really booked
        (["req-1#EDGAR CLAIMED"], False),  # OUR lock -- claimed, NOT processed
        (["req-2#EDGAR CLAIMED"], False),
        (["req-11"], False),
        (["req-11#EDGAR CLAIMED"], False),
        ([], False),
    ],
)
def test_processed_does_not_read_our_own_claim_marker_as_a_finished_batch(existing, expected):
    assert rb.processed("req-1", existing) is expected


def test_processed_never_matches_an_empty_id():
    assert rb.processed("", ["req-1"]) is False
    assert rb.processed(None, ["req-1"]) is False


# --- claim / release -------------------------------------------------------------


class FakeSheets:
    """In-memory stand-in for sheets.base: Currency Creation column B is the state."""

    def __init__(self):
        self.cc_rows = [["created_at_utc", "request_id", "", "", "", ""]]
        self.appends: list = []
        self.updates: list = []
        self.append_grows = True

    def get_values(self, spreadsheet_id, a1_range, key_path=None, value_render_option=None):
        rows = [
            [row[rb.CC_COL_REQUEST_ID] if len(row) > rb.CC_COL_REQUEST_ID else ""]
            for row in self.cc_rows
        ]
        return rows[1:] if "B2:B" in a1_range else rows

    def append_row_raw(self, spreadsheet_id, a1_range, row_values, key_path=None):
        self.appends.append((spreadsheet_id, a1_range, list(row_values)))
        if self.append_grows:
            self.cc_rows.append(list(row_values) + [""] * (6 - len(row_values)))
        return {"updates": {"updatedRows": 1}}

    def batch_update(self, spreadsheet_id, data, key_path=None):
        self.updates.append((spreadsheet_id, data))
        for item in data:
            row_number = int(item["range"].rsplit("!B", 1)[1])
            while len(self.cc_rows) < row_number:
                self.cc_rows.append([""] * 6)
            self.cc_rows[row_number - 1][rb.CC_COL_REQUEST_ID] = item["values"][0][0]
        return {}


@pytest.fixture
def fake(monkeypatch):
    f = FakeSheets()
    monkeypatch.setattr(rb, "sheets", f)
    return f


def test_claim_row_carries_the_marker_and_nothing_invented():
    values = rb.claim_row_values("req-1")
    assert values[rb.CC_COL_REQUEST_ID] == "req-1#EDGAR CLAIMED"
    assert values[0].endswith("Z")  # created_at_utc, ISO-8601
    assert values[2:] == ["", "", "", ""]  # no currency / unit cost / holder
    assert len(values) == rb.CURRENCY_CREATION_WIDTH


def test_claim_appends_the_marker_row_and_the_cron_then_skips_the_batch(fake):
    rb.claim(_meta())
    assert len(fake.appends) == 1
    spreadsheet_id, a1_range, values = fake.appends[0]
    assert spreadsheet_id == rb.OPS_SHEET_ID
    assert a1_range == "'Currency Creation'!A:F"
    assert values[rb.CC_COL_REQUEST_ID] == "req-1#EDGAR CLAIMED"
    # the Apps Script cron now sees a requestIdExists_ hit and skips the batch
    assert rb.request_id_present("req-1", rb.currency_creation_request_ids()) is True
    # ...but our own flow is NOT self-blocked: claimed != processed
    assert rb.seen(_event()) is False


def test_claim_is_idempotent_for_a_batch_it_already_claimed(fake):
    rb.claim(_meta())
    rb.claim(_meta())
    assert len(fake.appends) == 1


def test_claim_does_not_re_claim_a_batch_the_cron_already_booked(fake):
    fake.cc_rows.append(["", "req-1#0", "", "", "", ""])
    rb.claim(_meta())
    assert fake.appends == []


def test_claim_refuses_a_row_without_the_event_tag(fake):
    with pytest.raises(RuntimeError, match="REPACKAGING BATCH EVENT"):
        rb.claim(base.IntakeMeta(text="[SALES EVENT] whatever", update_id="u", message_id="m"))
    assert fake.appends == []


def test_claim_refuses_an_unusable_row_so_apps_script_keeps_the_work(fake):
    text = _msg(request_id="req-1", b64="aGVsbG8=")  # base64 of "hello" -> not JSON
    with pytest.raises(RuntimeError, match="refusing to claim an unusable row"):
        rb.claim(base.IntakeMeta(text=text, update_id="u", message_id="m"))
    assert fake.appends == []


def test_claim_refuses_a_row_with_no_request_id(fake):
    with pytest.raises(RuntimeError, match="no Request ID"):
        rb.claim(
            base.IntakeMeta(
                text="[REPACKAGING BATCH EVENT]\nno id here\n", update_id="u", message_id="m"
            )
        )
    assert fake.appends == []


def test_claim_raises_when_the_marker_row_did_not_land(fake):
    fake.append_grows = False
    with pytest.raises(RuntimeError, match="did not land"):
        rb.claim(_meta())
    assert len(fake.appends) == 1  # it was attempted -- the write is what failed


def test_release_clears_our_own_marker_cell_and_hands_the_batch_back(fake):
    rb.claim(_meta())
    row_number = len(fake.cc_rows)
    assert rb.request_id_present("req-1", rb.currency_creation_request_ids()) is True

    rb.release(_meta())

    assert fake.updates[-1][0] == rb.OPS_SHEET_ID
    assert fake.updates[-1][1] == [
        {"range": f"'Currency Creation'!B{row_number}", "values": [[""]]}
    ]
    assert fake.cc_rows[row_number - 1][rb.CC_COL_REQUEST_ID] == ""
    assert rb.request_id_present("req-1", rb.currency_creation_request_ids()) is False


def test_release_never_un_marks_a_batch_that_was_already_booked(fake):
    fake.cc_rows.append(["", "req-1#0", "", "", "", ""])
    rb.release(_meta())
    assert fake.updates == []
    assert fake.cc_rows[1][rb.CC_COL_REQUEST_ID] == "req-1#0"


def test_release_is_a_no_op_when_nothing_was_claimed(fake):
    rb.release(_meta())
    assert fake.updates == []


def test_release_targets_only_the_claim_row_among_other_batches(fake):
    fake.cc_rows.append(["", "other#0", "", "", "", ""])
    rb.claim(_meta())
    row_number = len(fake.cc_rows)
    rb.release(_meta())
    assert fake.updates[-1][1][0]["range"] == f"'Currency Creation'!B{row_number}"
    assert fake.cc_rows[1][rb.CC_COL_REQUEST_ID] == "other#0"


def test_release_without_a_request_id_writes_nothing(fake):
    rb.release(
        base.IntakeMeta(
            text="[REPACKAGING BATCH EVENT]\nno id here\n", update_id="u", message_id="m"
        )
    )
    assert fake.updates == []


def test_seen_is_true_only_once_a_real_per_output_row_exists(fake):
    assert rb.seen(_event()) is False
    fake.cc_rows.append(["", "req-1#0", "", "", "", ""])
    assert rb.seen(_event()) is True
    assert rb.seen("[SALES EVENT] nothing to do with batches") is False
