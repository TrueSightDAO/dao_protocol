"""[KAN-284] [TREE PLANTING EVENT] native port -- parity with the Apps Script.

Parity source: ``processTreePlantingTelegramLogs`` in tokenomics
``google_app_scripts/1Jp8qNIBCZaRTlmOmbJoJmYnSFyXtQkUHP2Qv5uqKZpt0Ugo-e25nhASF/
process_tree_planting_telegram_logs.js``. The fake sheet layer holds the
``SunMint Tree Planting`` tab, so the tests assert the exact cells written.

Scope: the SunMint tab only (the CFR mirror is a separate flow / PR).
"""

from __future__ import annotations

import pytest

from truesight_dao_client.server.native import tree_planting as tp
from truesight_dao_client.server.native.base import IntakeMeta, NativeContext

HEADERS = [
    "Telegram Update ID",
    "Telegram Chatroom ID",
    "Telegram Chatroom Name",
    "Telegram Message ID",
    "Contributor Name",
    "Contribution Made",
    "Status date",
    "Telegram File IDs",
    "Photo of Tree Planted",
    "Submitted Name",
    "Latitude",
    "Longitude",
    "Status",
    "Specie",
    "GitHub Commit URL",
    "Cost of Tree",
    "Tree Planting Time",
    "Linked QR Code",
    "Linked At",
    "Plot ID",
    "Submission Source",
    "request_transaction_id",
    "my digital signature",
]

CHAT_HEADERS = [
    "Telegram Update ID",
    "Telegram Chatroom ID",
    "Telegram Chatroom Name",
    "Telegram Message ID",
    "Status date",
]

TXID = "pQAufohU9p6hdFih9XSyyEY4v70BkNK+28Dw/dZHgl0SbUgCQXFYZEXVacqJjzvi2sSflCfQBeJOtx"
SIG = "MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEA27CL2T7+75YfGbuYnwRubSfjYOxAQdBvzxs"
PHOTO_URL = "https://raw.githubusercontent.com/TrueSightDAO/sunmint/main/images/FILEID123.jpg"

EVENT = (
    "[TREE PLANTING EVENT]\n"
    "- Latitude: 44.560058\n"
    "- Longitude: -123.262181\n"
    "- Species: Cacao\n"
    "- Cost: 5\n"
    "- Planting Time: 20250711\n"
    "- Plot ID: PLOT-7\n"
    "- Submitted Name: Gary Teh\n"
    "- Handle: garyjob\n"
    f"- Photo URL: {PHOTO_URL}\n"
    "--------\n\n"
    f"My Digital Signature: {SIG}\n\n"
    f"Request Transaction ID: {TXID}\n"
)


class FakeSheets:
    """In-memory stand-in for sheets.base with the calls the flow uses."""

    def __init__(self):
        self.tab = [list(HEADERS)]
        self.chat = [
            list(CHAT_HEADERS),
            ["300", "2102593402", "trees", "171", "20250711"],
        ]
        self.appends = []
        self.updates = []
        self.header_cells = []

    quoted_prefix = staticmethod(lambda tab: f"'{tab}'")

    def get_values(self, sid, rng):
        if "SunMint Tree Planting" in rng:
            if rng.endswith("A2:A"):
                return [[r[0] if r else ""] for r in self.tab[1:]]
            return self.tab
        if "Telegram Chat Logs" in rng:
            return self.chat
        raise AssertionError(rng)

    def append_row_raw(self, sid, rng, row):
        self.appends.append((sid, rng, list(row)))
        self.tab.append(list(row))
        return {}

    def batch_update(self, sid, data):
        self.updates.append((sid, data))
        return {}

    def update_cell(self, sid, a1, value):
        self.header_cells.append((a1, value))
        return {}


@pytest.fixture
def fake(monkeypatch):
    f = FakeSheets()
    monkeypatch.setattr(tp, "sheets", f)
    return f


def _meta():
    return IntakeMeta(text=EVENT, update_id="Edgar_9001", message_id="171")


def _existing(cols):
    row = [""] * len(HEADERS)
    for idx, value in cols.items():
        row[int(idx)] = value
    return row


# --- parsing ---------------------------------------------------------------


