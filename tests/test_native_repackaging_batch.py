"""[KAN-302] [REPACKAGING BATCH EVENT] native port -- parse, dedupe, claim/release.

Every expectation is taken from ``processRepackagingBatchesFromTelegramChatLogs_`` in
agroverse-inventory ``gas/repackaging-currency-ingest/Code.gs``. Nothing here can write
a ledger leg: :func:`handle` builds its plane and refuses in write mode until the
composition publish lands, so the only writes exercised are the claim marker row and
its release.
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


def test_flow_registers_the_handler_and_the_claim_trio():
    assert rb.SPEC.name == "repackaging_batch"
    assert rb.SPEC.event_tags == ("[REPACKAGING BATCH EVENT]",)
    assert rb.SPEC.replaces_actions == ("processRepackagingBatchesFromTelegramChatLogs",)
    assert rb.SPEC.handler is rb.handle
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
        self.dv: dict = {}  # (tab, col_index) -> dataValidation payload
        self.lists: dict = {}  # "'Entities'!A2:A10" -> rows of the allowlist source
        self.dv_calls: list = []
        self.list_calls: list = []

    def column_data_validation(self, spreadsheet_id, tab, col_index, key_path=None):
        self.dv_calls.append((tab, col_index))
        return self.dv.get((tab, col_index))

    def get_values(self, spreadsheet_id, a1_range, key_path=None, value_render_option=None):
        if a1_range in self.lists:
            self.list_calls.append(a1_range)
            return self.lists[a1_range]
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


# --- the fan-out (port of processBatchData_) --------------------------------------

ISO = "2026-12-21T00:00:00.000Z"

TWO_OUTPUTS = {
    "request_id": "req-1",
    "holder_key": "gary",
    "holder_label": "Gary Teh",
    "inputs": [
        {"currency": "A1", "quantity": 2, "unit_cost_usd": 5, "extended_cost_usd": 10},
        {
            "currency": "B2",
            "line_kind": "custom",
            "quantity": None,
            "unit_cost_usd": None,
            "extended_cost_usd": None,
        },
    ],
    "outputs": [
        {
            "suggested_currency": "OUT A",
            "units": 4,
            "unit_cost_usd": 2.5,
            "line_total_usd": 10,
            "weight_per_unit_grams": 500,
            "weight_display": {"amount": 2, "unit": "kg"},
        },
        {
            "suggested_currency": "OUT B",
            "units": None,
            "unit_cost_usd": None,
            "line_total_usd": None,
        },
    ],
    "totals": {
        "inputs_subtotal_usd": 10,
        "total_output_weight_grams": 1500,
        "cost_per_gram_usd": 0.006667,
    },
}


def _ctx(text=None, dry=True, intake=None):
    return base.NativeContext(
        text=text if text is not None else _event(),
        flow=rb.FLOW,
        mode="shadow" if dry else "on",
        dry_run=dry,
        intake=intake,
    )


def _rule(source: str, strict: bool = True) -> dict:
    return {
        "condition": {"type": "ONE_OF_RANGE", "values": [{"userEnteredValue": source}]},
        "strict": strict,
    }


def test_handle_is_the_registered_handler():
    assert rb.SPEC.handler is rb.handle


def test_build_plan_writes_one_currency_creation_row_per_output():
    plan = rb.build_plan(rb.parse(_msg(payload=TWO_OUTPUTS)), ISO)
    cc = [leg for leg in plan.legs if leg.tab == rb.CURRENCY_CREATION_TAB]
    cur = [leg for leg in plan.legs if leg.tab == rb.CURRENCIES_TAB]
    assert len(cc) == len(cur) == 2
    assert [leg.values[1] for leg in cc] == ["req-1#0", "req-1#1"]
    assert all(leg.spreadsheet_id == rb.OPS_SHEET_ID for leg in cc)
    assert all(leg.spreadsheet_id == rb.MAIN_LEDGER_ID for leg in cur)
    assert cc[0].values[0] == ISO
    assert cc[0].values[2] == "OUT A"
    assert cc[0].values[3] == 2.5
    assert cc[0].values[4] == "Gary Teh"


def test_the_per_output_log_cell_carries_the_index_output_holder_and_totals():
    plan = rb.build_plan(rb.parse(_msg(payload=TWO_OUTPUTS)), ISO)
    log = json.loads(plan.legs[0].values[5])
    assert log["request_id"] == "req-1"
    assert log["output_index"] == 0
    assert log["output"] == TWO_OUTPUTS["outputs"][0]
    assert log["holder"] == {"key": "gary", "label": "Gary Teh"}
    assert log["totals"] == TWO_OUTPUTS["totals"]
    assert json.loads(plan.legs[1].values[5])["output_index"] == 1


def test_per_output_log_totals_are_null_when_the_batch_has_none():
    sanitized = {"request_id": "r", "holder_key": "k", "holder_label": "L"}
    log = rb.build_per_output_log_payload(sanitized, {"suggested_currency": "X"}, 3)
    assert log["totals"] is None
    assert log["output_index"] == 3
    assert log["holder"] == {"key": "k", "label": "L"}


def test_the_currencies_leg_carries_the_cost_the_raw_request_and_the_composition_url():
    plan = rb.build_plan(rb.parse(_msg(payload=TWO_OUTPUTS)), ISO)
    row = [leg for leg in plan.legs if leg.tab == rb.CURRENCIES_TAB][0].values
    assert row[0] == "OUT A"
    assert row[rb.CURRENCIES_COL_UNIT_COST] == 2.5
    assert row[rb.CURRENCIES_COL_RAW_REQUEST].startswith("[req-1] 2026-12-21T00:00:00.000Z")
    assert row[rb.CURRENCIES_COL_COMPOSITION_URL] == (
        "https://raw.githubusercontent.com/TrueSightDAO/agroverse-inventory/main/"
        "currency-compositions/req-1.json"
    )


def test_build_plan_uses_a_given_raw_request_text_instead_of_rebuilding_it():
    payload = dict(TWO_OUTPUTS, raw_request_text="hand written")
    plan = rb.build_plan(rb.parse(_msg(payload=payload)), ISO)
    row = [leg for leg in plan.legs if leg.tab == rb.CURRENCIES_TAB][0].values
    assert row[rb.CURRENCIES_COL_RAW_REQUEST] == "hand written"


def test_build_plan_requires_a_non_empty_outputs_list():
    plan = rb.build_plan(rb.parse(_msg(payload={"request_id": "req-1"})), ISO)
    assert plan.errors == ["outputs[] is required and must be non-empty"]
    assert plan.legs == []


def test_build_plan_requires_a_currency_name_on_every_output():
    payload = {
        "request_id": "req-1",
        "outputs": [{"suggested_currency": "OK"}, {"suggested_currency": "  "}],
    }
    plan = rb.build_plan(rb.parse(_msg(payload=payload)), ISO)
    assert plan.errors == ["outputs[1].suggested_currency is required"]
    assert plan.legs == []


# --- the raw request text (Currencies col N) --------------------------------------


def test_raw_request_text_is_the_apps_script_layout():
    text = rb.build_raw_request_text(TWO_OUTPUTS, "req-1", ISO)
    assert text == "\n".join(
        [
            f"[req-1] {ISO}",
            "Holder: Gary Teh",
            "",
            "Inputs:",
            "- A1 (2 \u00d7 $5.0000 = $10.0000)",
            "- B2 [custom] (? \u00d7 $? = $?)",
            "Inputs total: $10.0000",
            "",
            "Outputs:",
            "- OUT A (4 \u00d7 2 kg \u2192 $2.5000/unit, line $10.0000)",
            "- OUT B (? \u00d7 ? \u2192 $?/unit, line $?)",
            "Total finished weight: 1.50 kg",
            "Cost per gram: $0.006667",
        ]
    )


def test_raw_request_text_reports_grams_below_a_kilogram():
    data = {
        "outputs": [{"suggested_currency": "Z", "weight_per_unit_grams": 250}],
        "totals": {"total_output_weight_grams": 750},
    }
    text = rb.build_raw_request_text(data, "r", ISO)
    assert "- Z (? \u00d7 250 g \u2192 $?/unit, line $?)" in text
    assert "Total finished weight: 750.0 g" in text
    assert "Cost per gram" not in text


def test_raw_request_text_falls_back_to_the_composition_block():
    data = {
        "composition": {
            "holder": {"key": "ck"},
            "inputs": [
                {"currency": "A1", "quantity": 1, "unit_cost_usd": 1, "extended_cost_usd": 1}
            ],
            "outputs": [
                {
                    "suggested_currency": "Z",
                    "units": 1,
                    "weight_display": {"amount": 1, "unit": "g"},
                    "unit_cost_usd": 1,
                    "line_total_usd": 1,
                }
            ],
            "totals": {},
        }
    }
    text = rb.build_raw_request_text(data, "r", ISO)
    assert "Holder: ck" in text
    assert "- A1 (1 \u00d7 $1.0000 = $1.0000)" in text
    assert "- Z (1 \u00d7 1 g \u2192 $1.0000/unit, line $1.0000)" in text


def test_raw_request_text_says_unset_when_no_holder_is_given():
    assert "Holder: (unset)" in rb.build_raw_request_text({}, "r", ISO)


# --- small helpers ----------------------------------------------------------------


@pytest.mark.parametrize(
    "index,letter", [(0, "A"), (1, "B"), (14, "O"), (25, "Z"), (26, "AA"), (27, "AB")]
)
def test_column_letter(index, letter):
    assert rb._col_letter(index) == letter


def test_split_source_reads_quoted_and_bare_tab_names():
    assert rb._split_source("=Entities!$A$2:$A$1745") == ("Entities", "A2:A1745")
    assert rb._split_source("='Contributors contact information'!$A$4:$A$1218") == (
        "Contributors contact information",
        "A4:A1218",
    )
    assert rb._split_source("=Entities") == ("Entities", "")


@pytest.mark.parametrize(
    "value,expected",
    [(None, None), (True, None), ("abc", None), (" 1.5 ", 1.5), (7, 7.0), (0, 0.0)],
)
def test_numeric_reads_a_number_or_gives_up(value, expected):
    assert rb._numeric(value) == expected


def test_fixed_formats_a_number_or_reports_it_missing():
    assert rb._fixed(None, 4) == "?"
    assert rb._fixed(2.5, 4) == "2.5000"


def test_sanitize_strips_an_attachment_body_down_to_a_note():
    payload = {
        "request_id": "r",
        "conversion_proof": {
            "filename": "proof.jpg",
            "mime_type": "image/jpeg",
            "data_base64": "AAAA",
        },
    }
    out = rb.sanitize_payload_for_sheets(payload)
    assert out["conversion_proof"] == {
        "filename": "proof.jpg",
        "mime_type": "image/jpeg",
        "note": rb.CONVERSION_PROOF_NOTE,
    }
    assert payload["conversion_proof"]["data_base64"] == "AAAA"


def test_sanitize_leaves_a_payload_without_a_proof_alone():
    assert rb.sanitize_payload_for_sheets({"request_id": "r"}) == {"request_id": "r"}


@pytest.mark.parametrize(
    "data,expected",
    [
        ({"holder_label": "Gary Teh", "holder_key": "gary"}, "Gary Teh"),
        ({"holder_key": "gary"}, "gary"),
        ({"composition": {"holder": {"label": "Comp Label", "key": "ck"}}}, "Comp Label"),
        ({"composition": {"holder": {"key": "ck"}}}, "ck"),
        ({"holder_label": "  spaced  "}, "spaced"),
        ({}, ""),
    ],
)
def test_holder_cell_falls_back_label_then_key_then_composition(data, expected):
    assert rb.holder_cell(data) == expected


def test_composition_file_path_keeps_safe_characters_and_replaces_the_rest():
    assert rb.composition_file_path("e963-c8ff_1.2") == "currency-compositions/e963-c8ff_1.2.json"
    assert rb.composition_file_path("a/b c") == "currency-compositions/a_b_c.json"
    assert rb.composition_file_path("") == "currency-compositions/unrequested.json"
    assert rb.composition_file_path(None) == "currency-compositions/unrequested.json"


def test_raw_github_file_url_points_at_the_composition_on_main():
    assert rb.raw_github_file_url("/currency-compositions/x.json") == (
        "https://raw.githubusercontent.com/TrueSightDAO/agroverse-inventory/main/"
        "currency-compositions/x.json"
    )


def test_currencies_row_carries_a_numeric_cost_and_the_optional_columns():
    row = rb.currencies_row_values(
        {"suggested_currency": "OUT A", "unit_cost_usd": "2.5"}, "RAW", "URL"
    )
    assert row[0] == "OUT A"
    assert row[rb.CURRENCIES_COL_UNIT_COST] == 2.5
    assert isinstance(row[rb.CURRENCIES_COL_UNIT_COST], float)
    assert row[rb.CURRENCIES_COL_RAW_REQUEST] == "RAW"
    assert row[rb.CURRENCIES_COL_COMPOSITION_URL] == "URL"
    assert len(row) == rb.CURRENCIES_COL_COMPOSITION_URL + 1


def test_currencies_row_leaves_the_optional_columns_blank():
    row = rb.currencies_row_values({"suggested_currency": "OUT B"}, "", "")
    assert row[0] == "OUT B"
    assert row[rb.CURRENCIES_COL_UNIT_COST] == ""
    assert row[rb.CURRENCIES_COL_RAW_REQUEST] == ""
    assert row[rb.CURRENCIES_COL_COMPOSITION_URL] == ""
    bad = rb.currencies_row_values(
        {"suggested_currency": "OUT C", "unit_cost_usd": "not a number"}, "R", ""
    )
    assert bad[rb.CURRENCIES_COL_UNIT_COST] == ""


# --- append eligibility: the sheet's OWN strict validation ------------------------


def test_check_leg_refuses_when_a_strict_column_would_reject_the_value(fake):
    fake.dv[("Tab", 1)] = _rule("=Entities!$A$2:$A$3", strict=True)
    fake.lists["'Entities'!A2:A3"] = [["Alice"], ["Bob"], [], [""]]
    refusal, warnings = rb.check_leg(rb.Leg("ss", "Tab", ["ok", "Carol"]))
    assert "Tab col B" in refusal
    assert "'Carol'" in refusal
    assert rb.STRICT_COLON in refusal
    assert warnings == []


def test_check_leg_only_warns_when_the_column_is_not_strict(fake):
    fake.dv[("Tab", 1)] = _rule("=Entities!$A$2:$A$3", strict=False)
    fake.lists["'Entities'!A2:A3"] = [["Alice"]]
    refusal, warnings = rb.check_leg(rb.Leg("ss", "Tab", ["ok", "Carol"]))
    assert refusal == ""
    assert len(warnings) == 1
    assert "NOT strict" in warnings[0]


def test_check_leg_passes_an_allowed_value_and_skips_a_blank_cell(fake):
    fake.dv[("Tab", 1)] = _rule("=Entities!$A$2:$A$3")
    fake.lists["'Entities'!A2:A3"] = [["Carol"]]
    assert rb.check_leg(rb.Leg("ss", "Tab", ["", "Carol"])) == ("", [])


def test_check_leg_ignores_a_column_with_no_allowlist_rule(fake):
    assert rb.check_leg(rb.Leg("ss", "Tab", ["anything"])) == ("", [])
    fake.dv[("Tab", 0)] = {"condition": {"type": "NUMBER_GREATER"}, "strict": True}
    assert rb.check_leg(rb.Leg("ss", "Tab", ["x"])) == ("", [])


def test_check_leg_ignores_an_allowlist_whose_source_is_unreadable(fake):
    fake.dv[("Tab", 0)] = _rule("", strict=True)
    assert rb.check_leg(rb.Leg("ss", "Tab", ["x"])) == ("", [])


def test_check_leg_treats_an_unreadable_allowlist_as_empty(fake):
    fake.dv[("Tab", 0)] = _rule("=Entities!$A$2:$A$3", strict=True)
    fake.lists["'Entities'!A2:A3"] = None
    refusal, _ = rb.check_leg(rb.Leg("ss", "Tab", ["x"]))
    assert refusal


def test_check_legs_refuses_the_plan_on_the_first_strict_mismatch(fake):
    fake.dv[("Tab", 0)] = _rule("=Entities!$A$2:$A$3", strict=True)
    fake.lists["'Entities'!A2:A3"] = [["Alice"]]
    plan = rb.Plan(
        request_id="r",
        legs=[rb.Leg("ss", "Tab", ["Bob"]), rb.Leg("ss", "Tab", ["Carol"])],
    )
    rb.check_legs(plan)
    assert "'Bob'" in plan.refused
    assert "'Carol'" not in plan.refused


def test_check_legs_warns_and_carries_on_when_the_column_is_not_strict(fake):
    fake.dv[("Tab", 0)] = _rule("=Entities!$A$2:$A$3", strict=False)
    fake.lists["'Entities'!A2:A3"] = [["Alice"]]
    plan = rb.Plan(request_id="r", legs=[rb.Leg("ss", "Tab", ["Bob"])])
    rb.check_legs(plan)
    assert plan.refused == ""
    assert len(plan.warnings) == 1


def test_the_rule_and_its_allowlist_are_read_once_per_handle_call(fake):
    fake.dv[("Tab", 0)] = _rule("=Entities!$A$2:$A$3")
    fake.lists["'Entities'!A2:A3"] = [["Alice"]]
    cache: dict = {}
    for _ in range(3):
        rb._column_rule("ss", "Tab", 0, cache)
        rb.check_leg(rb.Leg("ss", "Tab", ["Alice"]), cache)
    assert fake.dv_calls.count(("Tab", 0)) == 1
    assert fake.list_calls.count("'Entities'!A2:A3") == 1


class _GridFake(FakeSheets):
    """A sheets stand-in with NO shared helper, forcing the inline includeGridData read."""

    column_data_validation = None

    def __init__(self, payload):
        super().__init__()
        self.payload = payload
        self.grid_calls: list = []

    def sheets_service(self, key_path=None):
        outer = self

        class _Request:
            def execute(self):
                return outer.payload

        class _Spreadsheets:
            def get(self, **kwargs):
                outer.grid_calls.append(kwargs)
                return _Request()

        class _Service:
            def spreadsheets(self):
                return _Spreadsheets()

        return _Service()

    def quoted_prefix(self, name):
        return "'" + name + "'"


def test_the_inline_read_is_used_when_the_shared_helper_is_absent(monkeypatch):
    dv = _rule("=Entities!$A$2:$A$3", strict=True)
    grid = _GridFake({"sheets": [{"data": [{"rowData": [{"values": [{"dataValidation": dv}]}]}]}]})
    monkeypatch.setattr(rb, "sheets", grid)
    assert rb._column_data_validation("ss", "Tab", 1) is dv
    assert grid.grid_calls[0]["ranges"] == ["'Tab'!B:B"]
    assert grid.grid_calls[0]["includeGridData"] is True


def test_the_inline_read_returns_none_when_a_column_has_no_rule(monkeypatch):
    monkeypatch.setattr(
        rb, "sheets", _GridFake({"sheets": [{"data": [{"rowData": [{"values": [{}]}]}]}]})
    )
    assert rb._column_data_validation("ss", "Tab", 0) is None
    monkeypatch.setattr(rb, "sheets", _GridFake({}))
    assert rb._column_data_validation("ss", "Tab", 0) is None


# --- handle -----------------------------------------------------------------------


def test_handle_refuses_text_without_the_event_tag(fake):
    with pytest.raises(RuntimeError, match="no \\[REPACKAGING BATCH EVENT\\] tag"):
        rb.handle(_ctx(text="[SALES EVENT] nothing to do with batches"))


def test_handle_refuses_a_row_the_payload_cannot_decode(fake):
    with pytest.raises(RuntimeError, match="unusable row"):
        rb.handle(_ctx(text=_msg(request_id="req-1", b64="aGVsbG8=")))


def test_handle_refuses_a_batch_with_no_outputs(fake):
    with pytest.raises(RuntimeError, match="outputs\\[\\] is required"):
        rb.handle(_ctx(text=_msg(payload={"request_id": "req-1"})))


def test_handle_dry_run_reports_the_fan_out_and_writes_nothing(fake):
    plan = rb.handle(_ctx())
    assert plan.outcome == "DRY_RUN"
    assert len(plan.legs) == 2
    assert fake.appends == []
    assert fake.updates == []


def test_handle_dry_run_still_reports_a_strict_refusal(fake):
    fake.dv[(rb.CURRENCY_CREATION_TAB, 2)] = _rule("=Entities!$A$2:$A$3", strict=True)
    fake.lists["'Entities'!A2:A3"] = [["SOMETHING ELSE"]]
    plan = rb.handle(_ctx())
    assert rb.STRICT_COLON in plan.refused
    assert fake.appends == []


def test_handle_dry_run_warns_but_does_not_refuse_when_not_strict(fake):
    fake.dv[(rb.CURRENCY_CREATION_TAB, 2)] = _rule("=Entities!$A$2:$A$3", strict=False)
    fake.lists["'Entities'!A2:A3"] = [["SOMETHING ELSE"]]
    plan = rb.handle(_ctx())
    assert plan.refused == ""
    assert plan.warnings
    assert plan.outcome == "DRY_RUN"


def test_handle_write_mode_refuses_a_strict_mismatch(fake):
    fake.dv[(rb.CURRENCY_CREATION_TAB, 2)] = _rule("=Entities!$A$2:$A$3", strict=True)
    fake.lists["'Entities'!A2:A3"] = [["SOMETHING ELSE"]]
    with pytest.raises(RuntimeError, match="refusing to write"):
        rb.handle(_ctx(dry=False))
    assert fake.appends == []


def test_handle_write_mode_refuses_until_the_composition_publish_lands(fake):
    with pytest.raises(RuntimeError, match="composition JSON publish"):
        rb.handle(_ctx(dry=False))
    assert fake.appends == []
