"""[KAN-284] [TREE PLANTING EVENT] native port -- parity with the Apps Script.

Every expectation is taken from process_tree_planting_telegram_logs.js (tokenomics)
and process_cfr_program_submission_telegram_logs.js. The sheet layer is a fake
holding the tabs the flow touches, so the tests assert the exact cells written.
"""

from __future__ import annotations

import base64

import pytest

from truesight_dao_client.server.native import base, tree_planting as tp
from truesight_dao_client.server.native.base import IntakeMeta, NativeContext

CHAT_HEADERS = ["h"] * 16
SUNMINT_HEADERS = [
    "Timestamp",
    "Chat ID",
    "Chat Name",
    "Telegram Message ID",
    "Contributor Handle",
    "Contribution Made",
    "Status Date",
    "Telegram File IDs",
    "Photo of Tree Planted",
    "Contributor Name",
    "Latitude",
    "Longitude",
    "Status",
    "Species",
    "GitHub Commit URL",
    "Cost",
    "Planting Time",
    "Linked QR Code",
    "Linked At",
    "Plot ID",
    "Submission Source",
    "request_transaction_id",
    "Digital Signature",
    "Payment Event Ref",
]
OFFCHAIN_HEADERS = ["Date", "Description", "DAO Member Name", "Amount", "Inventory Type"]
RECEIPTS_HEADERS = ["h"] * 8
CONTRIB_HEADERS = ["Name", "b", "c", "d", "Digital Signature"]
CFR_HEADERS = ["h"] * 10 + ["request_transaction_id"]  # col K

# A REAL base64 public key: pk_hash() returns '' on a decode error (by
# design -- a malformed signature must not break ingest), so a fake
# non-base64 string silently disables every pk- assertion.
SIG = base64.b64encode(bytes(range(64))).decode()

PLANTING_TEXT = "\n".join(
    [
        "[TREE PLANTING EVENT]",
        "- Latitude: -1.4567",
        "- Longitude: -48.4321",
        "- Species: Cacao",
        "- Cost: 25",
        "- Planting Time: 2026-12-01",
        "- Plot ID: PLOT-9",
        "- Photo URL: https://github.com/TrueSightDAO/sunmint/blob/main/images/ABC.jpg",
        "- Request Transaction ID: e5f6txid",
        f"My Digital Signature: {SIG}",
        "--------",
    ]
)


CHAT_MESSAGE_ID = 3  # D
CHAT_CONTRIB_HANDLE = 4  # E
CHAT_CONTRIBUTION = 6  # G
CHAT_STATUS_DATE = 11  # L
CHAT_FILE_IDS = 14  # O


def _chat_row(update_id="Edgar_u_1", message_id="Edgar_m_1", file_ids="", contrib=""):
    row = [""] * 16
    row[0] = update_id
    row[1] = "-1003919341801"
    row[2] = "TrueSight"
    row[3] = message_id
    row[4] = "@farmer"
    row[6] = contrib
    row[11] = "20261201"
    row[14] = file_ids
    row[15] = "2026-12-01"
    return row


class FakeSheets:
    """In-memory stand-in for sheets.base with the calls this flow uses."""

    def __init__(self):
        self.chat = [CHAT_HEADERS, _chat_row(contrib=PLANTING_TEXT)]
        self.sunmint = [SUNMINT_HEADERS]
        self.offchain = [OFFCHAIN_HEADERS]
        self.receipts = [RECEIPTS_HEADERS]
        self.contribs = [CONTRIB_HEADERS, ["Gary Teh", "", "", "", SIG]]
        self.cfr = [CFR_HEADERS]
        self.updates: list = []
        self.sids: list = []
        self.keys: list = []  # (range, key_path) for every call

    def get_values(self, sid, rng, key_path=None):
        self.sids.append(sid)
        self.keys.append((rng, key_path))
        # A single-cell read ("'Tab'!X1:X1") must return just that cell, the way
        # the real API does -- otherwise a header probe reads row 1 col A and
        # thinks a blank column already has a header.
        if "!" in rng and ":" in rng.split("!")[1]:
            cells = rng.split("!")[1].split(":")
            if len(cells) == 2 and cells[0] == cells[1] and cells[0][-1].isdigit():
                col, row = cells[0][:-1], int(cells[0][-1:])
                tab = rng.split("!")[0].strip("'")
                body = self._tab(tab)
                idx = 0
                for ch in col:
                    idx = idx * 26 + (ord(ch) - ord("A") + 1)
                idx -= 1
                if row - 1 < len(body) and idx < len(body[row - 1]):
                    return [[body[row - 1][idx]]]
                return [[""]]
        if "Telegram Chat Logs" in rng:
            return self.chat
        if "SunMint Tree Planting" in rng:
            # a COLUMN read (the claim-stub lookup): the real API returns one
            # cell per row from row 2, not the whole tab
            if rng.endswith("A2:A"):
                return [[r[0] if r else ""] for r in self.sunmint[1:]]
            return self.sunmint
        if "offchain transactions" in rng:
            return self.offchain
        if "Asset Receipts" in rng:
            return self.receipts
        if "Contributors Digital Signatures" in rng:
            return self.contribs
        if "'tree planting'" in rng:
            return self.cfr
        raise AssertionError(rng)

    def _tab(self, tab):
        return {
            "Telegram Chat Logs": self.chat,
            "SunMint Tree Planting": self.sunmint,
            "offchain transactions": self.offchain,
            "Asset Receipts": self.receipts,
            "Contributors Digital Signatures": self.contribs,
            "tree planting": self.cfr,
        }[tab]

    def append_row(self, sid, rng, row, key_path=None):
        self.sids.append(sid)
        self.keys.append((rng, key_path))
        if "SunMint Tree Planting" in rng:
            self.sunmint.append(list(row))
        elif "offchain transactions" in rng:
            self.offchain.append(list(row))
        elif "'tree planting'" in rng:
            self.cfr.append(list(row))
        else:
            raise AssertionError(rng)
        return {}

    def _grid_for(self, rng):
        """The list backing the tab a range names -- so a batch_update can APPLY."""
        if "SunMint Tree Planting" in rng:
            return self.sunmint
        if "Telegram Chat Logs" in rng:
            return self.chat
        if "'tree planting'" in rng:
            return self.cfr
        raise AssertionError(rng)

    def batch_update(self, sid, data, key_path=None):
        """Record the payload AND apply it, the way the real API does -- a test
        that reads the grid after a write is otherwise only testing this fake."""
        self.updates.append((sid, data))
        self.keys.extend((d["range"], key_path) for d in data)
        for item in data:
            rng = item["range"]
            grid = self._grid_for(rng)
            # only the START cell names the origin -- A2:W2 must resolve to
            # row 2, not to "22"
            head = rng.split("!")[1].split(":")[0]
            letters = "".join(ch for ch in head if ch.isalpha())
            col = 0
            for ch in letters:
                col = col * 26 + (ord(ch) - 64)
            row = int("".join(ch for ch in head if ch.isdigit()))
            while len(grid) < row:
                grid.append([])
            for offset, values in enumerate(item["values"]):
                target = grid[row - 1 + offset]
                while len(target) < col - 1 + len(values):
                    target.append("")
                for ci, value in enumerate(values):
                    target[col - 1 + ci] = value
        return {}

    def update_cell(self, sid, rng, value):
        self.updates.append((sid, [{"range": rng, "values": [[value]]}]))
        return {}

    def cells(self, tab):
        return {
            d["range"].split("!")[1]: d["values"][0][0]
            for _, data in self.updates
            for d in data
            if tab in d["range"]
        }


@pytest.fixture
def fake(monkeypatch):
    f = FakeSheets()
    monkeypatch.setattr(tp, "sheets", f)
    monkeypatch.setattr(tp, "upload_photo", lambda *a, **k: "https://commit/url")
    monkeypatch.setattr(tp, "notify", lambda *a, **k: None)
    monkeypatch.delenv(tp.CFR_SPREADSHEET_ENV, raising=False)
    monkeypatch.delenv(tp.CFR_SA_JSON_ENV, raising=False)
    return f


