"""KAN-321: [CONTRIBUTION REVIEW EVENT] native port (contribution_review)."""

from __future__ import annotations

import contextlib

import pytest

from truesight_dao_client.server.native import contribution_review as cr

DV_F = {"condition": {"type": "ONE_OF_RANGE"}, "strict": True}


def _review(
    action="Approve", hash_key="H1", tdg="250.00", reason="", contributor=None, txid="REV-1"
):
    lines = [
        "[CONTRIBUTION REVIEW EVENT]",
        f"- Action: {action}",
        f"- Scoring Hash Key: {hash_key}",
    ]
    if contributor is not None:
        lines.append(f"- Contributor Name: {contributor}")
    lines += [
        f"- TDGs Issued: {tdg}",
        f"- Rejection Reason: {reason}",
        "- Reviewer Email: r@example.org",
        f"- Transaction ID: {txid}",
        "--------",
        "My Digital Signature: (verified)",
        f"Request Transaction ID: {txid}",
    ]
    return "\n".join(lines)


def _scored_row(name, hash_key, status="Pending Review", existing=""):
    row = [""] * 15
    row[0], row[5], row[8], row[10] = name, status, existing, hash_key
    return row


SCORED = [
    ["", "", "$TDG"],
    ["Contributor Name"],
    ["", "Project Name", "Contribution Made"],
    _scored_row("Ada", "H1"),
    _scored_row("Bob", "H1", existing=True),
    _scored_row("Cy", "H2", status="Reviewed"),
    _scored_row("", ""),
]


# ------------------------------------------------------------------ parsing


def test_extract_field_basic():
    t = _review()
    assert cr.extract_field(t, "Action") == "Approve"
    assert cr.extract_field(t, "scoring hash key") == "H1"
    assert cr.extract_field(t, "Missing") == ""
    assert cr.extract_field(None, "Action") == ""


def test_extract_field_crosses_newline_like_gas():
    # An empty Rejection Reason reads the NEXT line, as the JS regex does.
    assert cr.extract_field(_review(), "Rejection Reason") == "- Reviewer Email: r@example.org"


def test_extract_field_ignores_below_divider():
    t = _review() + "\n- Action: Reject"
    assert cr.extract_field(t, "Action") == "Approve"


def test_parse():
    r = cr.parse(_review(contributor="Bob"))
    assert (r.action, r.hash_key, r.tdg_issued, r.transaction_id, r.contributor) == (
        "Approve",
        "H1",
        "250.00",
        "REV-1",
        "Bob",
    )


@pytest.mark.parametrize(
    "raw,want",
    [
        ("250.00", 250.0),
        ("1,000.5", 1000.5),
        (".5", 0.5),
        ("-3", -3.0),
        ("nan", "nan"),
        ("abc", "abc"),
        ("1e5", "1e5"),
    ],
)
def test_number(raw, want):
    assert cr._number(raw) == want


def test_helpers():
    assert cr._cell(["a"], 5) == "" and cr._cell([None], 0) == ""
    assert cr._s(None) == ""
    assert cr._cell_value(True) == {"boolValue": True}
    assert cr._cell_value(2.0) == {"numberValue": 2.0}
    assert cr._cell_value("=X") == {"stringValue": "=X"}


# ------------------------------------------------------------------ planning


def test_find_row_pair_then_hash():
    assert cr.find_row(SCORED, cr.parse(_review(contributor="Bob")))[0] == 4
    assert cr.find_row(SCORED, cr.parse(_review(contributor="Nobody")))[0] == 3
    assert cr.find_row(SCORED, cr.parse(_review()))[0] == 3
    assert cr.find_row(SCORED, cr.parse(_review(hash_key="ZZ"))) is None


def test_find_row_pair_last_wins():
    rows = SCORED + [_scored_row("Bob", "H1")]
    assert cr.find_row(rows, cr.parse(_review(contributor="Bob")))[0] == len(rows) - 1


