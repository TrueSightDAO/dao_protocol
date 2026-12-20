"""[KAN-281 PR 3] The JSONL shadow log: PII masking, rotation, and never costing an event.

Two invariants under test throughout: a submission body must not land in the log
unmasked, and an unwritable log must never raise into the request path.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from truesight_dao_client.server.native import shadow


def _read(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


# --- PII masking ----------------------------------------------------------


def test_an_email_is_masked_but_the_domain_is_kept():
    """The domain survives so two senders can still be told apart."""
    assert shadow.mask_pii("paid by Gary@TrueSight.me today") == "paid by ***@TrueSight.me today"


def test_a_cpf_shaped_pix_key_is_masked_but_its_last_two_digits_survive():
    masked = shadow.mask_pii("PIX key 123.456.789-09")
    assert masked == "PIX key ***09"


def test_a_cnpj_shaped_pix_key_is_masked():
    assert shadow.mask_pii("CNPJ 12.345.678/0001-95") == "CNPJ ***95"


def test_a_phone_shaped_pix_key_is_masked():
    """The country-code ``+`` is not part of the digit run, so it survives."""
    masked = shadow.mask_pii("+55 11 91234-5678")
    assert masked == "+***78"
    assert "91234" not in masked


def test_a_bare_long_digit_run_is_masked():
    assert shadow.mask_pii("random key 1234567890") == "random key ***90"


def test_a_short_number_is_left_alone():
    """Seven digits is below the mask threshold -- quantities and dates stay readable."""
    assert shadow.mask_pii("quantity 1234567") == "quantity 1234567"


def test_an_empty_or_missing_body_masks_to_empty():
    assert shadow.mask_pii("") == ""
    assert shadow.mask_pii(None) == ""


# --- where the log lives --------------------------------------------------


def test_the_log_path_defaults_to_the_edgar_host_path(monkeypatch):
    monkeypatch.delenv("DAO_PROTOCOL_NATIVE_SHADOW_LOG", raising=False)
    assert shadow.shadow_log_path() == shadow.Path("/var/log/dao_protocol/native_shadow.jsonl")


def test_the_log_path_honours_the_env_override(monkeypatch, tmp_path):
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_SHADOW_LOG", str(tmp_path / "s.jsonl"))
    assert shadow.shadow_log_path() == tmp_path / "s.jsonl"


# --- the size cap ---------------------------------------------------------


def test_max_bytes_defaults_when_unset(monkeypatch):
    monkeypatch.delenv("DAO_PROTOCOL_NATIVE_SHADOW_MAX_BYTES", raising=False)
    assert shadow.max_bytes() == shadow.DEFAULT_MAX_BYTES


def test_max_bytes_honours_a_valid_override(monkeypatch):
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_SHADOW_MAX_BYTES", "4096")
    assert shadow.max_bytes() == 4096


def test_max_bytes_falls_back_on_a_non_numeric_value(monkeypatch):
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_SHADOW_MAX_BYTES", "lots")
    assert shadow.max_bytes() == shadow.DEFAULT_MAX_BYTES


def test_max_bytes_falls_back_on_a_non_positive_value(monkeypatch):
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_SHADOW_MAX_BYTES", "0")
    assert shadow.max_bytes() == shadow.DEFAULT_MAX_BYTES


def test_rotate_returns_false_when_the_file_is_missing(tmp_path):
    assert shadow.rotate_if_needed(tmp_path / "nope.jsonl") is False


def test_rotate_leaves_a_small_file_alone(tmp_path, monkeypatch):
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_SHADOW_MAX_BYTES", "10000")
    path = tmp_path / "s.jsonl"
    path.write_text("x\n", encoding="utf-8")
    assert shadow.rotate_if_needed(path) is False
    assert path.exists()


def test_rotate_renames_a_full_file_to_dot_one(tmp_path, monkeypatch):
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_SHADOW_MAX_BYTES", "10")
    path = tmp_path / "s.jsonl"
    path.write_text("x" * 50, encoding="utf-8")
    assert shadow.rotate_if_needed(path) is True
    assert not path.exists()
    assert (tmp_path / "s.jsonl.1").read_text(encoding="utf-8") == "x" * 50


# --- recording an entry ---------------------------------------------------


def test_record_writes_one_jsonl_line_with_the_expected_fields(tmp_path):
    path = tmp_path / "s.jsonl"
    assert shadow.record(
        flow="sales",
        mode="shadow",
        status="shadowed",
        text="[SALES EVENT] obfuscated_gmail_com",
        plan={"appends": [["x"]]},
        dedupe_key="hk-1",
        path=path,
    )
    entries = _read(path)
    assert len(entries) == 1
    entry = entries[0]
    assert entry["flow"] == "sales"
    assert entry["mode"] == "shadow"
    assert entry["status"] == "shadowed"
    assert entry["dedupe_key"] == "hk-1"
    assert entry["plan"] == {"appends": [["x"]]}
    assert entry["error"] is None
    # ISO timestamp, UTC.
    assert entry["ts"].startswith("20") and "+00:00" in entry["ts"]


def test_record_masks_the_body_before_it_lands(tmp_path):
    """The whole point: a PIX key in the message never reaches the log."""
    path = tmp_path / "s.jsonl"
    shadow.record(
        flow="sales",
        mode="shadow",
        status="shadowed",
        text="paid by gary@truesight.me PIX 123.456.789-09",
        path=path,
    )
    raw = path.read_text(encoding="utf-8")
    assert "123.456.789-09" not in raw
    assert "gary@truesight.me" not in raw
    assert "***@truesight.me" in raw


# --- mask_pii_value: the plan is where the PII actually is -----------------
#
# Masking only the submission *text* claimed "PII never lands here" while the
# plan beside it carried the contributor's email and PIX key in the rows it
# wanted to append. These pin the recursive mask.


def test_mask_pii_value_masks_a_string_leaves_a_number_alone():
    """Non-strings are untouched -- echoing str(1) back would fake a mismatch."""
    assert shadow.mask_pii_value("gary@truesight.me") == "***@truesight.me"
    assert shadow.mask_pii_value(1) == 1
    assert shadow.mask_pii_value(None) is None
    assert shadow.mask_pii_value(True) is True


def test_mask_pii_value_reaches_every_string_leaf_of_a_dict():
    """A plan row is a dict; every value in it has to be masked."""
    plan = {"rows": [{"email": "gary@truesight.me", "pix": "123.456.789-09"}], "qty": 2}
    masked = shadow.mask_pii_value(plan)
    assert masked["rows"][0]["email"] == "***@truesight.me"
    assert masked["rows"][0]["pix"] == "***09"
    assert masked["qty"] == 2


def test_mask_pii_value_walks_lists_and_tuples():
    assert shadow.mask_pii_value(["gary@truesight.me", 7]) == ["***@truesight.me", 7]
    assert shadow.mask_pii_value(("a@b.co", 1)) == ["***@b.co", 1]


def test_mask_pii_value_stringifies_and_masks_a_dataclass_instance():
    """json.dumps would flatten a dataclass with default=str, verbatim."""

    @dataclass
    class Plan:
        email: str

    masked = shadow.mask_pii_value(Plan(email="gary@truesight.me"))
    assert isinstance(masked, str) and "gary@truesight.me" not in masked
    assert "***@truesight.me" in masked


def test_mask_pii_value_leaves_a_dataclass_type_alone():
    """A class object is not a plan -- it must fall through to default=str."""

    @dataclass
    class Plan:
        email: str

    assert shadow.mask_pii_value(Plan) is Plan


def test_record_masks_the_plan_and_the_dedupe_key_too(tmp_path):
    path = tmp_path / "s.jsonl"
    shadow.record(
        flow="sales",
        mode="shadow",
        status="shadowed",
        text="t",
        plan={"rows": [{"email": "gary@truesight.me", "pix": "123.456.789-09"}]},
        dedupe_key="gary@truesight.me",
        path=path,
    )
    raw = path.read_text(encoding="utf-8")
    assert "gary@truesight.me" not in raw
    assert "123.456.789-09" not in raw
    entry = _read(path)[0]
    assert entry["dedupe_key"] == "***@truesight.me"
    assert entry["plan"]["rows"][0]["pix"] == "***09"


def test_record_appends_rather_than_overwrites(tmp_path):
    path = tmp_path / "s.jsonl"
    for key in ("a", "b"):
        shadow.record(
            flow="f", mode="shadow", status="shadowed", text="t", dedupe_key=key, path=path
        )
    assert [e["dedupe_key"] for e in _read(path)] == ["a", "b"]


def test_a_non_json_plan_is_stringified_rather_than_lost(tmp_path):
    """A plan is a dataclass today -- default=str beats dropping the entry."""

    @dataclass
    class Plan:
        rows: int

    path = tmp_path / "s.jsonl"
    shadow.record(
        flow="f", mode="shadow", status="shadowed", text="t", plan=Plan(rows=2), path=path
    )
    plan = _read(path)[0]["plan"]
    assert isinstance(plan, str) and "rows=2" in plan


def test_an_error_is_recorded_as_type_and_message(tmp_path):
    path = tmp_path / "s.jsonl"
    shadow.record(
        flow="f",
        mode="on",
        status="failed",
        text="t",
        error=ValueError("boom"),
        path=path,
    )
    assert _read(path)[0]["error"] == "ValueError: boom"


def test_record_creates_missing_parent_directories(tmp_path):
    path = tmp_path / "nested" / "deep" / "s.jsonl"
    assert shadow.record(flow="f", mode="shadow", status="shadowed", text="t", path=path) is True
    assert path.exists()


def test_an_unwritable_log_returns_false_and_warns_instead_of_raising(tmp_path, caplog):
    """A file where a directory must be: the write cannot happen, the event still can."""
    blocker = tmp_path / "blocker"
    blocker.write_text("i am a file", encoding="utf-8")
    with caplog.at_level("WARNING"):
        assert (
            shadow.record(
                flow="f",
                mode="shadow",
                status="shadowed",
                text="t",
                path=blocker / "sub" / "s.jsonl",
            )
            is False
        )
    assert "shadow log unwritable" in caplog.text


def test_record_uses_the_env_path_when_no_path_is_passed(monkeypatch, tmp_path):
    target = tmp_path / "fromenv.jsonl"
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_SHADOW_LOG", str(target))
    assert shadow.record(flow="f", mode="shadow", status="shadowed", text="t") is True
    assert target.exists()


def test_record_rotates_before_it_appends(tmp_path, monkeypatch):
    """A log at the cap is rolled to .1 first, so the new entry lands in a fresh file."""
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_SHADOW_MAX_BYTES", "200")
    path = tmp_path / "s.jsonl"
    for i in range(4):
        shadow.record(
            flow="f", mode="shadow", status="shadowed", text="t" * 60, dedupe_key=str(i), path=path
        )
    assert (tmp_path / "s.jsonl.1").exists()
    assert len(_read(path)) >= 1