@pytest.fixture
def raw_sheets(monkeypatch):
    """FakeSheets WITHOUT the notify/upload_photo stubs.

    The `fake` fixture replaces those two with lambdas so the flow tests can
    assert on the calls; a test that wants to exercise the REAL function bodies
    (the requests calls) must not have them stubbed out.
    """
    f = FakeSheets()
    monkeypatch.setattr(tp, "sheets", f)
    monkeypatch.delenv(tp.CFR_SPREADSHEET_ENV, raising=False)
    monkeypatch.delenv(tp.CFR_SA_JSON_ENV, raising=False)
    return f


META = IntakeMeta(text="", update_id="Edgar_u_1", message_id="Edgar_m_1")


def _ctx(text=PLANTING_TEXT, dry=False, intake=META):
    return NativeContext(
        text=text, flow=tp.FLOW, mode="shadow" if dry else "on", dry_run=dry, intake=intake
    )


# --- registration ---------------------------------------------------------------


def test_flow_registered_and_replaces_BOTH_gas_actions():
    """Both targets: the SunMint tab AND the CFR mirror. Dropping the second, or
    replacing only one action, would leave a half-dark pipeline."""
    assert tp.SPEC.event_tags == ("[TREE PLANTING EVENT]",)
    assert tp.SPEC.replaces_actions == (
        "processTreePlantingTelegramLogs",
        "processCfrProgramSubmissionsFromTelegramChatLogs",
    )
    assert tp.SPEC.claim is tp.claim and tp.SPEC.release is tp.release
    assert tp.SPEC.seen is tp.is_seen
    assert base.REGISTRY.get("tree_planting", tp.SPEC) is tp.SPEC


def test_registry_keeps_the_qr_update_flow_intact():
    assert base.REGISTRY.get("qr_code_update") is not tp.SPEC
    assert "tree_planting" in base.REGISTRY


# --- parse ----------------------------------------------------------------------


def test_parse_all_fields():
    p = tp.parse(PLANTING_TEXT)
    assert p.latitude == "-1.4567"
    assert p.longitude == "-48.4321"
    assert p.species == "Cacao"
    assert p.cost == "25"
    assert p.planting_time == "2026-12-01"
    assert p.plot_id == "PLOT-9"
    assert p.request_tx_id == "e5f6txid"
    assert p.public_signature == SIG
    assert p.status == tp.STATUS_NEW
    assert p.photo_url.endswith("ABC.jpg")


def test_evidence_gate_missing_latitude_is_invalid():
    text = PLANTING_TEXT.replace("- Latitude: -1.4567", "- Latitude: ")
    assert tp.parse(text).status == tp.STATUS_INVALID


def test_evidence_gate_blank_coord_does_not_slip_through():
    """A blank "- Latitude: " line yields "\\r" after a \\r\\n split -- truthy, so
    without the isFinite() check the tree lands NEW with an invisible CR
    (registry row 1406, 2026-12-17)."""
    text = "\r\n".join(PLANTING_TEXT.split("\n")).replace("- Latitude: -1.4567", "- Latitude: ")
    p = tp.parse(text)
    assert p.latitude == tp.NA
    assert p.status == tp.STATUS_INVALID


def test_evidence_gate_non_numeric_coord_is_invalid():
    text = PLANTING_TEXT.replace("- Latitude: -1.4567", "- Latitude: north-ish")
    assert tp.parse(text).latitude == tp.NA
    assert tp.parse(text).status == tp.STATUS_INVALID


def test_evidence_gate_missing_photo_is_invalid():
    text = PLANTING_TEXT.replace(
        "- Photo URL: https://github.com/TrueSightDAO/sunmint/blob/main/images/ABC.jpg", ""
    )
    assert tp.parse(text).status == tp.STATUS_INVALID


def test_parse_defaults_species_unknown_and_cost_na():
    text = "[TREE PLANTING EVENT]\n- Latitude: 1\n- Longitude: 2\n- Photo URL: http://x/a.jpg"
    p = tp.parse(text)
    assert p.species == tp.UNKNOWN
    assert p.cost == tp.NA
    assert p.planting_time == tp.NA


def test_photo_filename_falls_back_to_empty_when_not_a_recognised_extension():
    assert tp.photo_filename("https://x/img/one.png") == "one.png"
    assert tp.photo_filename("https://x/img/one.bmp") == ""


# --- the row contract -----------------------------------------------------------


def test_build_row_column_by_column(fake):
    chat = fake.chat[1]
    parsed = tp.parse(fake.chat[1][6])
    row = tp.build_row(chat, parsed, "Gary Teh", parsed.photo_url, "FILE_1", "https://commit")
    assert len(row) == 23
    assert row[tp.COL_UPDATE_ID] == "Edgar_u_1"
    assert row[tp.COL_MESSAGE_ID] == "Edgar_m_1"
    assert row[tp.COL_CONTRIB_HANDLE] == "@farmer"
    assert row[tp.COL_STATUS_DATE] == "20261201"  # copied from chat col L, NOT stamped
    assert row[tp.COL_FILE_IDS] == "FILE_1"
    assert row[tp.COL_CONTRIBUTOR_NAME] == "Gary Teh"
    assert row[tp.COL_LATITUDE] == "-1.4567"
    assert row[tp.COL_STATUS] == tp.STATUS_NEW
    assert row[tp.COL_SPECIES] == "Cacao"
    assert row[tp.COL_COMMIT_URL] == "https://commit"
    assert row[tp.COL_PLOT_ID] == "PLOT-9"
    # R/S belong to the link handler; U to the CFR work.
    assert row[tp.COL_LINKED_QR] == "" and row[tp.COL_LINKED_AT] == ""
    assert row[tp.COL_SUBMISSION_SOURCE] == ""
    assert row[tp.COL_REQUEST_TX] == "e5f6txid"
    assert row[tp.COL_SIGNATURE] == SIG


def test_build_row_sets_commit_url_placeholder_as_NA_when_blank(fake):
    chat = fake.chat[1]
    parsed = tp.parse(chat[6])
    row = tp.build_row(chat, parsed, "Gary Teh", parsed.photo_url, "F", tp.NA)
    assert row[tp.COL_COMMIT_URL] == tp.NA


# --- dedupe ---------------------------------------------------------------------


def test_is_seen_is_keyed_on_the_signed_transaction_id_not_transport_ids(fake):
    assert tp.is_seen(PLANTING_TEXT) is False
    fake.sunmint.append([""] * 23)
    fake.sunmint[1][tp.COL_REQUEST_TX] = "e5f6txid"
    assert tp.is_seen(PLANTING_TEXT) is True


def test_message_id_alone_is_not_the_dedupe_key(fake):
    """The Apps Script's message-id guard has already mis-fired once in
    production (live row 36: col A ..._082 vs col D ..._081)."""
    fake.sunmint.append([""] * 23)
    fake.sunmint[1][tp.COL_MESSAGE_ID] = "Edgar_m_1"
    assert tp.is_seen(PLANTING_TEXT) is False


def test_dedupe_key_is_the_txid(fake):
    assert tp.dedupe_key(PLANTING_TEXT) == "e5f6txid"


def test_already_seen_txid_appends_nothing(fake):
    fake.sunmint.append([""] * 23)
    fake.sunmint[1][tp.COL_REQUEST_TX] = "e5f6txid"
    plan = tp.handle(_ctx())
    assert plan.reason == "request_transaction_id already processed"
    assert len(fake.sunmint) == 2