def test_parse_full_event():
    p = tp.parse(EVENT)
    assert p.latitude == "44.560058"
    assert p.longitude == "-123.262181"
    assert p.species == "Cacao"
    assert p.cost == "5"
    assert p.planting_time == "20250711"
    assert p.plot_id == "PLOT-7"
    assert p.submitted_name == "Gary Teh"
    assert p.handle == "garyjob"
    assert p.photo_url == PHOTO_URL
    assert p.photo_filename == "FILEID123.jpg"
    assert p.request_transaction_id == TXID
    assert p.signature == SIG


def test_parse_defaults_when_fields_absent():
    p = tp.parse("[TREE PLANTING EVENT]\n- Latitude: 1.5\n")
    assert p.species == "Unknown"
    assert p.cost == "N/A"
    assert p.planting_time == "N/A"
    assert p.plot_id == ""
    assert p.longitude == "N/A"
    assert p.photo_filename == ""
    assert p.request_transaction_id == ""
    assert tp.has_evidence(p) is False


def test_coord_non_finite_becomes_na():
    p = tp.parse("- Latitude: Inf\n- Longitude: NaN\n- Latitude: abc\n")
    assert p.latitude == "N/A"
    assert p.longitude == "N/A"
    assert tp.has_evidence(p) is False


def test_filename_from_photo_url():
    assert tp.extract_filename_from_photo_url(f"- Photo URL: {PHOTO_URL}") == "FILEID123.jpg"
    assert tp.extract_filename_from_photo_url("- Photo URL: https://x/y.png\n") == "y.png"
    assert tp.extract_filename_from_photo_url("no photo here") == ""


# --- row assembly ----------------------------------------------------------


def test_build_plan_writes_the_apps_script_row_layout():
    chat = tp.ChatContext(chatroom_id="2102593402", chatroom_name="trees", status_date="20250711")
    plan = tp.build_plan(_meta(), EVENT, list(HEADERS), [list(HEADERS)], chat)
    assert len(plan.row) == 23
    assert plan.row[0] == "Edgar_9001"
    assert plan.row[1] == "2102593402"
    assert plan.row[2] == "trees"
    assert plan.row[3] == "171"
    assert plan.row[4] == "garyjob"
    assert plan.row[5] == EVENT
    assert plan.row[6] == "20250711"
    assert plan.row[7] == "FILEID123"
    assert plan.row[8] == PHOTO_URL
    assert plan.row[9] == "Gary Teh"
    assert plan.row[10] == "44.560058"
    assert plan.row[11] == "-123.262181"
    assert plan.row[12] == "NEW"
    assert plan.row[13] == "Cacao"
    assert plan.row[15] == "5"
    assert plan.row[16] == "20250711"
    assert plan.row[19] == "PLOT-7"
    assert plan.row[21] == TXID
    assert plan.row[22] == SIG
    assert plan.status == "NEW"
    assert plan.outcome == "recorded"
    assert plan.dedupe_hit == ""


def test_build_plan_marks_invalid_without_evidence():
    text = "[TREE PLANTING EVENT]\n- Latitude: 44.5\n"
    meta = IntakeMeta(text=text, update_id="Edgar_9002", message_id="172")
    plan = tp.build_plan(meta, text, list(HEADERS), [list(HEADERS)], tp.ChatContext())
    assert plan.status == "INVALID"
    assert plan.row[12] == "INVALID"
    assert plan.row[11] == "N/A"


def test_tx_and_sig_tail_pads_to_header_located_columns():
    tail = tp.tx_and_sig_tail(21, "TX", 22, "SIG")
    assert tail == ["", "TX", "SIG"]
    assert tp.tx_and_sig_tail(-1, "TX", -1, "SIG") == []
    assert tp.tx_and_sig_tail(0, "TX", 0, "SIG") == []


def test_col_letter():
    assert tp._col_letter(0) == "A"
    assert tp._col_letter(21) == "V"
    assert tp._col_letter(25) == "Z"
    assert tp._col_letter(26) == "AA"


# --- the cron's three dedupe belts -----------------------------------------


