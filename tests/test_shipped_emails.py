"""KAN-339: shipped email for non-Stripe sales (jobs/shipped_emails.py)."""

from __future__ import annotations

import pytest

from truesight_dao_client.server.config import get_settings
from truesight_dao_client.server.jobs import shipped_emails as se
from truesight_dao_client.server.native.sales_capture import CLAIMED_BY, RELEASED_BY

HEADER = [f"h{i}" for i in range(20)]


def row(
    qr="2024PAULO_20251067",
    date="20261226",
    status="ACCOUNTED",
    owner="buyer@example.com",
    session="",
    provider="UPS",
    tracking="1ZXG9979YN08909525",
    name="Luis De Leon",
    buyer_email="",
    sent=None,
):
    r = [""] * 20
    r[se.COL_QR] = qr
    r[se.COL_SALES_DATE] = date
    r[se.COL_STATUS] = status
    r[se.COL_OWNER_EMAIL] = owner
    r[se.COL_STRIPE_SESSION] = session
    r[se.COL_PROVIDER] = provider
    r[se.COL_TRACKING] = tracking
    r[se.COL_BUYER_NAME] = name
    r[se.COL_BUYER_EMAIL] = buyer_email
    if sent is not None:
        r.append(sent)
    return r


@pytest.mark.parametrize(
    "tracking,provider,url",
    [
        (
            "1ZXG9979YN08909525",
            "",
            "https://www.ups.com/track?loc=en_US&tracknum=1ZXG9979YN08909525",
        ),
        ("1z xg99", "", "https://www.ups.com/track?loc=en_US&tracknum=1ZXG99"),
        ("123456789012", "", "https://www.fedex.com/fedextrack/?trknbr=123456789012"),
        ("ABC", "FedEx Ground", "https://www.fedex.com/fedextrack/?trknbr=ABC"),
        ("ABC", "DHL", "https://www.dhl.com/us-en/home/tracking.html?tracking-id=ABC"),
        ("9400111899", "USPS", "https://tools.usps.com/go/TrackConfirmAction?tLabels=9400111899"),
        ("EX123456789US", "", "https://tools.usps.com/go/TrackConfirmAction?tLabels=EX123456789US"),
        ("XYZ", "UPS", "https://www.ups.com/track?loc=en_US&tracknum=XYZ"),
    ],
)
def test_tracking_url(tracking, provider, url):
    assert se.tracking_url(tracking, provider) == url


def test_eligible_row_becomes_parcel():
    parcels, stuck = se.pending_parcels([HEADER, row()], "20261226")
    assert stuck == []
    assert len(parcels) == 1
    p = parcels[0]
    assert (p.email, p.tracking, p.provider, p.buyer_name) == (
        "buyer@example.com",
        "1ZXG9979YN08909525",
        "UPS",
        "Luis De Leon",
    )
    assert p.qr_codes == ["2024PAULO_20251067"] and p.rows == [2]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"tracking": ""},
        {"owner": "", "buyer_email": ""},
        {"owner": "not-an-email"},
        {"session": "cs_live_abc"},  # Stripe orders stay with Apps Script until KAN-344
        {"status": "IGNORED: no price"},
        {"status": CLAIMED_BY},
        {"status": RELEASED_BY},
        {"date": "20261225"},  # before the cutoff
        {"date": ""},
        {"date": "garbage"},
        {"sent": "2026-12-27T00:00:00Z"},
    ],
)
def test_ineligible_rows_are_skipped(kwargs):
    parcels, stuck = se.pending_parcels([HEADER, row(**kwargs)], "20261226")
    assert parcels == [] and stuck == []


def test_buyer_email_wins_over_owner_email_and_dates_may_have_separators():
    parcels, _ = se.pending_parcels(
        [HEADER, row(buyer_email="b2@example.com", date="2026-12-27")], "20261226"
    )
    assert parcels[0].email == "b2@example.com"


def test_same_email_and_tracking_is_one_parcel():
    rows = [
        HEADER,
        row(qr="A_1"),
        row(qr="A_2", owner="BUYER@example.com", tracking="1zxg9979yn08909525"),
        row(qr="A_2"),  # same QR twice on the sheet: listed once
        row(qr="B_1", tracking="OTHER"),
    ]
    parcels, _ = se.pending_parcels(rows, "20261226")
    assert [(p.qr_codes, p.rows) for p in parcels] == [
        (["A_1", "A_2"], [2, 3, 4]),
        (["B_1"], [5]),
    ]


def test_stuck_rows_are_reported_not_resent():
    parcels, stuck = se.pending_parcels(
        [HEADER, row(sent="sending 2026-12-27T00:00:00Z")], "20261226"
    )
    assert parcels == [] and stuck == [2]


def test_message_body():
    p = se.Parcel(
        email="b@example.com",
        tracking="1ZXG9979YN08909525",
        provider="UPS",
        buyer_name="Luis De Leon",
        qr_codes=["2024PAULO_20251067", "X_2"],
    )
    subject, body = se.build_message(p)
    assert subject == "Your Agroverse order has shipped!"
    assert body.startswith("Hi Luis,")
    assert "shipped with UPS" in body
    assert "https://www.ups.com/track?loc=en_US&tracknum=1ZXG9979YN08909525" in body
    assert "  - 2024PAULO_20251067: https://truesight.me/qr/?id=2024PAULO_20251067" in body
    assert "  - X_2: https://truesight.me/qr/?id=X_2" in body
    assert se.REPLY_TO in body