def test_in_run_dedupe_pushes_inside_the_per_file_loop(fake):
    """The Apps Script pushes into processedFileIds INSIDE the loop, so a file id
    reused by a later source row in the same run cannot append twice."""
    fake.chat[1][CHAT_FILE_IDS] = "FILE_1,FILE_1,FILE_2"
    plan = tp.handle(_ctx())
    assert len(plan.rows) == 2
    assert [r["file_id"] for r in plan.rows] == ["FILE_1", "FILE_2"]


def test_file_id_already_on_the_tab_is_skipped(fake):
    fake.sunmint.append([""] * 23)
    fake.sunmint[1][tp.COL_FILE_IDS] = "FILE_1"
    fake.chat[1][CHAT_FILE_IDS] = "FILE_1,FILE_2"
    plan = tp.handle(_ctx())
    assert [r["file_id"] for r in plan.rows] == ["FILE_2"]


# --- the handler: one row per attached file -------------------------------------


def test_one_sunmint_row_per_attached_file(fake):
    fake.chat[1][CHAT_FILE_IDS] = "FILE_1,FILE_2,FILE_3"
    plan = tp.handle(_ctx())
    assert len(plan.rows) == 3
    assert len(fake.sunmint) == 4  # header + 3


def test_planting_with_no_file_uses_the_previous_chat_row_file(fake):
    """Real rows carry fileIds = N/A, so this is the branch production runs."""
    fake.chat.append(_chat_row(update_id="Edgar_u_2", message_id="Edgar_m_2", file_ids="FILE_P"))
    fake.chat[1][CHAT_CONTRIBUTION] = "something non-planting"
    fake.chat.append(
        _chat_row(update_id="Edgar_u_3", message_id="Edgar_m_3", contrib=PLANTING_TEXT)
    )
    plan = tp.build_plan(
        NativeContext(
            text=PLANTING_TEXT,
            flow=tp.FLOW,
            mode="on",
            dry_run=False,
            intake=IntakeMeta(text="", update_id="Edgar_u_3", message_id="Edgar_m_3"),
        )
    )
    assert plan.rows[0]["file_id"] == "FILE_P"


def test_previous_row_with_a_contribution_does_not_donate_its_file(fake):
    fake.chat.append(
        _chat_row(update_id="Edgar_u_2", message_id="Edgar_m_2", file_ids="FILE_OTHER")
    )
    fake.chat[1][CHAT_FILE_IDS] = ""
    plan = tp.handle(_ctx())
    assert plan.rows[0]["file_id"] == tp.NA


# --- shadow mode ----------------------------------------------------------------


def test_shadow_mode_writes_nothing_and_returns_a_plan(fake):
    plan = tp.handle(_ctx(dry=True))
    assert plan.rows and plan.rows[0]["values"][tp.COL_LATITUDE] == "-1.4567"
    assert len(fake.sunmint) == 1 and len(fake.offchain) == 1
    assert fake.updates == []


def test_shadow_plan_marks_the_photo_as_not_uploaded(fake):
    fake.chat[1][CHAT_FILE_IDS] = "FILE_1"  # no file -> no upload to mark
    plan = tp.handle(_ctx(dry=True))
    assert plan.rows[0]["commit_url"] == tp.SHADOW_NO_UPLOAD


def test_non_planting_text_is_declined(fake):
    plan = tp.handle(_ctx(text="[SALES EVENT]\n- Item: cacao"))
    assert plan.reason == "not a tree planting event"
    assert plan.rows == ()


# --- reconciliation -------------------------------------------------------------


def test_reconcile_path_b_when_no_open_purchase_balance(fake):
    tp.handle(_ctx())
    assert len(fake.offchain) == 2  # header + the liability row
    row = fake.offchain[1]
    assert row[4] == tp.RECON_TO_BE_PAID_LITERAL
    assert float(row[3]) == 1
    assert "SunMint Tree Planting row 2" in row[1]


def test_reconcile_path_a_fifo_consumes_the_open_balance(fake):
    fake.offchain.append(["20261101", "bought", "Gary Teh", 2, tp.RECON_PURCHASED_LITERAL])
    fake.receipts.append(["Edgar_receipt", "", "", "", "", "2", "N"])
    tp.handle(_ctx())
    literals = [r[4] for r in fake.offchain[2:]]
    assert tp.RECON_PURCHASED_LITERAL in literals
    assert tp.RECON_PLANTED_UNASSIGNED_LITERAL in literals
    desc = fake.offchain[2][1]
    assert "against purchase" in desc and "[ASSET RECEIPT EVENT]" in desc


def test_reconcile_is_idempotent_via_the_row_number_marker(fake):
    fake.offchain.append(["20261101", "bought", "Gary Teh", 2, tp.RECON_PURCHASED_LITERAL])
    tp.handle(_ctx())
    before = len(fake.offchain)
    assert tp.reconcile(tp.OPS_SHEET_ID, "Gary Teh", 2, False)["booked"] is False
    assert len(fake.offchain) == before


def test_reconcile_is_skipped_for_an_invalid_planting(fake):
    text = PLANTING_TEXT.replace("- Latitude: -1.4567", "- Latitude: ")
    fake.chat[1][CHAT_CONTRIBUTION] = text
    tp.handle(_ctx(text=text))
    assert len(fake.offchain) == 1


def test_reconcile_books_under_the_cfr_program_account_when_unsigned(fake):
    text = PLANTING_TEXT.replace(f"My Digital Signature: {SIG}", "")
    text = text.replace("--------", "- Submission Source: https://cfr.truesight.me/x\n--------")
    fake.chat[1][CHAT_CONTRIBUTION] = text
    tp.handle(_ctx(text=text))
    assert fake.offchain[1][2] == tp.RECON_CFR_PROGRAM_ACCOUNT


def test_writes_never_go_past_col_W_and_never_touch_the_submission_source_col(fake):
    """No new sheet columns without Gary's OK.

    The Apps Script also cites the settlement in the SunMint row's "Payment
    Event Ref" cell -- col U, whose live header is "Submission Source", a column
    the CFR work owns. That collision belongs to the payout flow, not here:
    this port writes A..W only."""
    fake.offchain.append(["20261101", "bought", "Gary Teh", 2, tp.RECON_PURCHASED_LITERAL])
    fake.receipts.append(["Edgar_receipt", "", "", "", "", "2", "N"])
    tp.handle(_ctx())
    written = fake.cells(tp.SUNMINT_TAB)
    idx = {}
    for key in written:
        n = 0
        for ch in key.rstrip("0123456789"):
            n = n * 26 + (ord(ch) - 64)
        idx[key] = n - 1
    assert not [k for k, v in idx.items() if v > 22], written  # W is the last column
    assert not [k for k, v in idx.items() if v == 20], written  # never col U
    assert not hasattr(tp, "set_payment_event_ref")
    assert not hasattr(tp, "COL_PAYMENT_EVENT_REF")


def test_reconcile_skips_an_unverified_contributor(fake):
    fake.contribs = [CONTRIB_HEADERS]
    result = tp.reconcile(tp.OPS_SHEET_ID, tp.UNKNOWN, 2, False)
    assert result == {"booked": False, "reason": "no verified contributor name"}


# --- the CFR claim marker (the SECOND cron's own belts) -----------------------

CFR_TEXT = PLANTING_TEXT.replace(
    "--------", "- Submission Source: https://cfr.truesight.me/x\n--------"
)


def _cfr_meta(text=CFR_TEXT, update_id="Edgar_u_1"):
    return IntakeMeta(text=text, update_id=update_id, message_id="Edgar_m_1")


def test_cfr_claim_stub_is_a_no_op_without_the_cfr_sheet_id(fake):
    """No id means there is nowhere to write, so the CFR cron simply keeps the
    event -- we must not fail the request or write to the wrong sheet."""
    tp.claim_cfr(_cfr_meta())
    assert len(fake.cfr) == 1