def test_plan_approve_without_contributor():
    p = cr.plan_for(cr.parse(_review()), SCORED)
    assert (p.outcome, p.row) == (cr.PROCESSED, 4)
    assert p.writes == {5: "Reviewed", 6: 250.0}


def test_plan_approve_zero_when_missing():
    review = cr.Review("Approve", "H1", "", "", "T", "")
    assert cr.plan_for(review, SCORED).writes[6] == 0.0


def test_plan_approve_with_contributor_sets_existing():
    p = cr.plan_for(cr.parse(_review(contributor="Ada")), SCORED)
    assert p.writes == {0: "Ada", 8: True, 5: "Reviewed", 6: 250.0}


def test_plan_approve_existing_already_true():
    p = cr.plan_for(cr.parse(_review(contributor="Bob")), SCORED)
    assert 8 not in p.writes and p.writes[0] == "Bob" and p.row == 5


def test_plan_reject():
    p = cr.plan_for(cr.parse(_review(action="reject", reason="duplicate")), SCORED)
    assert p.writes == {5: "Rejected", 14: "duplicate"}


def test_plan_reject_blank_reason():
    review = cr.Review("Reject", "H1", "", "", "T", "")
    assert cr.plan_for(review, SCORED).writes[14] == ""


def test_plan_terminal():
    p = cr.plan_for(cr.parse(_review(hash_key="H2")), SCORED)
    assert (p.outcome, p.row, p.reason) == (cr.TERMINAL_SKIP, 6, "Reviewed")


def test_plan_invalid_and_no_match():
    assert cr.plan_for(cr.parse("[CONTRIBUTION REVIEW EVENT]"), SCORED).outcome == cr.INVALID
    assert cr.plan_for(cr.parse(_review(hash_key="ZZ")), SCORED).outcome == cr.NO_MATCH
    p = cr.plan_for(cr.parse(_review(action="Maybe")), SCORED)
    assert (p.outcome, p.row) == (cr.INVALID, 4) and "Unknown action" in p.reason


# ------------------------------------------------------------------ fakes


class _Exec:
    def __init__(self, value):
        self.value = value

    def execute(self):
        return self.value


class FakeService:
    def __init__(self, rules=None, tabs=None):
        self.rules = rules if rules is not None else [None] * 5 + [DV_F]
        self.tabs = (
            tabs if tabs is not None else [{"properties": {"title": cr.SCORED_TAB, "sheetId": 77}}]
        )
        self.bodies: list = []

    def spreadsheets(self):
        return self

    def get(self, spreadsheetId, fields, ranges=None, includeGridData=False):
        if includeGridData:
            values = [{"dataValidation": r} if r else {} for r in self.rules]
            return _Exec({"sheets": [{"data": [{"rowData": [{"values": values}]}]}]})
        return _Exec({"sheets": self.tabs})

    def batchUpdate(self, spreadsheetId, body):
        self.bodies.append((spreadsheetId, body))
        return _Exec({})


@pytest.fixture
def env(monkeypatch):
    state = {
        "chat": [["message_id"], ["M0"], ["M1"]],
        "scored": [list(r) for r in SCORED],
        "batch": [],
        "keys": [],
    }
    svc = FakeService()
    state["svc"] = svc

    def get_values(sid, rng, key_path=None, value_render_option=None):
        state["keys"].append(key_path)
        if sid == cr.SCORING_SHEET_ID:
            assert value_render_option == "UNFORMATTED_VALUE"
            return state["scored"]
        return state["chat"]

    monkeypatch.setattr(cr.sheets, "get_values", get_values)
    monkeypatch.setattr(
        cr.sheets,
        "batch_update",
        lambda sid, data, key_path=None: state["batch"].append((sid, data)),
    )
    monkeypatch.setattr(cr.sheets, "sheets_service", lambda key_path=None: svc)
    monkeypatch.setattr(cr.sheets, "quoted_prefix", lambda t: "'" + t + "'")
    monkeypatch.setattr(cr, "managed_ledger_key", lambda: "LM.json")
    monkeypatch.setattr(cr, "spreadsheet_lock", lambda sid: contextlib.nullcontext())
    return state