def test_message_without_name_provider_or_qr():
    p = se.Parcel(email="b@example.com", tracking="9400", provider="", buyer_name=" ")
    _, body = se.build_message(p)
    assert body.startswith("Hello,")
    assert "shipped with the carrier" in body
    assert "QR code" not in body


# -- run() -----------------------------------------------------------------------------


@pytest.fixture
def env(monkeypatch, tmp_path):
    token = tmp_path / "gmail.json"
    token.write_text("{}")
    monkeypatch.setenv("DAO_PROTOCOL_SHIPPED_EMAIL_SINCE", "20261226")
    monkeypatch.setenv("DAO_PROTOCOL_GMAIL_TOKEN_JSON", str(token))
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def fake(monkeypatch):
    state = {"rows": [HEADER, row()], "writes": [], "sent": [], "fail": False}

    def get_values(sheet_id, a1, **_):
        state["read"] = (sheet_id, a1)
        return state["rows"]

    def batch_update(sheet_id, data, **_):
        state["writes"] += [(d["range"], d["values"][0][0]) for d in data]

    def gmail_send(msg, token_path, timeout):
        if state["fail"]:
            raise RuntimeError("gmail down")
        state["sent"].append(msg)

    monkeypatch.setattr(se.sheets, "get_values", get_values)
    monkeypatch.setattr(se.sheets, "batch_update", batch_update)
    monkeypatch.setattr(se.order_notification, "_gmail_send", gmail_send)
    monkeypatch.setattr(se, "_now", lambda: "2026-12-27T01:00:00Z")
    return state


def test_run_does_nothing_without_cutoff(monkeypatch, fake):
    monkeypatch.setenv("DAO_PROTOCOL_SHIPPED_EMAIL_SINCE", "")
    get_settings.cache_clear()
    assert se.run() == {"sent": 0, "failed": 0, "stuck": [], "would_send": []}
    assert "read" not in fake and fake["sent"] == []
    get_settings.cache_clear()


def test_run_sends_once_and_stamps_sending_then_time(env, fake):
    result = se.run()
    assert result["sent"] == 1 and result["failed"] == 0
    assert fake["read"] == (se.OPS_SHEET_ID, "'QR Code Sales'!A:U")
    assert fake["writes"] == [
        ("'QR Code Sales'!U1", "Shipped Email Sent"),
        ("'QR Code Sales'!U2", "sending 2026-12-27T01:00:00Z"),
        ("'QR Code Sales'!U2", "2026-12-27T01:00:00Z"),
    ]
    msg = fake["sent"][0]
    assert msg["To"] == "buyer@example.com"
    assert msg["From"] == "Agroverse <admin+edgar@truesight.me>"
    assert msg["Reply-To"] == "community@agroverse.shop"
    assert msg["Subject"] == "Your Agroverse order has shipped!"


def test_run_does_not_rewrite_existing_header(env, fake):
    fake["rows"] = [HEADER + ["Shipped Email Sent"], row()]
    se.run()
    assert ("'QR Code Sales'!U1", "Shipped Email Sent") not in fake["writes"]


def test_run_failed_send_clears_marker_for_retry_and_continues(env, fake):
    fake["rows"] = [HEADER, row(qr="A"), row(qr="B", tracking="T2")]
    fake["fail"] = True
    result = se.run()
    assert result == {"sent": 0, "failed": 2, "stuck": [], "would_send": []}
    assert fake["writes"][-1] == ("'QR Code Sales'!U3", "")
    assert ("'QR Code Sales'!U2", "") in fake["writes"]


def test_run_missing_gmail_token_counts_as_failure(env, fake, monkeypatch):
    monkeypatch.setenv("DAO_PROTOCOL_GMAIL_TOKEN_JSON", "/nonexistent/token.json")
    get_settings.cache_clear()
    assert se.run()["failed"] == 1
    assert fake["sent"] == []


def test_run_dry_run_writes_and_sends_nothing(env, fake):
    fake["rows"] = [HEADER, row(), row(qr="Z", sent="sending x")]
    result = se.run(dry_run=True)
    assert result["would_send"] == [
        {"rows": [2], "qr_codes": ["2024PAULO_20251067"], "tracking": "1ZXG9979YN08909525"}
    ]
    assert result["stuck"] == [3]
    assert fake["writes"] == [] and fake["sent"] == []


def test_run_empty_sheet(env, fake):
    fake["rows"] = []
    assert se.run()["sent"] == 0


def test_run_nothing_pending_writes_nothing(env, fake):
    fake["rows"] = [HEADER, row(sent="2026-12-26T23:00:00Z")]
    assert se.run()["sent"] == 0
    assert fake["writes"] == []


def test_main_prints_result(env, fake, capsys):
    se.main(["--dry-run"])
    assert "would_send" in capsys.readouterr().out


def test_now_is_utc_iso():
    import re

    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", se._now())