def test_cfr_claim_stub_is_a_no_op_for_a_non_cfr_origin(fake, monkeypatch):
    """The SS11.5 attribution gate: a public SunMint planting must never be
    copied into the private `cfr program` sheet."""
    monkeypatch.setenv(tp.CFR_SPREADSHEET_ENV, "cfr-sheet")
    tp.claim_cfr(_cfr_meta(text=PLANTING_TEXT))
    assert len(fake.cfr) == 1


def test_cfr_claim_stub_carries_that_crons_own_two_belts(fake, monkeypatch):
    """The CFR cron never reads the SunMint tab -- it dedupes on B
    (telegram_update_id) and K (request_transaction_id) of its OWN tab, so the
    SunMint claim alone leaves the second target open."""
    monkeypatch.setenv(tp.CFR_SPREADSHEET_ENV, "cfr-sheet")
    tp.claim_cfr(_cfr_meta())
    stub = fake.cfr[-1]
    assert len(stub) == tp.CFR_TREE_WIDTH
    assert stub[tp.CFR_COL_UPDATE_ID] == "Edgar_u_1"
    assert stub[tp.CFR_COL_STATUS] == tp.CFR_CLAIMED_BY
    assert stub[tp.CFR_COL_TX] == "e5f6txid"


def test_a_cfr_claim_stub_never_makes_its_own_event_look_mirrored(fake, monkeypatch):
    """Same self-DoS as the SunMint belts: the stub carries this txid on the tab
    cfr_seen_tx reads, so without the exclusion the mirror would report
    'already mirrored' and the CFR row would never land."""
    monkeypatch.setenv(tp.CFR_SPREADSHEET_ENV, "cfr-sheet")
    tp.claim_cfr(_cfr_meta())
    assert tp.cfr_seen_tx("cfr-sheet", "e5f6txid") is False


def test_mirror_completes_the_cfr_stub_in_place(fake, monkeypatch):
    """Appending beside the stub would leave two rows sharing one txid on the
    tab the CFR cron dedupes against."""
    monkeypatch.setenv(tp.CFR_SPREADSHEET_ENV, "cfr-sheet")
    tp.claim_cfr(_cfr_meta())
    assert len(fake.cfr) == 2
    assert tp.mirror_cfr(fake.chat[1], tp.parse(CFR_TEXT), "Edgar_u_1") is True
    assert len(fake.cfr) == 2  # completed, not duplicated
    assert fake.cfr[1][tp.CFR_COL_STATUS] == tp.CFR_STATUS_RECORDED
    ranges = [d["range"] for _, data in fake.updates for d in data]
    assert any(r.endswith("!A2:K2") for r in ranges)


def test_cfr_stub_row_is_none_for_a_blank_update_id(fake, monkeypatch):
    monkeypatch.setenv(tp.CFR_SPREADSHEET_ENV, "cfr-sheet")
    tp.claim_cfr(_cfr_meta())
    assert tp._cfr_stub_row("cfr-sheet", "") is None
    assert tp._cfr_stub_row("cfr-sheet", "   ") is None


def test_cfr_stub_row_only_matches_our_own_marker(fake, monkeypatch):
    """A RECORDED row for the same update id is somebody else's work -- the
    mirror must not overwrite it."""
    monkeypatch.setenv(tp.CFR_SPREADSHEET_ENV, "cfr-sheet")
    fake.cfr.append(["", "some_other_update", "", "", "", "", "", "", "", "RECORDED", "tx-a"])
    fake.cfr.append(["", "Edgar_u_1", "", "", "", "", "", "", "", "RECORDED", "tx-b"])
    assert tp._cfr_stub_row("cfr-sheet", "Edgar_u_1") is None
    tp.claim_cfr(_cfr_meta())
    assert tp._cfr_stub_row("cfr-sheet", "Edgar_u_1") == 4


def test_release_cfr_blanks_both_cfr_belts(fake, monkeypatch):
    """Released, the CFR cron picks the event up again -- both of its belts must
    be clear or it keeps skipping."""
    monkeypatch.setenv(tp.CFR_SPREADSHEET_ENV, "cfr-sheet")
    tp.claim_cfr(_cfr_meta())
    tp.release_cfr("Edgar_u_1")
    written = fake.cells(tp.CFR_TAB)
    assert written["B2"] == ""
    assert written["K2"] == ""
    assert written["J2"] == tp.CFR_RELEASED_BY


def test_release_cfr_is_a_no_op_without_a_sheet_id_or_a_stub(fake, monkeypatch):
    tp.release_cfr("Edgar_u_1")  # no env -> nothing to release
    monkeypatch.setenv(tp.CFR_SPREADSHEET_ENV, "cfr-sheet")
    tp.release_cfr("nope")  # env set, no stub for that update id
    assert fake.updates == []


def test_a_claim_survives_a_failing_cfr_stub(fake, monkeypatch):
    """The SunMint claim has already landed; an unclaimable CFR tab only means
    that cron still owns the CFR row -- never fail the request over it."""

    def boom(*a, **k):
        raise RuntimeError("cfr down")

    monkeypatch.setattr(tp, "claim_cfr", boom)
    tp.claim(_cfr_meta(text=PLANTING_TEXT, update_id="Edgar_u_2"))
    assert fake.sunmint[-1][tp.COL_STATUS] == tp.CLAIMED_BY


def test_a_release_survives_a_failing_cfr_release(fake, monkeypatch):
    tp.claim(_cfr_meta(text=PLANTING_TEXT, update_id="Edgar_u_2"))

    def boom(*a, **k):
        raise RuntimeError("cfr down")

    monkeypatch.setattr(tp, "release_cfr", boom)
    tp.release(_cfr_meta(text=PLANTING_TEXT, update_id="Edgar_u_2"))
    assert fake.cells(tp.SUNMINT_TAB)["M2"] == tp.RELEASED_BY


def test_handle_raises_when_the_chat_row_has_not_landed_yet(fake):
    """GAS re-reads Telegram Chat Logs on every trigger, so a row that has not
    landed is picked up on the next one. We have already claimed, so returning
    would strand the event: the cron skips our stub forever. Raise instead, so
    the runner releases the claim and GAS takes it."""
    fake.chat = [CHAT_HEADERS]
    with pytest.raises(RuntimeError, match="no Telegram Chat Logs row"):
        tp.handle(_ctx())


def test_a_failed_cfr_mirror_hands_the_cfr_target_back_to_its_cron(fake, monkeypatch):
    """GAS would have written the CFR row and never will now -- our CFR stub
    carries that tab's two belts. Release it rather than leave the target
    claimed and unmirrored."""
    monkeypatch.setenv(tp.CFR_SPREADSHEET_ENV, "cfr-sheet")

    def boom(*a, **k):
        raise RuntimeError("cfr down")

    monkeypatch.setattr(tp, "mirror_cfr", boom)
    monkeypatch.setattr(tp, "release_cfr", boom)
    fake.chat[1][CHAT_CONTRIBUTION] = CFR_TEXT
    plan = tp.handle(_ctx(text=CFR_TEXT))
    assert len(fake.sunmint) == 2
    assert len(plan.rows) == 1


# --- the CFR mirror (the SECOND target) -----------------------------------------


def test_cfr_mirror_is_attribution_gated_on_the_submission_source_host(fake, monkeypatch):
    monkeypatch.setenv(tp.CFR_SPREADSHEET_ENV, "cfr-sheet")
    assert tp.mirror_cfr(fake.chat[1], tp.parse(PLANTING_TEXT), "Edgar_u_1") is False
    assert len(fake.cfr) == 1


def test_cfr_mirror_appends_an_11_column_row_for_cfr_origin(fake, monkeypatch):
    monkeypatch.setenv(tp.CFR_SPREADSHEET_ENV, "cfr-sheet")
    text = PLANTING_TEXT.replace(
        "--------", "- Submission Source: https://cfr.truesight.me/x\n--------"
    )
    parsed = tp.parse(text)
    assert tp.mirror_cfr(fake.chat[1], parsed, "Edgar_u_1") is True
    row = fake.cfr[1]
    assert len(row) == 11
    assert row[1] == "Edgar_u_1"
    assert row[2].startswith("pk-")
    assert row[9] == tp.CFR_STATUS_RECORDED
    assert row[10] == "e5f6txid"