@pytest.mark.parametrize(
    "cols,expected",
    [
        ({21: TXID}, "txid"),
        ({3: "171"}, "message_id"),
        ({7: "FILEID123"}, "file_id"),
    ],
)
def test_build_plan_reports_the_dedupe_hit(cols, expected):
    rows = [list(HEADERS), _existing(cols)]
    plan = tp.build_plan(_meta(), EVENT, list(HEADERS), rows, tp.ChatContext())
    assert plan.dedupe_hit == expected
    assert plan.outcome == f"skipped: duplicate ({expected})"


def test_build_plan_ignores_its_own_claim_stub():
    stub = _existing({0: "Edgar_9001", 3: "171", 7: "FILEID123", 21: TXID})
    rows = [list(HEADERS), stub]
    plan = tp.build_plan(_meta(), EVENT, list(HEADERS), rows, tp.ChatContext())
    assert plan.dedupe_hit == ""
    assert plan.outcome == "recorded"


def test_dedupe_key_is_the_signed_request_transaction_id():
    assert tp.dedupe_key(EVENT) == TXID
    assert tp.dedupe_key("[TREE PLANTING EVENT]") == ""


# --- claim / complete / release --------------------------------------------


def test_claim_appends_the_stub_carrying_the_cron_markers(fake):
    tp.claim(_meta())
    sid, rng, row = fake.appends[0]
    assert sid == tp.OPS_SHEET_ID
    assert rng == "'SunMint Tree Planting'!A:W"
    assert len(row) == len(HEADERS)
    assert row[0] == "Edgar_9001"
    assert row[3] == "171"
    assert row[12] == tp.CLAIMED_STATUS
    assert row[21] == TXID


def test_handle_dry_run_writes_nothing(fake):
    ctx = NativeContext(text=EVENT, flow=tp.FLOW, mode="shadow", dry_run=True, intake=_meta())
    plan = tp.handle(ctx)
    assert plan.status == "NEW"
    assert fake.updates == []
    assert fake.appends == []


def test_handle_completes_the_claim_row(fake):
    tp.claim(_meta())
    ctx = NativeContext(text=EVENT, flow=tp.FLOW, mode="on", dry_run=False, intake=_meta())
    plan = tp.handle(ctx)
    assert plan.outcome == "recorded"
    sid, data = fake.updates[0]
    assert sid == tp.OPS_SHEET_ID
    assert len(data) == 1
    assert data[0]["range"] == "'SunMint Tree Planting'!A2:X2"
    values = data[0]["values"][0]
    assert values[1] == "2102593402"
    assert values[2] == "trees"
    assert values[6] == "20250711"
    assert values[12] == "NEW"
    assert values[-1] == tp.PROCESSED_BY
    assert fake.header_cells == [("'SunMint Tree Planting'!X1", tp.PROCESSED_BY_HEADER)]


def test_handle_does_not_write_a_duplicate(fake):
    fake.tab.append(_existing({21: TXID}))
    tp.claim(_meta())
    ctx = NativeContext(text=EVENT, flow=tp.FLOW, mode="on", dry_run=False, intake=_meta())
    plan = tp.handle(ctx)
    assert plan.dedupe_hit == "txid"
    assert fake.updates == []


def test_handle_raises_when_the_claim_row_vanished(fake):
    ctx = NativeContext(text=EVENT, flow=tp.FLOW, mode="on", dry_run=False, intake=_meta())
    with pytest.raises(RuntimeError):
        tp.handle(ctx)


def test_handle_when_processed_by_column_already_exists(fake):
    fake.tab[0].append(tp.PROCESSED_BY_HEADER)
    tp.claim(_meta())
    ctx = NativeContext(text=EVENT, flow=tp.FLOW, mode="on", dry_run=False, intake=_meta())
    tp.handle(ctx)
    assert fake.header_cells == []
    assert fake.updates[0][1][0]["range"] == "'SunMint Tree Planting'!A2:X2"


def test_release_blanks_the_markers(fake):
    tp.claim(_meta())
    tp.release(_meta())
    sid, data = fake.updates[0]
    assert sid == tp.OPS_SHEET_ID
    ranges = [d["range"] for d in data]
    assert "'SunMint Tree Planting'!A2" in ranges
    assert "'SunMint Tree Planting'!D2" in ranges
    assert "'SunMint Tree Planting'!M2" in ranges
    assert "'SunMint Tree Planting'!V2" in ranges
    assert any(d["values"][0][0] == tp.RELEASED_STATUS for d in data)


