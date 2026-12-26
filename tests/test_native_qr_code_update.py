"""[KAN-282] [QR CODE UPDATE EVENT] native port -- parity with the Apps Script.

Every expectation here is taken from process_qr_code_updates.js (tokenomics). The
sheet layer is a fake holding the four tabs the flow touches, so the tests assert
the exact cells written, not just that "something" was written.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from truesight_dao_client.server.native import base, qr_code_update as qr
from truesight_dao_client.server.native.base import IntakeMeta, NativeContext, Submitter

QR_HEADERS = [""] * 36
for _i, _h in {
    0: "qr_code",
    3: "status",
    11: "Owner Email",
    20: "Manager \nName",
    25: "Stripe Session ID",
    26: "Sold Date",
    29: "Tree Guardian Name",
    34: "Buyer Name",
    35: "Tree Guardian Email",
}.items():
    QR_HEADERS[_i] = _h
TRACK_HEADERS = [
    "Telegram Chat Logs Line Number",
    "Telegram Update ID",
    "QR code",
    "Status",
    "User Email Address",
    "Manager Name",
    "Execution Time",
    "Script Name",
    "Stripe Session ID",
    "Shipping Provider",
    "Tracking Number",
    "Row Number",
    "QR Code",
    "Status Updated",
    "Email Updated",
    "Member Updated",
    "Processed Timestamp",
    "Processed By",
    "Guardian Name Updated",
    "Buyer Name Updated",
    "Tree Guardian Email Updated",
]
NOW = datetime(2026, 12, 21, 3, 4, 5, 678000, tzinfo=timezone.utc)


def _qr_row(code, owner="", guardian="", gemail=""):
    row = [""] * 36
    row[0], row[11], row[29], row[35] = code, owner, guardian, gemail
    return row


class FakeSheets:
    """In-memory stand-in for sheets.base with the calls the flow uses."""

    def __init__(self):
        self.qr = [QR_HEADERS, _qr_row("QR_A", owner="o@x.com"), _qr_row("QR_B")]
        self.stripe = [
            ["h"] * 16,
            self._stripe("cs_live_ONE", ""),
            self._stripe("cs_live_TWO", "QR_A"),
        ]
        self.track = [TRACK_HEADERS]
        self.chat = [["message_id"], ["Edgar_old"], ["Edgar_m_002"]]
        self.updates: list = []
        self.appends: list = []

    @staticmethod
    def _stripe(sess, qr_code):
        row = [""] * 16
        row[2], row[15] = sess, qr_code
        return row

    quoted_prefix = staticmethod(lambda tab: f"'{tab}'")

    def get_values(self, sid, rng):
        if "Agroverse QR codes" in rng:
            return self.qr
        if "Stripe" in rng:
            return self.stripe[1:]
        if "QR Code Update" in rng:
            if rng.endswith("A1:Z1"):
                return [TRACK_HEADERS]
            return [[r[1]] if len(r) > 1 else [] for r in self.track[1:]]
        if "Telegram Chat Logs" in rng:
            return self.chat
        raise AssertionError(rng)

    def append_row_raw(self, sid, rng, row):
        self.appends.append((sid, rng, row))
        self.track.append(list(row) + [""] * (21 - len(row)))
        return {}

    def batch_update(self, sid, data, key_path=None):
        self.updates.append((sid, data))
        self.keys = getattr(self, "keys", [])
        self.keys.append((data[0]["range"].split("!")[0].strip("'") if data else "", key_path))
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
    monkeypatch.setattr(qr, "sheets", f)
    return f


def _msg(**fields):
    lines = ["[QR CODE UPDATE EVENT]"] + [f"- {k}: {v}" for k, v in fields.items()] + ["--------"]
    return "\n".join(lines)


META = IntakeMeta(text="", update_id="Edgar_u_001", message_id="Edgar_m_002")


def _ctx(text, dry=False, intake=META):
    return NativeContext(
        text=text, flow=qr.FLOW, mode="shadow" if dry else "on", dry_run=dry, intake=intake
    )


# --- registration ---------------------------------------------------------------


def test_flow_is_registered_off_by_default_and_replaces_its_gas_action():
    assert qr.SPEC.event_tags == ("[QR CODE UPDATE EVENT]",)
    assert qr.SPEC.replaces_actions == ("processQrCodeUpdatesFromTelegramChatLogs",)
    assert qr.SPEC.claim is qr.claim and qr.SPEC.release is qr.release
    assert base.REGISTRY.get("qr_code_update", qr.SPEC) is qr.SPEC


# --- parse (extractQrCodeUpdateInfo) ------------------------------------------


def test_parse_every_field_and_canonical_status():
    u = qr.parse(
        _msg(
            **{
                "QR Code": "QR_A",
                "Associated Member": "Gary",
                "New Status": "on consignment",
                "New Email": "b@x.com",
                "Tree Guardian Name": "Kid",
                "Buyer Name": "Liz",
                "Tree Guardian Email": "g@x.com",
                "Guardian Override Signer": "admin@truesight.me",
            }
        )
    )
    assert (u.qr_code, u.member, u.status, u.email) == ("QR_A", "Gary", "ON CONSIGNMENT", "b@x.com")
    assert (u.guardian_name, u.buyer_name, u.guardian_email, u.override_signer) == (
        "Kid",
        "Liz",
        "g@x.com",
        "admin@truesight.me",
    )
    assert u.has_stripe_update is False


def test_parse_placeholders_invalid_values_and_buyer_alias():
    u = qr.parse(
        _msg(
            **{
                "QR Code": "QR_A",
                "New Status": "bogus",
                "Tree Guardian Name": "-- No change --",
                "Buyer": "Short Alias",
                "Tree Guardian Email": "not-an-email",
                "New Email": "nope",
            }
        )
    )
    assert (
        u.status is None
        and u.guardian_name is None
        and u.guardian_email is None
        and u.email is None
    )
    assert u.buyer_name == "Short Alias"
    assert (
        qr.parse(_msg(**{"QR Code": "Q", "Tree Guardian Email": "-- no change --"})).guardian_email
        is None
    )


def test_normalize_handles_crlf_dashes_nbsp_bom_and_escaped_newlines():
    raw = "﻿[QR CODE UPDATE EVENT]\\n– QR Code: QR_A\\n- New Status: SOLD"
    u = qr.parse(raw)
    assert (u.qr_code, u.status) == ("QR_A", "SOLD")
    assert qr.parse("[QR CODE UPDATE EVENT]\r\n- QR Code: X\r\n").qr_code == "X"
    assert qr.normalize(None) == ""


def test_parse_stripe_block_variants():
    u = qr.parse(
        _msg(
            **{
                "QR Code": "QR_A",
                "Stripe Session ID": "x cs_live_TWO y",
                "Shipping Provider": "UPS",
                "Tracking Number": "(none)",
            }
        )
    )
    assert u.has_stripe_update and u.stripe_session_id == "x cs_live_TWO y"
    assert (u.shipping_provider, u.tracking_number) == ("UPS", "")
    bare = qr.parse("[QR CODE UPDATE EVENT]\n- QR Code: Q\nStripe Session ID: cs_test_9\n")
    assert bare.has_stripe_update and bare.stripe_session_id == "cs_test_9"
    assert bare.shipping_provider == "" and bare.tracking_number == ""


def test_an_empty_session_line_captures_the_next_line_exactly_like_apps_script():
    r"""Parity quirk: `:\s*([^\n]*)` lets \s* cross the newline in JS too."""
    u = qr.parse("[QR CODE UPDATE EVENT]\n- QR Code: Q\n- Stripe Session ID: \n--------\n")
    assert u.stripe_session_id == "--------"


def test_canonical_session_id():
    assert qr.canonical_session_id("'=HYPERLINK(\"https://x/cs_live_ABC_1\")'") == "cs_live_ABC_1"
    assert qr.canonical_session_id("plain") == "plain"
    assert qr.canonical_session_id(None) == ""


def test_col_letter():
    assert [qr.col_letter(i) for i in (0, 25, 26, 29, 35, 701)] == [
        "A",
        "Z",
        "AA",
        "AD",
        "AJ",
        "ZZ",
    ]


def test_dedupe_key_is_the_qr_code():
    assert qr.dedupe_key(_msg(**{"QR Code": "QR_A"})) == "QR_A"
    assert qr.dedupe_key("nothing") == ""


# --- guardian guard: the eight self-check cases from testGuardianWriteGuard_ ---
# KAN-311: the signer is the VERIFIED Submitter, not the email typed in the text.
_ADMIN = Submitter("TrueSight Admin", "ADMIN@truesight.me")
_SOPHIA = Submitter("Sophia Truesight", "sophia@truesight.me")
_ATTACKER = Submitter("Attacker", "attacker@evil.com")


@pytest.mark.parametrize(
    "owner,existing,nxt,signer,require,allowed",
    [
        ("b@x.com", "", "Kid", None, True, True),
        ("b@x.com", "Kid", "Kid", None, True, True),
        ("b@x.com", "Kid", "Other", None, True, False),
        ("b@x.com", "Kid", "Other", _ADMIN, True, True),
        ("b@x.com", "Kid", "Other", _ATTACKER, True, False),
        # KAN-311: a bare string -- what the message text carries -- is never authority.
        ("b@x.com", "Kid", "Other", "ADMIN@truesight.me", True, False),
        ("", "", "Kid", None, True, False),
        ("", "", "b@x.com", None, False, True),
        ("", "old@x.com", "new@x.com", None, False, False),
    ],
)
def test_guardian_guard_matches_the_apps_script_self_check(
    owner, existing, nxt, signer, require, allowed
):
    assert qr.decide_guardian_write(owner, existing, nxt, signer, require).allowed is allowed


def test_guard_override_is_flagged_and_none_values_are_blank():
    assert qr.decide_guardian_write("o", "a", "b", _SOPHIA, True).overridden
    assert qr.decide_guardian_write(None, None, None, None, False).allowed


# --- build_plan / handle --------------------------------------------------------


def test_status_sold_stamps_sold_date_and_writes_tracking(fake):
    qr.claim(IntakeMeta(text="x", update_id="Edgar_u_001", message_id="Edgar_m_002"))
    plan = qr.handle(
        _ctx(
            _msg(
                **{
                    "QR Code": "QR_A",
                    "New Status": "SOLD",
                    "Associated Member": "Gary",
                    "Buyer Name": "Liz",
                }
            )
        )
    )
    assert plan.outcome == "updated" and plan.qr_row == 2
    cells = fake.cells("Agroverse QR codes")
    assert set(cells) == {"D2", "AA2", "U2", "AI2"}
    assert (cells["D2"], cells["U2"], cells["AI2"]) == ("SOLD", "Gary", "Liz")
    track = fake.cells("QR Code Update")
    # chat log row of Edgar_m_002 is row 3; tracking claim row is resolved from col B
    assert track["H2"] == qr.PROCESSED_BY and track["D2"] == "SOLD" and track["T2"] == "Liz"


def test_sold_date_is_written_in_the_sheet_timezone(fake):
    plan = qr.build_plan(qr.parse(_msg(**{"QR Code": "QR_A", "New Status": "SOLD"})), NOW)
    assert plan.cells["AA2"] == "2026-12-20 19:04:05"  # 03:04 UTC == 19:04 PST the previous day
    assert plan.tracking["G"] == "2026-12-21T03:04:05.678Z"


def test_guardian_name_refused_on_an_unowned_row_and_written_on_an_owned_one(fake):
    refused = qr.build_plan(qr.parse(_msg(**{"QR Code": "QR_B", "Tree Guardian Name": "Kid"})), NOW)
    assert refused.cells == {} and refused.outcome == "no updates made"
    assert "no Owner Email" in refused.refused[0]
    ok = qr.build_plan(
        qr.parse(
            _msg(
                **{"QR Code": "QR_A", "Tree Guardian Name": "Kid", "Tree Guardian Email": "g@x.com"}
            )
        ),
        NOW,
    )
    assert ok.cells == {"AD2": "Kid", "AJ2": "g@x.com"}


def test_setting_owner_email_first_lets_the_guardian_through_in_the_same_event(fake):
    plan = qr.build_plan(
        qr.parse(
            _msg(**{"QR Code": "QR_B", "New Email": "new@x.com", "Tree Guardian Name": "Kid"})
        ),
        NOW,
    )
    assert plan.cells == {"L3": "new@x.com", "AD3": "Kid"}


def test_an_existing_guardian_needs_an_allowlisted_override(fake):
    fake.qr[1][29] = "Old"
    denied = qr.build_plan(qr.parse(_msg(**{"QR Code": "QR_A", "Tree Guardian Name": "New"})), NOW)
    assert denied.cells == {} and "already holds" in denied.refused[0]
    allowed = qr.build_plan(
        qr.parse(
            _msg(
                **{
                    "QR Code": "QR_A",
                    "Tree Guardian Name": "New",
                    "Guardian Override Signer": "admin@truesight.me",
                }
            )
        ),
        NOW,
        verified_signer=_ADMIN,
    )
    assert allowed.cells == {"AD2": "New"}


def test_a_missing_guarded_header_refuses_rather_than_guessing(fake):
    fake.qr[0] = [h if h != "Tree Guardian Name" else "renamed" for h in QR_HEADERS]
    plan = qr.build_plan(qr.parse(_msg(**{"QR Code": "QR_A", "Tree Guardian Name": "Kid"})), NOW)
    assert plan.cells == {} and "header not found" in plan.refused[0]


def test_short_qr_rows_are_padded(fake):
    fake.qr[1] = ["QR_A"]
    plan = qr.build_plan(qr.parse(_msg(**{"QR Code": "QR_A", "Buyer Name": "Liz"})), NOW)
    assert plan.cells == {"AI2": "Liz"}


def test_a_header_row_shorter_than_the_written_column_still_writes(fake):
    fake.qr[0] = QR_HEADERS[:12]
    fake.qr[1] = ["QR_A"]
    plan = qr.build_plan(qr.parse(_msg(**{"QR Code": "QR_A", "Buyer Name": "Liz"})), NOW)
    assert plan.cells == {"AI2": "Liz"}


def test_no_qr_code_and_unknown_qr_code(fake):
    assert qr.build_plan(
        qr.parse("[QR CODE UPDATE EVENT]\n- New Status: SOLD"), NOW
    ).outcome.startswith("skipped")
    with pytest.raises(LookupError):
        qr.build_plan(qr.parse(_msg(**{"QR Code": "NOPE", "New Status": "SOLD"})), NOW)
    fake.qr = []
    with pytest.raises(LookupError):
        qr.build_plan(qr.parse(_msg(**{"QR Code": "QR_A"})), NOW)


# --- Stripe link (applyStripeCheckoutLinkForQrCode_) ---------------------------


def test_stripe_link_moves_the_qr_to_the_new_session(fake):
    plan = qr.build_plan(
        qr.parse(
            _msg(
                **{
                    "QR Code": "QR_A",
                    "Stripe Session ID": "cs_live_ONE",
                    "Shipping Provider": "UPS",
                    "Tracking Number": "1Z9",
                }
            )
        ),
        NOW,
    )
    assert plan.stripe_cells == {"P3": "", "M2": "UPS", "N2": "1Z9", "P2": "QR_A"}
    assert plan.cells == {"Z2": "cs_live_ONE"}


def test_stripe_unlink_clears_every_row_holding_the_qr(fake):
    plan = qr.build_plan(qr.parse(_msg(**{"QR Code": "QR_A", "Stripe Session ID": "(none)"})), NOW)
    assert plan.stripe_cells == {"P3": ""} and plan.cells == {"Z2": ""}


def test_stripe_unknown_session_raises_before_any_write(fake):
    with pytest.raises(RuntimeError, match="not found"):
        qr.handle(
            _ctx(
                _msg(
                    **{"QR Code": "QR_A", "Stripe Session ID": "cs_live_NOPE", "New Status": "SOLD"}
                )
            )
        )
    assert fake.updates == []


def test_stripe_empty_tab(fake):
    fake.stripe = [fake.stripe[0]]
    assert (
        qr.build_plan(
            qr.parse(_msg(**{"QR Code": "QR_A", "Stripe Session ID": "(none)"})), NOW
        ).stripe_cells
        == {}
    )
    with pytest.raises(RuntimeError, match="no data rows"):
        qr.build_plan(
            qr.parse(_msg(**{"QR Code": "QR_A", "Stripe Session ID": "cs_live_ONE"})), NOW
        )


# --- modes, claim / complete / release ---------------------------------------


def test_shadow_writes_nothing(fake):
    plan = qr.handle(
        _ctx(
            _msg(**{"QR Code": "QR_A", "New Status": "SOLD", "Stripe Session ID": "cs_live_ONE"}),
            dry=True,
        )
    )
    assert plan.outcome == "updated" and fake.updates == [] and fake.appends == []


def test_claim_writes_the_update_id_in_col_b_with_a_blank_row_number(fake):
    qr.claim(
        IntakeMeta(
            text=_msg(**{"QR Code": "QR_A"}), update_id="Edgar_u_001", message_id="Edgar_m_002"
        )
    )
    sid, rng, row = fake.appends[0]
    assert sid == qr.OPS_SHEET_ID and "QR Code Update" in rng
    assert row[0] == "" and row[1] == "Edgar_u_001" and row[2] == "QR_A" and row[7] == qr.CLAIMED_BY


def test_on_mode_completes_the_claim_row_with_the_chat_log_row(fake):
    qr.claim(IntakeMeta(text="x", update_id="Edgar_u_001", message_id="Edgar_m_002"))
    qr.handle(
        _ctx(
            _msg(**{"QR Code": "QR_A", "New Status": "MINTED", "Stripe Session ID": "cs_live_ONE"})
        )
    )
    track = fake.cells("QR Code Update")
    assert track["A2"] == 3 and track["H2"] == qr.PROCESSED_BY and track["I2"] == "cs_live_ONE"
    assert fake.cells("Stripe")["P2"] == "QR_A"


def test_no_change_outcome_is_recorded_and_missing_label_is_tolerated(fake, monkeypatch):
    qr.claim(IntakeMeta(text="x", update_id="Edgar_u_001", message_id="Edgar_m_002"))
    qr.handle(_ctx(_msg(**{"QR Code": "QR_B", "Tree Guardian Name": "Kid"})))
    assert fake.cells("QR Code Update")["H2"].endswith("no updates made")
    fake.updates.clear()
    monkeypatch.setattr(qr, "_header_index", lambda headers, label: -1)
    qr.handle(_ctx(_msg(**{"QR Code": "QR_A", "Buyer Name": "Liz"}), intake=META))
    assert "T2" not in fake.cells("QR Code Update")


def test_completion_fails_loudly_if_the_claim_row_vanished(fake):
    with pytest.raises(RuntimeError, match="vanished"):
        qr.handle(_ctx(_msg(**{"QR Code": "QR_A", "New Status": "SOLD"})))


def test_unknown_chat_log_row_is_written_blank(fake):
    qr.claim(IntakeMeta(text="x", update_id="Edgar_u_001", message_id="Edgar_m_002"))
    fake.chat = [["message_id"], []]
    qr.handle(_ctx(_msg(**{"QR Code": "QR_A", "New Status": "SOLD"})))
    assert fake.cells("QR Code Update")["A2"] == ""


def test_handle_without_intake_writes_the_qr_row_only(fake):
    qr.handle(_ctx(_msg(**{"QR Code": "QR_A", "New Status": "SOLD"}), intake=None))
    assert fake.cells("Agroverse QR codes")["D2"] == "SOLD" and fake.cells("QR Code Update") == {}


def test_release_blanks_a_and_b_so_the_cron_reprocesses(fake, caplog):
    qr.claim(IntakeMeta(text="x", update_id="Edgar_u_001", message_id="Edgar_m_002"))
    qr.release(META)
    assert fake.cells("QR Code Update") == {"A2:B2": "", "H2": qr.RELEASED_BY}
    fake.updates.clear()
    fake.track = [TRACK_HEADERS, []]
    qr.release(META)
    assert fake.updates == [] and "no claim row" in caplog.text


def test_stripe_cells_are_written_with_the_ledger_manager_key(fake, monkeypatch):
    # KAN-335: the Stripe tab is protected and the default listener SA is not on it.
    monkeypatch.setenv("DAO_PROTOCOL_CFR_PROGRAM_SA_JSON", "/keys/ledger_manager.json")
    qr.claim(IntakeMeta(text="x", update_id="Edgar_u_001", message_id="Edgar_m_002"))
    qr.handle(
        _ctx(
            _msg(
                **{
                    "QR Code": "QR_A",
                    "Stripe Session ID": "cs_live_ONE",
                    "Shipping Provider": "UPS",
                    "Tracking Number": "1Z9",
                }
            )
        )
    )
    keys = dict(fake.keys)
    assert keys[qr.STRIPE_TAB] == "/keys/ledger_manager.json"
    assert keys[qr.QR_TAB] is None