def test_cfr_mirror_no_ops_without_the_spreadsheet_env(fake):
    text = PLANTING_TEXT.replace(
        "--------", "- Submission Source: https://cfr.truesight.me/x\n--------"
    )
    assert tp.mirror_cfr(fake.chat[1], tp.parse(text), "Edgar_u_1") is False
    assert len(fake.cfr) == 1


def test_cfr_mirror_dedupes_on_the_transaction_id_not_the_update_id(fake, monkeypatch):
    monkeypatch.setenv(tp.CFR_SPREADSHEET_ENV, "cfr-sheet")
    fake.cfr.append([""] * 11)
    fake.cfr[1][10] = "e5f6txid"
    text = PLANTING_TEXT.replace(
        "--------", "- Submission Source: https://cfr.truesight.me/x\n--------"
    )
    assert tp.mirror_cfr(fake.chat[1], tp.parse(text), "Edgar_u_NEW") is False


def test_cfr_mirror_failure_does_not_undo_the_sunmint_row(fake, monkeypatch):
    """Additive: the SunMint row is already written, so a CFR failure must not
    raise out of the handler."""

    def boom(*a, **k):
        raise RuntimeError("cfr down")

    monkeypatch.setenv(tp.CFR_SPREADSHEET_ENV, "cfr-sheet")
    monkeypatch.setattr(tp, "mirror_cfr", boom)
    text = PLANTING_TEXT.replace(
        "--------", "- Submission Source: https://cfr.truesight.me/x\n--------"
    )
    fake.chat[1][CHAT_CONTRIBUTION] = text
    tp.handle(_ctx(text=text))
    assert len(fake.sunmint) == 2


def test_origin_host_strips_scheme_port_and_path():
    assert tp.origin_host("https://cfr.truesight.me:443/x/y") == "cfr.truesight.me"
    assert tp.origin_host("CFR.TrueSight.me/x") == "cfr.truesight.me"
    assert tp.origin_host("") == ""


def test_pk_hash_is_stable_and_empty_on_a_malformed_key():
    assert tp.pk_hash(SIG).startswith("pk-")
    assert tp.pk_hash(SIG) == tp.pk_hash(SIG)
    assert tp.pk_hash("not base64!!!") == ""
    assert tp.pk_hash(tp.NA) == ""
    assert tp.pk_hash(None) == ""


# --- claim / release ------------------------------------------------------------


def test_claim_appends_a_stub_row_carrying_both_of_the_crons_dedupe_belts(fake):
    """The claim must be visible to the Apps Script cron, and the cron reads ONLY
    the SunMint tab: getProcessedMessageIds (col D) and
    getProcessedRequestTxIds_ (col V, header-located). The private tracking tab
    the first draft used blocked nothing -- the cron would have appended its own
    row for every claimed event."""
    tp.claim(META)
    stub = fake.sunmint[-1]
    assert stub[tp.COL_UPDATE_ID] == "Edgar_u_1"
    assert stub[tp.COL_MESSAGE_ID] == "Edgar_m_1"
    assert stub[tp.COL_STATUS] == tp.CLAIMED_BY


def test_claim_stub_puts_the_signed_txid_at_the_header_located_column(fake):
    tp.claim(IntakeMeta(text=PLANTING_TEXT, update_id="Edgar_u_2", message_id="Edgar_m_2"))
    assert fake.sunmint[-1][tp.COL_REQUEST_TX] == "e5f6txid"


def test_release_blanks_both_belts_so_the_apps_script_picks_the_event_up(fake):
    tp.claim(META)
    tp.release(META)
    written = fake.cells(tp.SUNMINT_TAB)
    assert written["A2"] == ""
    assert written["D2"] == ""
    assert written["H2"] == ""
    assert written["V2"] == ""
    assert written["M2"] == tp.RELEASED_BY


def test_release_of_an_unknown_update_id_is_a_no_op(fake):
    tp.release(IntakeMeta(text="", update_id="nope", message_id="m"))
    assert fake.updates == []


def test_handle_completes_the_stub_in_place_instead_of_appending_a_second_row(fake):
    """The stub already carries this tree's txid. A second row beside it would
    give tplResolveSunmintRowIndex_ two non-INVALID rows for one transaction --
    it fails closed on ambiguity, so the tree could never be linked to its sold
    QR bag."""
    tp.claim(META)
    assert len(fake.sunmint) == 2
    tp.handle(_ctx())
    assert len(fake.sunmint) == 2  # the stub was overwritten, not duplicated
    completion = [d for _, data in fake.updates for d in data if d["range"].endswith("!A2:W2")]
    assert len(completion) == 1
    values = completion[0]["values"][0]
    assert values[tp.COL_UPDATE_ID] == "Edgar_u_1"
    assert values[tp.COL_STATUS] == "NEW"


def test_a_claim_stub_never_makes_its_own_event_look_processed(fake):
    """The stub has to live in the SunMint tab -- that is the only surface the
    Apps Script cron dedupes on -- which means it also lands in the belts this
    flow reads. If it counted, runner._run_one would return DUPLICATE on the
    strength of our own marker and the planting would never be written."""
    tp.claim(IntakeMeta(text=PLANTING_TEXT, update_id="Edgar_u_2", message_id="Edgar_m_2"))
    assert tp.is_seen(PLANTING_TEXT) is False
    assert tp.find_txids(tp.OPS_SHEET_ID) == set()
    assert tp.processed_request_tx_ids() == set()
    assert "Edgar_m_2" not in tp.processed_message_ids()
    assert tp.processed_file_ids() == set()


def test_a_completed_row_is_no_longer_a_stub_and_dedupes_normally(fake):
    tp.claim(META)
    tp.handle(_ctx())
    assert tp._is_claim_stub(fake.sunmint[-1]) is False
    assert tp._without_stubs(fake.sunmint[1:]) == fake.sunmint[1:]


def test_is_claim_stub_is_false_for_an_ordinary_row(fake):
    assert tp._is_claim_stub(["", "", "", "", "", "", "", "", "", "", "", "", "NEW"]) is False
    assert tp._is_claim_stub([]) is False


def test_claim_falls_back_to_v_for_the_txid_when_no_header_names_it(fake):
    """The anchor column is header-located, so a tab whose header lost the
    request_transaction_id label must still get the txid at V -- otherwise the
    cron's txid belt silently misses and it appends a duplicate row."""
    fake.sunmint[0] = ["h"] * 23
    tp.claim(IntakeMeta(text=PLANTING_TEXT, update_id="Edgar_u_2", message_id="Edgar_m_2"))
    assert fake.sunmint[-1][tp.COL_REQUEST_TX] == "e5f6txid"


def test_stub_row_finds_the_claimed_row(fake):
    tp.claim(META)
    assert tp._stub_row("Edgar_u_1") == 2


def test_tx_column_falls_back_to_v_when_the_header_is_absent(fake):
    fake.sunmint[0] = ["h"] * 23
    assert tp._tx_column() == tp.COL_REQUEST_TX


# --- row numbering --------------------------------------------------------------


def test_last_data_row_ignores_the_formatted_but_empty_tail(fake):
    """getLastRow(), not len(rows): the read-back range includes the tab's
    formatted tail (live: 1538 rows for ~197 of data), and the row number is
    embedded in the reconciliation idempotency marker."""
    rows = [["h"], ["a"], [""], ["", ""]]
    assert tp._last_data_row(rows) == 2
    assert tp._last_data_row([[""]] * 3) == 1


