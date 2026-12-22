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
from truesight_dao_client.server.native.base import IntakeMeta, NativeContext
from truesight_dao_client.server.native import payout_registration as pr
from truesight_dao_client.server.native.payout_registration import (
    GAS_ACTION,
    PRIVATE_SHEET_ENV,
    SPEC,
    STATUS_ACTIVE,
    STATUS_NATIVE_CLAIMED,
    STATUS_NATIVE_RELEASED,
    STATUS_REJECTED_MISSING_PK_HASH,
    STATUS_REJECTED_NO_UPDATE_ID,
    STATUS_SUPERSEDED,
    TAG,
    claim,
    dedupe_key,
    handle,
    is_registration,
    mask_key,
    parse,
    parse_fields,
    rejection_reason,
    release,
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


# ------------------------------------------- fake private workbook (no network)

PRIVATE_SHEET = "private-sheet-id-for-tests"

# Deliberately NOT the payload's field order: columns are resolved by HEADER
# NAME, so a reordered tab must not slide a PIX key into the wrong column.
_HEADERS = [
    "created_at_utc",
    "telegram_update_id",
    "pk_hash",
    "pix_key_type",
    "program_slug",
    "telegram_message_id",
    "submission_source",
    "status",
    "pix_key_masked",
    "error_message",
    "pix_key",
    "supersedes_row",
]


def _cell_ref(a1: str) -> tuple[int, int]:
    """'C5' -> (5, 2)."""
    letters = "".join(ch for ch in a1 if ch.isalpha())
    digits = "".join(ch for ch in a1 if ch.isdigit())
    col = 0
    for ch in letters:
        col = col * 26 + (ord(ch) - ord("A") + 1)
    return int(digits), col - 1


class _FakeSheets:
    """Just enough of the Sheets API for claim/release/handle."""

    def __init__(self, headers=None, rows=None):
        self.headers = list(headers if headers is not None else _HEADERS)
        self.rows = [list(r) for r in (rows or [])]
        self.appends = []
        self.batch_updates = []
        self.mirror_fails = False
        self.mirror_rows = []  # the ops-workbook mirror tab (SS11.3-bis)
        self.keys = []  # (spreadsheet_id, key_path) for every call

    def _table(self):
        return [list(self.headers)] + [list(r) for r in self.rows]

    def get_values(self, spreadsheet_id, range_a1, key_path=None):
        self.keys.append((spreadsheet_id, key_path))
        if spreadsheet_id != PRIVATE_SHEET:
            return [list(self.headers)] + [list(r) for r in self.mirror_rows]
        return self._table()

    def append_row_raw(self, spreadsheet_id, range_a1, row, key_path=None):
        self.keys.append((spreadsheet_id, key_path))
        if spreadsheet_id != PRIVATE_SHEET and self.mirror_fails:
            # A Sheets API error echoes the offending cell value -- so a mirror
            # failure is the moment a raw key could leak into a log line.
            raise RuntimeError("mirror rejected row: " + "|".join(str(v) for v in row))
        self.appends.append((spreadsheet_id, range_a1, list(row)))
        if spreadsheet_id == PRIVATE_SHEET:
            self.rows.append(list(row))
        else:
            self.mirror_rows.append(list(row))

    def batch_update(self, spreadsheet_id, data, key_path=None):
        self.keys.append((spreadsheet_id, key_path))
        self.batch_updates.append((spreadsheet_id, data))
        rows = self.rows if spreadsheet_id == PRIVATE_SHEET else self.mirror_rows
        for spec in data:
            a1 = spec["range"].split("!")[-1]
            row, col = _cell_ref(a1.split(":")[0])
            # sheet row 1 is the header; self.rows[0] is sheet row 2
            for r_off, values in enumerate(spec["values"]):
                r = row - 2 + r_off
                assert r >= 0, "write targets the header row"
                while len(rows) <= r:
                    rows.append([""] * len(self.headers))
                for c_off, value in enumerate(values):
                    c = col + c_off
                    while len(rows[r]) <= c:
                        rows[r].append("")
                    rows[r][c] = value

    def col(self, index):
        """The column values for one header name across all data rows."""
        i = self.headers.index(index) if index in self.headers else -1
        return [str(r[i]) if 0 <= i < len(r) else "" for r in self.rows]

    def row_for_update(self, update_id):
        ids = self.col("telegram_update_id")
        for offset in range(len(self.rows) - 1, -1, -1):
            if ids[offset] == update_id:
                return self.rows[offset]
        return None


@pytest.fixture
def fake(monkeypatch):
    sheets = _FakeSheets()
    monkeypatch.setattr(pr, "sheets", sheets)
    monkeypatch.setenv(PRIVATE_SHEET_ENV, PRIVATE_SHEET)
    return sheets


def _meta(update_id="upd-1", message_id="msg-1"):
    text = _payload()
    return IntakeMeta(text=text, update_id=update_id, message_id=message_id)


def _ctx(meta=None, dry_run=False):
    meta = meta or _meta()
    return NativeContext(
        text=meta.text, flow="payout_registration", mode="on", dry_run=dry_run, intake=meta
    )


# ------------------------------------------------------------------- the guard


def test_the_private_sheet_id_is_never_defaulted(monkeypatch):
    """The register holds RAW PIX keys; a guessed workbook id would publish them."""
    monkeypatch.delenv(PRIVATE_SHEET_ENV, raising=False)
    with pytest.raises(RuntimeError) as excinfo:
        pr._private_sheet_id()
    assert PRIVATE_SHEET_ENV in str(excinfo.value)


# ----------------------------------------------------------------------- claim


def test_claim_writes_a_pii_free_marker_row(fake):
    claim(_meta())
    assert len(fake.appends) == 1
    _, _, row = fake.appends[0]
    assert _raw_cpf() not in row
    assert "pk-abc123def" not in row  # claim happens BEFORE the payload is parsed
    assert row[fake.headers.index("telegram_update_id")] == "upd-1"
    assert row[fake.headers.index("status")] == STATUS_NATIVE_CLAIMED
    joined = "|".join(str(v) for v in row)
    assert "PIX Key" not in joined and _raw_cpf() not in joined


def test_claim_requires_the_update_id_header(monkeypatch):
    """No update-id column means no place for the cron's dedupe marker."""
    monkeypatch.setattr(pr, "sheets", _FakeSheets(headers=["pk_hash", "status"]))
    monkeypatch.setenv(PRIVATE_SHEET_ENV, PRIVATE_SHEET)
    with pytest.raises(RuntimeError) as excinfo:
        claim(_meta())
    assert "telegram_update_id" in str(excinfo.value)


# ---------------------------------------------------------------------- handle


def test_handle_writes_one_active_row(fake):
    plan = handle(_ctx())
    assert plan.outcome == "recorded"
    assert plan.rejection == ""
    assert plan.supersedes_row == ""
    assert fake.col("status") == [STATUS_ACTIVE]
    assert fake.col("pk_hash") == ["pk-abc123def"]
    assert fake.col("telegram_update_id") == ["upd-1"]
    assert fake.col("pix_key_type") == ["CPF"]


def test_handle_rewrites_the_claim_row_in_place(fake):
    """A completed submission still occupies exactly ONE row, as under GAS."""
    claim(_meta())
    assert len(fake.rows) == 1
    handle(_ctx())
    assert len(fake.rows) == 1, "handle appended instead of completing the claim row"
    assert fake.col("status") == [STATUS_ACTIVE]
    assert fake.col("pix_key_masked") == [mask_key(_raw_cpf(), "CPF")]


def test_handle_appends_when_there_is_no_claim_row(fake):
    """Cron-parity path: no claim marker, so the register gets a new row."""
    handle(_ctx())
    assert len(fake.rows) == 1
    assert fake.col("status") == [STATUS_ACTIVE]


def test_handle_supersedes_the_prior_row_for_the_same_pk_hash(fake):
    fake.rows.append(
        [
            "",
            "upd-0",
            "pk-abc123def",
            "CPF",
            "CRF_ANAPU_SUNMINT_COHORT",
            "msg-0",
            "",
            STATUS_ACTIVE,
            "***.***.***-11",
            "",
            "",
            "",
        ]
    )
    plan = handle(_ctx())
    assert plan.outcome == "updated"
    assert plan.superseded == [2]
    assert plan.supersedes_row == "2"
    # row 1 (index 0) flipped to SUPERSEDED, the new row is ACTIVE
    assert fake.col("status") == [STATUS_SUPERSEDED, STATUS_ACTIVE]
    assert fake.col("supersedes_row")[1] == "2"


def test_handle_rejects_a_payload_with_no_pk_hash(fake):
    text = _payload(**{"Planting Identity (pk_hash)": "n/a"})
    meta = IntakeMeta(text=text, update_id="upd-9", message_id="msg-9")
    plan = handle(_ctx(meta))
    assert plan.outcome == "rejected"
    assert plan.rejection == STATUS_REJECTED_MISSING_PK_HASH
    assert fake.col("status") == [STATUS_REJECTED_MISSING_PK_HASH]
    assert fake.col("error_message")[0]


def test_a_rejected_row_is_never_superseded_later(fake):
    fake.rows.append(
        [
            "",
            "upd-0",
            "pk-abc123def",
            "CPF",
            "",
            "msg-0",
            "",
            STATUS_REJECTED_MISSING_PK_HASH,
            "",
            "boom",
            "",
            "",
        ]
    )
    plan = handle(_ctx())
    assert plan.superseded == [], "a rejected row must not be flipped to SUPERSEDED"


# --------------------------------------------------------------------- release


def test_release_blanks_the_marker_so_the_cron_runs(fake):
    claim(_meta())
    release(_meta())
    assert fake.col("telegram_update_id") == [""]
    assert fake.col("pk_hash") == [""]
    assert fake.col("status") == [STATUS_NATIVE_RELEASED]


def test_release_is_a_noop_without_a_claim_row(fake, caplog):
    import logging

    with caplog.at_level(logging.WARNING, logger=pr.__name__):
        release(_meta())
    assert fake.rows == []
    assert "no claim row to release" in caplog.text


# ---------------------------------------------------------- privacy invariants


def test_the_raw_key_lands_in_exactly_one_column(fake):
    handle(_ctx())
    assert fake.col("pix_key") == [_raw_cpf()]
    for name in ("pix_key_masked", "error_message", "submission_source", "program_slug"):
        assert _raw_cpf() not in fake.col(name)[0], name


def test_the_plan_never_carries_the_raw_key(fake):
    plan = handle(_ctx())
    assert _raw_cpf() not in plan.description
    assert _raw_cpf() not in repr(plan)
    assert "pk-abc123def" in plan.description


def test_a_successful_handle_logs_nothing_at_all(fake, caplog):
    import logging

    with caplog.at_level(logging.DEBUG, logger=pr.__name__):
        handle(_ctx())
    assert _raw_cpf() not in caplog.text


def test_a_mirror_failure_never_blocks_and_never_leaks_the_key(fake, caplog):
    """SS11.3-bis: the mirror is a convenience surface. But a Sheets error can
    echo the cell value, so the failure is logged by exception TYPE only."""
    import logging

    fake.mirror_fails = True
    with caplog.at_level(logging.DEBUG, logger=pr.__name__):
        plan = handle(_ctx())
    assert plan.outcome == "recorded"
    assert fake.col("pix_key") == [_raw_cpf()], "the canonical private write must land"
    assert "mirror write failed" in caplog.text
    assert _raw_cpf() not in caplog.text
    assert "RuntimeError" in caplog.text


# --------------------------------------------------------- header resolution


def test_columns_are_resolved_by_header_name_not_position(fake):
    """The test header order is deliberately shuffled from the payload order."""
    handle(_ctx())
    row = fake.rows[0]
    for name in ("telegram_update_id", "pk_hash", "pix_key", "pix_key_masked", "status"):
        assert row[fake.headers.index(name)], name


def test_col_letter_round_trips():
    assert [pr._col_letter(i) for i in (0, 1, 25, 26, 27)] == ["A", "B", "Z", "AA", "AB"]


def test_row_by_name_ignores_an_unknown_column():
    row = pr._row_by_name(["a", "b"], {"a": "1", "nope": "2"})
    assert row == ["1", ""]


# ------------------------------------------------------------ packaging / arming


def test_the_flow_is_complete_and_wired_like_its_siblings():
    assert SPEC.name == "payout_registration"
    assert SPEC.event_tags == (TAG,)
    assert SPEC.handler is handle
    assert SPEC.claim is claim and SPEC.release is release
    assert SPEC.dedupe_key is dedupe_key
    assert SPEC.replaces_actions == (GAS_ACTION,)


def test_the_flow_is_registered_by_the_package():
    assert REGISTRY["payout_registration"] is SPEC


def test_dedupe_key_is_never_the_pix_key():
    key = dedupe_key(_payload())
    assert key == "pk-abc123def"
    assert key != _raw_cpf()


# ------------------------------------------------------------- envoy review fixes


def test_the_tab_is_the_scripts_exact_name():
    assert pr.PAYOUT_REGISTRATIONS_TAB == "payout registrations"


def test_dry_run_writes_nothing(fake):
    plan = handle(_ctx(dry_run=True))
    assert plan.outcome == "recorded"
    assert fake.appends == [] and fake.batch_updates == [] and fake.rows == []


def test_an_active_row_has_a_blank_error_message(fake):
    handle(_ctx())
    assert fake.col("error_message") == [""]


def test_the_mirror_is_an_upsert_one_active_row_per_planter(fake):
    handle(_ctx())
    handle(_ctx(_meta(update_id="upd-2", message_id="msg-2")))
    st = fake.headers.index("status")
    sup = fake.headers.index("supersedes_row")
    assert [r[st] for r in fake.mirror_rows] == [STATUS_SUPERSEDED, STATUS_ACTIVE]
    assert fake.mirror_rows[1][sup] == "2"
    assert [r[st] for r in fake.rows] == [STATUS_SUPERSEDED, STATUS_ACTIVE]


def test_the_mirror_without_a_header_falls_back_to_the_private_layout(fake, monkeypatch):
    real = fake.get_values
    monkeypatch.setattr(
        fake, "get_values", lambda sid, a1, **k: [] if sid != PRIVATE_SHEET else real(sid, a1, **k)
    )
    handle(_ctx())
    assert len(fake.mirror_rows) == 1


def test_a_mirror_without_a_status_column_still_appends(fake, monkeypatch):
    real = fake.get_values
    no_status = [h for h in fake.headers if h != "status"]
    monkeypatch.setattr(
        fake,
        "get_values",
        lambda sid, a1, **k: (
            [no_status, ["x"] * len(no_status)] if sid != PRIVATE_SHEET else real(sid, a1, **k)
        ),
    )
    handle(_ctx())
    assert len(fake.mirror_rows) == 1


def test_parse_skips_blank_lines():
    assert pr.parse_fields("[PAYOUT REGISTRATION]\n\n- PIX Key Type: CPF\n") == {
        "pix_key_type": "CPF"
    }


def test_find_row_without_an_update_id_column():
    assert pr._find_row(["pk_hash"], [["x"]], "upd-1") is None


def test_release_with_only_the_update_id_column(monkeypatch):
    fake = _FakeSheets(headers=["telegram_update_id"], rows=[["upd-1"]])
    monkeypatch.setattr(pr, "sheets", fake)
    monkeypatch.setenv(PRIVATE_SHEET_ENV, PRIVATE_SHEET)
    release(_meta())
    assert fake.rows == [[""]]


def test_supersedable_edge_rows():
    h = ["pk_hash", "status"]
    assert pr._supersedable(h, [], "pk") is False  # short row
    assert pr._supersedable(h, ["pk", "SUPERSEDED"], "pk") is False
    assert pr._supersedable(h, ["pk", "REJECTED_X"], "pk") is False
    assert pr._supersedable(h, ["pk"], "pk") is True  # no status cell yet


def test_handle_without_intake_meta(fake):
    ctx = NativeContext(text=_payload(), flow="payout_registration", mode="on", dry_run=True)
    assert handle(ctx).outcome == "rejected"  # no update id -> GAS's first rejection


def test_the_private_workbook_is_read_and_written_with_the_ledger_manager_key(fake, monkeypatch):
    """KAN-286: Edgar's default SA cannot open the cfr program workbook; the
    ledger-manager SA can. The ops-workbook mirror keeps the default key."""
    monkeypatch.setenv("DAO_PROTOCOL_CFR_PROGRAM_SA_JSON", "/keys/ledger-manager.json")
    claim(_meta())
    handle(_ctx())
    handle(_ctx(_meta(update_id="upd-2", message_id="msg-2")))
    release(_meta(update_id="upd-2", message_id="msg-2"))
    private = {k for sid, k in fake.keys if sid == PRIVATE_SHEET}
    mirror = {k for sid, k in fake.keys if sid != PRIVATE_SHEET}
    assert private == {"/keys/ledger-manager.json"}
    assert mirror == {None}