# ------------------------------------------------------------------ writes


def test_write_scored_clears_and_restores_validation(env):
    cr.write_scored(4, {5: "Rejected", 14: "dup"}, "LM.json")
    sid, body = env["svc"].bodies[0]
    reqs = body["requests"]
    assert sid == cr.SCORING_SHEET_ID
    assert reqs[0] == {
        "setDataValidation": {
            "range": {
                "sheetId": 77,
                "startRowIndex": 3,
                "endRowIndex": 4,
                "startColumnIndex": 5,
                "endColumnIndex": 6,
            }
        }
    }
    assert reqs[1]["updateCells"]["rows"][0]["values"][0]["userEnteredValue"] == {
        "stringValue": "Rejected"
    }
    assert reqs[2]["updateCells"]["range"]["startColumnIndex"] == 14  # col O has no rule
    assert reqs[3] == {
        "setDataValidation": {"range": reqs[0]["setDataValidation"]["range"], "rule": DV_F}
    }
    assert len(reqs) == 4


def test_write_scored_missing_tab(env):
    env["svc"].tabs = [{"properties": {"title": "Other", "sheetId": 1}}]
    with pytest.raises(RuntimeError, match="not found"):
        cr.write_scored(4, {5: "Reviewed"}, None)


def test_row_validations_empty_response(env):
    class Empty(FakeService):
        def get(self, spreadsheetId, fields, ranges=None, includeGridData=False):
            return _Exec({}) if includeGridData else super().get(spreadsheetId, fields)

    svc = Empty()
    assert cr._row_validations(svc, "S", "T", 1) == []


def test_mark_intake(env):
    assert cr.mark_intake("M1", "REV-1", "LM.json") == 3
    sid, data = env["batch"][0]
    assert sid == cr.OPS_SHEET_ID
    assert data == [
        {"range": "'Telegram Chat Logs'!X3", "values": [[True]]},
        {"range": "'Telegram Chat Logs'!Y3", "values": [["REV-1"]]},
    ]


def test_mark_intake_no_txid(env):
    cr.mark_intake("M0", "", None)
    assert len(env["batch"][0][1]) == 1


def test_mark_intake_missing(env):
    with pytest.raises(RuntimeError, match="not found"):
        cr.mark_intake("message_id", "T", None)  # the header row never matches


def test_chat_row_none(monkeypatch):
    monkeypatch.setattr(cr.sheets, "get_values", lambda *a, **k: None)
    monkeypatch.setattr(cr.sheets, "quoted_prefix", lambda t: t)
    assert cr._chat_row("M1", None) is None


# ------------------------------------------------------------------ process


def test_process_approve(env):
    plan = cr.process(_review(contributor="Ada"), "M1")
    assert plan.outcome == cr.PROCESSED and plan.row == 4
    assert len(env["svc"].bodies) == 1
    assert env["batch"][0][1][0]["range"].endswith("X3")
    assert set(env["keys"]) == {"LM.json"}


def test_process_terminal_marks_intake_only(env):
    plan = cr.process(_review(hash_key="H2"), "M1")
    assert plan.outcome == cr.TERMINAL_SKIP
    assert env["svc"].bodies == [] and len(env["batch"]) == 1


@pytest.mark.parametrize("text", [_review(hash_key="ZZ"), "[CONTRIBUTION REVIEW EVENT]"])
def test_process_no_match_or_invalid_writes_nothing(env, text):
    plan = cr.process(text, "M1")
    assert plan.outcome in (cr.NO_MATCH, cr.INVALID)
    assert env["svc"].bodies == [] and env["batch"] == []


def test_process_dry_run(env):
    plan = cr.process(_review(), "M1", dry_run=True)
    assert plan.outcome == cr.PROCESSED
    assert env["svc"].bodies == [] and env["batch"] == []


def test_process_scored_none(env, monkeypatch):
    monkeypatch.setattr(cr.sheets, "get_values", lambda *a, **k: None)
    assert cr.process(_review(), "M1").outcome == cr.NO_MATCH