def test_sunmint_row_number_lands_on_the_real_last_row(fake):
    fake.sunmint.append([""] * 24)
    fake.sunmint.append([""] * 24)
    fake.sunmint[1][0] = "Edgar_prev"
    fake.sunmint[2][0] = "Edgar_prev2"
    tp.handle(_ctx())
    assert "SunMint Tree Planting row 4" in fake.offchain[1][1]


# --- contributor resolution -----------------------------------------------------


def test_contributor_resolved_by_public_signature(fake):
    assert tp.resolve_contributor(fake.contribs[1:], SIG) == "Gary Teh"
    assert tp.resolve_contributor(fake.contribs[1:], "unknown-sig") == tp.UNKNOWN


def test_unresolved_contributor_leaves_the_name_cell_blank(fake):
    """Parity with the live writer: an unmatched signature leaves col J blank.

    The GAS literal wrote 'Unknown' there, but every row the live intake writer
    produced carries '' and the 12-row replay set is blank. The settlement guard
    still gets its sentinel, so an unverified contributor books nothing."""
    fake.contribs = [CONTRIB_HEADERS]
    tp.handle(_ctx())
    assert fake.sunmint[1][tp.COL_CONTRIBUTOR_NAME] == ""
    assert tp.reconcile(tp.OPS_SHEET_ID, tp.UNKNOWN, 2, False) == {
        "booked": False,
        "reason": "no verified contributor name",
    }


# --- notification ---------------------------------------------------------------


def test_notification_is_sent_per_appended_row(fake, monkeypatch):
    calls = []
    monkeypatch.setattr(tp, "notify", lambda row, n: calls.append(n))
    fake.chat[1][CHAT_FILE_IDS] = "FILE_1,FILE_2"
    tp.handle(_ctx())
    assert len(calls) == 2


def test_is_cfr_origin_reads_the_submission_source_line():
    assert tp.is_cfr_origin("- Submission Source: https://cfr.truesight.me/x") is True
    assert tp.is_cfr_origin("- Submission Source: https://agroverse.shop/x") is False
    assert tp.is_cfr_origin("") is False


# --- network side effects -------------------------------------------------------
#
# The `fake` fixture monkeypatches notify()/upload_photo() away, so their bodies
# never execute there. Shadow mode MUST not touch the network (that is why the
# plan carries SHADOW_NO_UPLOAD), so these are separate `on`-mode tests with
# `requests` stubbed -- exercising the real function bodies.


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text="", content=b""):
        self.status_code = status_code
        self._payload = payload
        self.text = text
        self.content = content

    def json(self):
        return self._payload


def _requests_stub(monkeypatch, *, get=None, post=None, put=None):
    """Replace tp.requests with a recorder returning canned responses."""
    calls = {"get": [], "post": [], "put": []}

    def _recorder(kind, behaviour):
        def call(url, **kwargs):
            calls[kind].append((url, kwargs))
            return behaviour(url, **kwargs) if callable(behaviour) else behaviour

        return call

    stub = type(
        "StubRequests",
        (),
        {
            "get": _recorder("get", get),
            "post": _recorder("post", post),
            "put": _recorder("put", put),
        },
    )
    monkeypatch.setattr(tp, "requests", stub)
    return calls


def test_notify_posts_to_the_hardcoded_chat_when_a_token_exists(raw_sheets, monkeypatch):
    monkeypatch.setenv(tp.TELEGRAM_TOKEN_ENV, "T0KEN")
    calls = _requests_stub(monkeypatch, post=FakeResponse(200))
    row = ["Edgar_u_1", "-1003919341801", "TrueSight", "Edgar_m_1"] + ["x"] * 20
    tp.notify(row, 42)
    assert len(calls["post"]) == 1
    url, kwargs = calls["post"][0]
    assert "/sendMessage" in url and "T0KEN" in url
    assert kwargs["json"]["chat_id"] == tp.TELEGRAM_CHAT_ID
    assert "Tree Planting Row: 42" in kwargs["json"]["text"]


def test_notify_skips_without_a_telegram_token(raw_sheets, monkeypatch):
    monkeypatch.delenv(tp.TELEGRAM_TOKEN_ENV, raising=False)
    calls = _requests_stub(monkeypatch, post=FakeResponse(200))
    tp.notify(["a"] * 20, 1)
    assert calls["post"] == []


def test_notify_swallows_a_post_failure(raw_sheets, monkeypatch):
    monkeypatch.setenv(tp.TELEGRAM_TOKEN_ENV, "T0KEN")

    def boom(url, **kwargs):
        raise RuntimeError("telegram down")

    _requests_stub(monkeypatch, post=boom)
    tp.notify(["a"] * 20, 1)  # must not raise


def test_upload_photo_skips_without_a_token(raw_sheets, monkeypatch):
    monkeypatch.delenv(tp.TELEGRAM_TOKEN_ENV, raising=False)
    calls = _requests_stub(monkeypatch, get=FakeResponse(200, payload={"ok": True}))
    assert tp.upload_photo("FILE_1", "x.jpg", "contrib") == ""
    assert calls["get"] == []


def test_upload_photo_returns_empty_when_getfile_is_not_ok(raw_sheets, monkeypatch):
    monkeypatch.setenv(tp.TELEGRAM_TOKEN_ENV, "T0KEN")
    _requests_stub(monkeypatch, get=FakeResponse(200, payload={"ok": False}))
    assert tp.upload_photo("FILE_1", "x.jpg", "contrib") == ""


def test_upload_photo_downloads_then_puts_the_bytes(raw_sheets, monkeypatch):
    monkeypatch.setenv(tp.TELEGRAM_TOKEN_ENV, "T0KEN")
    puts = []

    def get(url, **kwargs):
        if "getFile" in url:
            return FakeResponse(200, payload={"ok": True, "result": {"file_path": "photos/f.jpg"}})
        return FakeResponse(200, content=b"JPEGBYTES")

    monkeypatch.setattr(
        tp,
        "_put_sunmint_image",
        lambda blob, name, contrib: puts.append((blob, name)) or "https://c",
    )
    _requests_stub(monkeypatch, get=get)
    assert tp.upload_photo("FILE_1", "x.jpg", "contrib") == "https://c"
    assert puts == [(b"JPEGBYTES", "x.jpg")]


def test_upload_photo_swallows_a_transport_error(raw_sheets, monkeypatch):
    monkeypatch.setenv(tp.TELEGRAM_TOKEN_ENV, "T0KEN")

    def boom(url, **kwargs):
        raise RuntimeError("network")

    _requests_stub(monkeypatch, get=boom)
    assert tp.upload_photo("FILE_1", "x.jpg", "contrib") == ""


def test_put_sunmint_image_skips_without_a_github_pat(raw_sheets, monkeypatch):
    from truesight_dao_client.server import config

    monkeypatch.setattr(config, "get_settings", lambda: type("S", (), {"github_pat": ""})())
    calls = _requests_stub(monkeypatch, get=FakeResponse(200))
    assert tp._put_sunmint_image(b"b", "x.jpg", "c") == ""
    assert calls["get"] == []


def test_put_sunmint_image_skips_when_the_file_already_exists(raw_sheets, monkeypatch):
    from truesight_dao_client.server import config

    monkeypatch.setattr(config, "get_settings", lambda: type("S", (), {"github_pat": "pat"})())
    calls = _requests_stub(monkeypatch, get=FakeResponse(200))
    assert tp._put_sunmint_image(b"b", "x.jpg", "c") == ""
    assert len(calls["get"]) == 1 and calls["put"] == []


def test_put_sunmint_image_returns_empty_on_a_non_2xx_put(raw_sheets, monkeypatch):
    from truesight_dao_client.server import config

    monkeypatch.setattr(config, "get_settings", lambda: type("S", (), {"github_pat": "pat"})())
    _requests_stub(
        monkeypatch,
        get=FakeResponse(404),
        put=FakeResponse(500, text="server error"),
    )
    assert tp._put_sunmint_image(b"b", "x.jpg", "c") == ""