def test_release_without_a_claim_row_is_a_noop(fake):
    tp.release(IntakeMeta(text=EVENT, update_id="nope", message_id="999"))
    assert fake.updates == []
    tp.release(IntakeMeta(text=EVENT, update_id="", message_id=""))
    assert fake.updates == []


# --- registration ----------------------------------------------------------


def test_spec_is_registered_with_the_gas_action_it_replaces():
    assert tp.SPEC.name == "tree_planting"
    assert tp.SPEC.event_tags == ("[TREE PLANTING EVENT]",)
    assert tp.SPEC.replaces_actions == ("processTreePlantingTelegramLogs",)
    assert tp.SPEC.spreadsheet_id == tp.OPS_SHEET_ID
    assert tp.SPEC.claim is tp.claim
    assert tp.SPEC.release is tp.release
    assert tp.SPEC.handler is tp.handle


# --- coverage: the defensive branches --------------------------------------


def test_coord_non_numeric_becomes_na():
    p = tp.parse("- Latitude: abc\n- Longitude: 1.5\n")
    assert p.latitude == "N/A"
    assert p.longitude == "1.5"


def test_header_and_rows_handles_an_empty_tab(fake):
    fake.tab = []
    assert tp._header_and_rows() == ([], [])


def test_find_row_scans_bottom_up_over_non_matching_rows(fake):
    fake.tab.append(_existing({0: "Edgar_9001", 12: tp.CLAIMED_STATUS}))
    fake.tab.append(_existing({0: "Edgar_9002"}))
    assert tp._find_row("Edgar_9001") == 2


def test_chat_context_without_a_message_id(fake):
    assert tp._chat_context("").chatroom_id == ""


def test_chat_context_requires_an_intake_row(fake):
    fake.chat = [list(CHAT_HEADERS)]
    assert tp._chat_context("171").chatroom_id == ""


def test_chat_context_falls_back_to_the_message_id_column(fake):
    fake.chat[0] = [
        "Telegram Update ID",
        "Telegram Chatroom ID",
        "Telegram Chatroom Name",
        "whatever",
    ]
    ctx = tp._chat_context("171")
    assert ctx.chatroom_id == "2102593402"


def test_chat_context_skips_rows_for_other_messages(fake):
    fake.chat.append(["301", "999999", "other", "999", "20250712"])
    ctx = tp._chat_context("171")
    assert ctx.chatroom_id == "2102593402"
    assert ctx.chatroom_name == "trees"


def test_chat_context_when_no_row_matches(fake):
    assert tp._chat_context("999").chatroom_id == ""


def test_seen_belts_without_a_tx_column():
    rows = [_existing({3: "171", 7: "FILEID123"})]
    seen_tx, seen_msg, seen_file = tp._seen_belts(rows, -1, "")
    assert seen_tx == set()
    assert seen_msg == {"171"}
    assert seen_file == {"FILEID123"}


def test_claim_without_a_request_transaction_id_column(fake):
    fake.tab[0] = [h for h in HEADERS if h != "request_transaction_id"]
    tp.claim(_meta())
    _sid, _rng, row = fake.appends[0]
    assert row[0] == "Edgar_9001"
    assert row[3] == "171"
    assert row[12] == tp.CLAIMED_STATUS


def test_claim_with_an_unsigned_payload_leaves_the_tx_cell_blank(fake):
    text = "[TREE PLANTING EVENT]\n- Latitude: 44.5\n"
    tp.claim(IntakeMeta(text=text, update_id="Edgar_9003", message_id="173"))
    _sid, _rng, row = fake.appends[0]
    assert row[0] == "Edgar_9003"
    assert row[21] == ""


def test_release_without_a_request_transaction_id_column(fake):
    fake.tab[0] = [h for h in HEADERS if h != "request_transaction_id"]
    tp.claim(_meta())
    tp.release(_meta())
    _sid, data = fake.updates[0]
    assert [d["range"] for d in data] == [
        "'SunMint Tree Planting'!A2",
        "'SunMint Tree Planting'!D2",
        "'SunMint Tree Planting'!M2",
    ]