def test_put_sunmint_image_returns_the_commit_html_url(raw_sheets, monkeypatch):
    from truesight_dao_client.server import config

    monkeypatch.setattr(config, "get_settings", lambda: type("S", (), {"github_pat": "pat"})())
    _requests_stub(
        monkeypatch,
        get=FakeResponse(404),
        put=FakeResponse(201, payload={"commit": {"html_url": "https://commit/abc"}}),
    )
    assert tp._put_sunmint_image(b"b", "x.jpg", "c") == "https://commit/abc"


# --- the tree-index ping --------------------------------------------------------


def test_ping_skips_when_no_pat_is_configured(monkeypatch):
    for env in ("GH_PAT", "SUNMINT_GH_PAT", "DAO_PROTOCOL_GITHUB_PAT"):
        monkeypatch.delenv(env, raising=False)
    calls = _requests_stub(monkeypatch, post=FakeResponse(204))
    assert tp.ping_tree_index_rebuild() is False
    assert calls["post"] == []


def test_ping_dispatches_and_accepts_202(monkeypatch):
    monkeypatch.setenv("GH_PAT", "pat")
    calls = _requests_stub(monkeypatch, post=FakeResponse(202))
    assert tp.ping_tree_index_rebuild() is True
    url, kwargs = calls["post"][0]
    assert url.endswith(f"/repos/{tp.SUNMINT_TREE_INDEX_REPO}/dispatches")
    assert kwargs["json"]["event_type"] == "tree-index-rebuild"
    assert kwargs["headers"]["Authorization"] == "Bearer pat"


def test_ping_returns_false_on_a_non_2xx_and_on_error(monkeypatch):
    monkeypatch.setenv("GH_PAT", "pat")
    _requests_stub(monkeypatch, post=FakeResponse(500))
    assert tp.ping_tree_index_rebuild() is False

    def boom(url, **kwargs):
        raise RuntimeError("dispatch down")

    _requests_stub(monkeypatch, post=boom)
    assert tp.ping_tree_index_rebuild() is False


# --- small helper branches ------------------------------------------------------


def test_chat_lookup_reports_a_miss():
    assert tp._chat_lookup([["nope", ""]], "Edgar_missing") == (0, [])


def test_canonical_tree_id_prefers_the_edgar_shaped_id():
    """Col A is systematically +1 on Edgar-direct rows; col D wins when it is Edgar_."""
    assert tp.canonical_tree_id("Edgar_a", "Edgar_d") == "Edgar_d"
    assert tp.canonical_tree_id("Edgar_a", "plain") == "Edgar_a"
    assert tp.canonical_tree_id("plain_a", "plain_d") == "plain_a"
    assert tp.canonical_tree_id("", "plain_d") == "plain_d"


def test_origin_host_handles_a_scheme_less_and_an_empty_value():
    assert tp.origin_host("") == ""
    assert tp.origin_host("cfr.truesight.me/path") == "cfr.truesight.me"
    assert tp.origin_host("https://CFR.truesight.me:443/x") == "cfr.truesight.me"


def test_cfr_clean_treats_placeholders_as_empty():
    assert tp.cfr_clean(None) == ""
    assert tp.cfr_clean("(pending verification)") == ""
    assert tp.cfr_clean("N/A") == ""
    assert tp.cfr_clean("  Anapu  ") == "Anapu"


def test_col_letter_walks_past_single_letters():
    assert tp.col_letter(0) == "A"
    assert tp.col_letter(23) == "X"
    assert tp.col_letter(26) == "AA"


def test_header_index_reports_minus_one_for_a_missing_label():
    assert tp._header_index(["a", "b"], "zzz") == -1
    assert tp._header_index([], "a") == -1


def test_find_txids_and_is_seen_degrade_when_the_header_is_absent(fake):
    """No request_transaction_id header -> no txids -> is_seen is False (not a crash)."""
    fake.sunmint = [["h"] * 3]
    assert tp.find_txids(tp.OPS_SHEET_ID) == set()
    assert tp.is_seen(PLANTING_TEXT) is False


def test_status_date_is_todays_date_in_the_sheet_timezone():
    assert len(tp._status_date()) == 8 and tp._status_date().isdigit()


def test_resolve_contributor_returns_unknown_when_the_row_is_short(fake):
    assert tp.resolve_contributor([["Gary Teh"]], SIG) == tp.UNKNOWN


# --- reconcile guards -----------------------------------------------------------


def _offchain_row(desc, account, amount, literal):
    return ["20261201", desc, account, amount, literal, "", "N"]


def test_reconcile_is_idempotent_on_the_row_marker(fake):
    """A second reconcile of the same SunMint row must not double-book."""
    fake.offchain.append(
        _offchain_row(
            "SunMint farmer settlement (system): -1 Purchased / +1 Planted "
            "(SunMint Tree Planting row 7)",
            "Gary Teh",
            -1,
            tp.RECON_PURCHASED_LITERAL,
        )
    )
    result = tp.reconcile(tp.OPS_SHEET_ID, "Gary Teh", 7, False)
    assert result["booked"] is False
    assert "already reconciled" in result["reason"]


def test_reconcile_skips_rows_it_cannot_parse_and_other_literals_and_accounts(fake):
    fake.offchain += [
        _offchain_row("bad amount", "Gary Teh", "not-a-number", tp.RECON_PURCHASED_LITERAL),
        _offchain_row("other literal", "Gary Teh", 5, "Something Else"),
        _offchain_row("other account", "Someone Else", 5, tp.RECON_PURCHASED_LITERAL),
    ]
    result = tp.reconcile(tp.OPS_SHEET_ID, "Gary Teh", 9, False)
    assert result["booked"] is True
    assert result["path"] == "B"  # no usable positive balance


def test_reconcile_subtracts_a_negative_purchased_amount(fake):
    """A negative 'Purchased' row is consumption, not a purchase."""
    fake.offchain += [
        _offchain_row("buy", "Gary Teh", 10, tp.RECON_PURCHASED_LITERAL),
        _offchain_row("consume", "Gary Teh", -9, tp.RECON_PURCHASED_LITERAL),
    ]
    result = tp.reconcile(tp.OPS_SHEET_ID, "Gary Teh", 11, False)
    assert result["booked"] is True
    assert result["path"] == "A"


def test_reconcile_leaves_the_ref_alone_when_there_is_no_sunmint_row(fake):
    fake.offchain.append(_offchain_row("buy", "Gary Teh", 10, tp.RECON_PURCHASED_LITERAL))
    result = tp.reconcile(tp.OPS_SHEET_ID, "Gary Teh", 0, False)
    assert result["booked"] is True
    assert fake.cells(tp.SUNMINT_TAB) == {}


def test_find_purchase_ref_returns_empty_when_no_receipt_points_at_the_row(fake):
    fake.receipts = [RECEIPTS_HEADERS, ["other", "b", "c", "d", "e", "999"]]
    assert tp.find_purchase_ref(1234) == ""


# --- plan reasons ---------------------------------------------------------------


def test_each_guard_short_circuits_with_a_stated_reason(fake):
    """A plan that declines must say why -- an empty reason is indistinguishable
    from a silent no-op in the shadow log."""
    assert tp.build_plan(_ctx(text="not a planting event")).reason == "not a tree planting event"

    fake.sunmint.append(
        [
            "Edgar_u_1",
            "",
            "",
            "x",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "e5f6txid",
        ]
    )
    assert "already processed" in tp.build_plan(_ctx()).reason
    fake.sunmint.pop()

    fake.chat[1][0] = "Edgar_other"
    assert "no Telegram Chat Logs row" in tp.build_plan(_ctx()).reason
    fake.chat[1][0] = "Edgar_u_1"

    fake.sunmint.append(["Edgar_u_1", "", "", "Edgar_m_1"])
    assert "message id already processed" in tp.build_plan(_ctx()).reason
    fake.sunmint.pop()

    # every attached file already processed, and no file of its own -> nothing to plant
    fake.sunmint.append(["x", "", "", "y", "", "", "", "FILE_1"])
    fake.chat[1][CHAT_FILE_IDS] = "FILE_1"
    assert "no new file" in tp.build_plan(_ctx()).reason


def test_handle_logs_the_decline_in_shadow_and_does_not_write(fake):
    before = len(fake.sunmint)
    tp.handle(_ctx(text="not a planting event", dry=True))
    assert len(fake.sunmint) == before


def test_prev_row_donates_its_file_only_when_it_has_no_contribution(fake):
    """An unrelated planting's photo must never be re-attributed to this one."""
    fake.chat = [
        CHAT_HEADERS,
        _chat_row(update_id="Edgar_prev", message_id="Edgar_prev_m", file_ids="FILE_9"),
        _chat_row(update_id="Edgar_u_1", message_id="Edgar_m_1", contrib=PLANTING_TEXT),
    ]
    plan = tp.build_plan(_ctx())
    assert plan.rows[0]["file_id"] == "FILE_9"

    fake.chat[1][CHAT_CONTRIBUTION] = "a contribution of its own"
    plan = tp.build_plan(_ctx())
    assert plan.rows[0]["file_id"] == tp.NA


def test_prev_row_skips_a_file_already_on_the_sunmint_tab(fake):
    fake.sunmint.append(["x", "", "", "y", "", "", "", "FILE_9"])
    fake.chat = [
        CHAT_HEADERS,
        _chat_row(update_id="Edgar_prev", message_id="Edgar_prev_m", file_ids="FILE_9"),
        _chat_row(update_id="Edgar_u_1", message_id="Edgar_m_1", contrib=PLANTING_TEXT),
    ]
    plan = tp.build_plan(_ctx())
    assert plan.rows[0]["file_id"] == tp.NA
    assert plan.rows[0]["file_id"] != "FILE_9"


# --- the last uncovered branches ------------------------------------------------


def test_cfr_seen_tx_is_false_without_a_txid_or_a_header(fake):
    assert tp.cfr_seen_tx(tp.OPS_SHEET_ID, "") is False
    fake.cfr = [["h"] * 5]  # no request_transaction_id header
    assert tp.cfr_seen_tx(tp.OPS_SHEET_ID, "e5f6txid") is False


def test_is_seen_is_false_for_text_carrying_no_txid(fake):
    assert tp.is_seen("[TREE PLANTING EVENT]\n- Species: Cacao") is False


def test_stub_row_returns_none_when_no_row_matches(fake):
    fake.sunmint.append(["Edgar_someone_else", "", "", ""])
    assert tp._stub_row("Edgar_u_1") is None
    assert tp._stub_row("") is None


def test_cell_past_the_end_of_a_short_row_is_empty():
    assert tp._cell([], 5) == ""
    assert tp._cell(["a"], 3) == ""
    assert tp._cell(["a", None], 1) == ""


def test_reconcile_ignores_a_zero_amount_purchased_row(fake):
    """amount == 0 is neither a purchase nor consumption -- it must not skew
    the balance or the consumed counter."""
    fake.offchain += [
        _offchain_row("buy", "Gary Teh", 10, tp.RECON_PURCHASED_LITERAL),
        _offchain_row("zero", "Gary Teh", 0, tp.RECON_PURCHASED_LITERAL),
    ]
    result = tp.reconcile(tp.OPS_SHEET_ID, "Gary Teh", 12, False)
    assert result["booked"] is True
    assert result["path"] == "A"


def test_handle_without_intake_meta_skips_the_claim_completion(fake):
    """No intake row to complete -- but the SunMint row is still written.

    Reachable because an intake-less call has update_id '' and the chat lookup
    matches an empty col A (the tab's formatted tail), so a plan can still carry
    a row. Completing a claim that was never claimed would be the bug.
    """
    fake.chat = [CHAT_HEADERS, _chat_row(update_id="", contrib=PLANTING_TEXT)]
    tp.handle(_ctx(intake=None))
    assert len(fake.sunmint) == 2


def test_a_refused_tree_index_ping_does_not_fail_the_handled_submission(fake, monkeypatch):
    """The ping is the LAST step and best-effort: a raise must not undo the row."""

    def boom():
        raise RuntimeError("github dispatch down")

    monkeypatch.setattr(tp, "ping_tree_index_rebuild", boom)
    plan = tp.handle(_ctx())
    assert len(plan.rows) == 1
    assert len(fake.sunmint) == 2


def test_release_after_completion_does_not_hand_a_written_tree_back_to_the_cron(fake):
    """A failure AFTER handle() completed the row in place (e.g. reconcile raising)
    makes the runner call release(). Blanking the belts then would let the cron
    write the same tree a second time, so release must leave a completed row alone."""
    tp.claim(META)
    row = fake.sunmint[-1]
    row[tp.COL_STATUS] = tp.STATUS_NEW  # what handle() writes when it completes the stub
    before = list(row)
    tp.release(META)
    assert fake.sunmint[-1] == before
    assert not any("SunMint" in str(u) for u in fake.updates)


def test_nothing_to_write_releases_the_claim_stub(fake):
    """A resubmission (message id already recorded) writes nothing, but its claim
    stub carries the tree's txid. Left behind, it would make two non-INVALID rows
    share that txid and lock the tree out of linking, so handle() releases it."""
    tp.claim(IntakeMeta(text=PLANTING_TEXT, update_id="Edgar_u_1", message_id="Edgar_m_1"))
    fake.sunmint.append(["Edgar_orig", "", "", "Edgar_m_1"])  # the original recording
    plan = tp.handle(_ctx())
    assert not plan.rows and "already processed" in plan.reason
    written = fake.cells(tp.SUNMINT_TAB)
    assert written["M2"] == tp.RELEASED_BY
    assert written["D2"] == "" and written["V2"] == ""


def test_nothing_to_write_without_an_intake_releases_nothing(fake):
    before = list(fake.updates)
    plan = tp.handle(_ctx(text="not a planting event", intake=None))
    assert not plan.rows
    assert fake.updates == before


def test_every_cfr_sheet_call_uses_the_ledger_manager_key(fake, monkeypatch):
    """The private CFR sheet is shared with agroverse-ledger-manager, not Edgar's
    default service account: a CFR read or write on the default key gets a 403,
    and a SunMint call on the ledger key would be the wrong identity."""
    monkeypatch.setenv(tp.CFR_SPREADSHEET_ENV, "cfr-sheet")
    monkeypatch.setenv(tp.CFR_SA_JSON_ENV, " /keys/ledger.json ")
    tp.claim_cfr(_cfr_meta())
    assert tp.cfr_seen_tx("cfr-sheet", "e5f6txid") is False
    assert tp.mirror_cfr(fake.chat[1], tp.parse(CFR_TEXT), "Edgar_u_1") is True
    tp.claim_cfr(IntakeMeta(text=CFR_TEXT, update_id="Edgar_u_2", message_id="Edgar_m_2"))
    tp.release_cfr("Edgar_u_2")
    tp._rows("sunmint-sheet", tp.SUNMINT_TAB)
    cfr = [k for rng, k in fake.keys if "'tree planting'" in rng]
    other = [k for rng, k in fake.keys if "'tree planting'" not in rng]
    assert cfr and set(cfr) == {"/keys/ledger.json"}
    assert other and set(other) == {None}


def test_cfr_key_falls_back_to_the_default_key_when_unset(monkeypatch):
    monkeypatch.delenv(tp.CFR_SA_JSON_ENV, raising=False)
    assert tp.cfr_key_path() is None
    monkeypatch.setenv(tp.CFR_SA_JSON_ENV, "   ")
    assert tp.cfr_key_path() is None
