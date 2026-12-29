"""[KAN-316] tests for the native [BATCH QR CODE REQUEST] flow.

Every branch of ``truesight_dao_client/server/native/batch_qr.py`` is exercised against an
in-process fake of the sheets layer: nothing here touches a spreadsheet, GitHub or Gmail.
"""

from __future__ import annotations

import re
from types import SimpleNamespace

import pytest

from truesight_dao_client.server.native import batch_qr as bq
from truesight_dao_client.server.native import currency_definition as cd
from truesight_dao_client.server.native.base import (
    REGISTRY,
    IntakeMeta,
    NativeContext,
    NotApplicable,
    Submitter,
)
from truesight_dao_client.server.sheets import base as real_sheets

CURRENCY = "Oscar Bahia 2024"
LEDGER = "https://agroverse.shop/agl13"
PK = "PUBKEY_ALICE"
MSG_ID = "M-100"
UPD_ID = "Edgar_U100"

ALICE = Submitter(name="Alice Grower", email="alice@example.com")


def request_text(**over) -> str:
    fields = {
        "Currency": CURRENCY,
        "Quantity": "3",
        "Expected Zip File": "oscar.zip",
        "Download Location": "Downloads",
        "Manager Name": "Bob Manager",
        "Timestamp": "2026-12-23T10:00:00Z",
    }
    fields.update(over)
    body = "\n".join(f"- {k}: {v}" for k, v in fields.items() if v is not None)
    return (
        f"{bq.TAG}\n{body}\n--------\n\nMy Digital Signature: {PK}\n\n"
        "Request Transaction ID: TX-1\n"
    )


def _col(letters: str) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    return n - 1


_A1 = re.compile(
    r"^'(?P<tab>(?:[^']|'')+)'!(?P<c1>[A-Z]+)(?P<r1>\d*)(?::(?P<c2>[A-Z]+)(?P<r2>\d*))?$"
)


class FakeSheets:
    """The sheets primitives batch_qr uses, over in-memory grids (row 1 = header)."""

    quoted_prefix = staticmethod(real_sheets.quoted_prefix)
    appended_rows = staticmethod(real_sheets.appended_rows)

    def __init__(self):
        self.tabs: dict = {}
        self.raise_tabs: set = set()
        self.none_tabs: set = set()
        self.calls: list = []
        self.append_response_empty = False

    def grid(self, sid, tab):
        return self.tabs.setdefault((sid, tab), [["header"]])

    @staticmethod
    def _parse(rng):
        m = _A1.match(rng)
        assert m, rng
        tab = m["tab"].replace("''", "'")
        c1 = _col(m["c1"])
        r1 = int(m["r1"]) if m["r1"] else 1
        c2 = _col(m["c2"]) if m["c2"] else c1
        r2 = int(m["r2"]) if m["r2"] else (r1 if not m["c2"] else None)
        return tab, c1, r1, c2, r2

    def get_values(self, sid, rng, *a, **k):
        tab, c1, r1, c2, r2 = self._parse(rng)
        if tab in self.raise_tabs:
            raise RuntimeError(f"boom {tab}")
        if tab in self.none_tabs:
            return None
        grid = self.grid(sid, tab)
        last = len(grid) if r2 is None else min(r2, len(grid))
        out = [list(row[c1 : c2 + 1]) for row in grid[r1 - 1 : last]]
        return out

    def _ensure(self, grid, row, width):
        while len(grid) < row:
            grid.append([])
        while len(grid[row - 1]) < width:
            grid[row - 1].append("")

    def append_row_raw(self, sid, rng, row, *a, **k):
        tab = self._parse(rng)[0]
        self.calls.append(("append", tab, list(row)))
        self.grid(sid, tab).append(list(row))

    def append_rows(self, sid, rng, rows, *a, **k):
        tab = self._parse(rng)[0]
        self.calls.append(("append_rows", tab, [list(r) for r in rows]))
        grid = self.grid(sid, tab)
        start = len(grid) + 1
        grid.extend(list(r) for r in rows)
        if self.append_response_empty:
            return {}
        return {"updates": {"updatedRange": f"'{tab}'!A{start}:Z{start + len(rows) - 1}"}}

    def batch_update(self, sid, data, *a, **k):
        self.calls.append(("batch_update", [d["range"] for d in data]))
        for item in data:
            tab, c1, r1, c2, r2 = self._parse(item["range"])
            grid = self.grid(sid, tab)
            for dr, vals in enumerate(item["values"]):
                self._ensure(grid, r1 + dr, c1 + len(vals))
                for dc, v in enumerate(vals):
                    grid[r1 + dr - 1][c1 + dc] = v


@pytest.fixture
def fs(monkeypatch):
    fake = FakeSheets()
    monkeypatch.setattr(bq, "sheets", fake)
    return fake


def chat_row(update_id=UPD_ID, message_id=MSG_ID, sig="success", text=None):
    row = [""] * 19
    row[0] = update_id
    row[1] = "chat-1"
    row[2] = "Edgar"
    row[3] = message_id
    row[6] = text if text is not None else request_text()
    row[11] = "20261223"
    row[15] = sig
    return row


def currency_row(name=CURRENCY, serializable="TRUE", ledger=LEDGER, year="2024"):
    return [
        name,
        25,
        serializable,
        "img.png",
        "https://agroverse.shop/oscar",
        ledger,
        "Oscar Farm",
        "Bahia",
        "Brazil",
        year,
    ]


def seed(fs, *, chat=True, currency=True, listing=(LEDGER,), sigs=True, codes=()):
    if chat:
        fs.grid(bq.OPS_SHEET_ID, bq.CHAT_LOGS_TAB).append(chat_row())
    if currency:
        fs.grid(bq.MAIN_LEDGER_ID, bq.CURRENCIES_TAB).append(currency_row())
    if listing is not None:
        g = fs.grid(bq.MAIN_LEDGER_ID, bq.SHIPMENT_LEDGER_LISTING_TAB)
        for url in listing:
            g.append([""] * 11 + [url])
    if sigs:
        fs.grid(bq.MAIN_LEDGER_ID, bq.SIGNATURES_TAB).append(
            ["Alice Grower", "", "", "ACTIVE", PK, "alice-sig@example.com"]
        )
    g = fs.grid(bq.MAIN_LEDGER_ID, bq.QR_CODES_TAB)
    for code in codes:
        g.append([code])


@pytest.fixture
def quiet(monkeypatch):
    """No network: webhook and email are recorded, not sent."""
    sent = SimpleNamespace(webhook=[], email=[])

    def fake_webhook(*args):
        sent.webhook.append(args)
        return True, "ok"

    def fake_email(*args):
        sent.email.append(args)
        return True

    monkeypatch.setattr(bq, "trigger_batch_github_webhook", fake_webhook)
    monkeypatch.setattr(bq, "send_email_notification", fake_email)
    monkeypatch.setattr(bq, "qr_date_str", lambda: "20261223")
    return sent


def ctx(
    text=None, submitter=ALICE, message_id=MSG_ID, update_id=UPD_ID, intake=True, dry_run=False
):
    text = text if text is not None else request_text()
    meta = IntakeMeta(text=text, update_id=update_id, message_id=message_id) if intake else None
    return NativeContext(
        text=text, flow=bq.FLOW, mode="on", intake=meta, submitter=submitter, dry_run=dry_run
    )


# --------------------------------------------------------------------------- small helpers


def test_small_helpers():
    assert bq._cell(["a", None], 1) == ""
    assert bq._cell(["a"], 5) == ""
    assert bq._s(None) == ""
    assert bq._text("=SUM(1)") == "'=SUM(1)"
    assert bq._text("plain") == "plain"
    assert bq._text(5) == 5
    assert bq._js_int("1,200 bars") == 1200
    assert bq._js_int("none") == 0
    assert bq.is_signature_verification_success(" Success ")
    assert not bq.is_signature_verification_success("failed")
    assert "column P = (blank)" in bq.sig_failure_notes("")
    assert "column P = bad" in bq.sig_failure_notes("bad")


def test_parse_full_and_defaults():
    d = bq.parse(request_text())
    assert (d.currency, d.quantity, d.expected_zip_file) == (CURRENCY, 3, "oscar.zip")
    assert d.download_location == "Downloads"
    assert d.manager_name == "Bob Manager"
    assert d.timestamp == "2026-12-23T10:00:00Z"
    assert d.digital_signature == PK
    assert d.request_transaction_id == "TX-1"
    empty = bq.parse(None)
    assert (empty.currency, empty.quantity, empty.expected_zip_file) == ("Unknown", 0, "N/A")
    assert empty.download_location == "N/A" and empty.manager_name == ""
    assert empty.digital_signature is None and empty.request_transaction_id is None


def test_dedupe_key():
    assert bq.dedupe_key(request_text()) == "TX-1"
    assert bq.dedupe_key("") == ""


# --------------------------------------------------------------------------- lookups


def test_find_contributor_by_signature(fs):
    g = fs.grid(bq.MAIN_LEDGER_ID, bq.SIGNATURES_TAB)
    g.append(["Old Alice", "", "", "INACTIVE", PK])
    g.append(["Alice", "", "", "ACTIVE", PK])
    g.append(["Later Alice", "", "", "REVOKED", PK])
    g.append(["Other", "", "", "ACTIVE", "OTHER"])
    assert bq.find_contributor_by_signature(PK) == "Alice"
    assert bq.find_contributor_by_signature("") is None
    assert bq.find_contributor_by_signature("NOPE") is None
    g.append(["", "", "", "REVOKED", "ONLYBLANK"])
    assert bq.find_contributor_by_signature("ONLYBLANK") is None


def test_find_contributor_fallback_last_match(fs):
    g = fs.grid(bq.MAIN_LEDGER_ID, bq.SIGNATURES_TAB)
    g.append(["First", "", "", "INACTIVE", PK])
    g.append(["Second", "", "", "INACTIVE", PK])
    assert bq.find_contributor_by_signature(PK) == "Second"


def test_contributor_email_for_signature(fs):
    assert bq.contributor_email_for_signature(None) is None
    g = fs.grid(bq.MAIN_LEDGER_ID, bq.SIGNATURES_TAB)
    g.append(["A", "", "", "", PK, ""])
    g.append(["A", "", "", "", PK, "a@example.com"])
    assert bq.contributor_email_for_signature(PK) == "a@example.com"
    assert bq.contributor_email_for_signature("NOPE") is None
    fs.raise_tabs.add(bq.SIGNATURES_TAB)
    assert bq.contributor_email_for_signature(PK) is None


def test_find_existing_qr_generation_row(fs):
    assert bq.find_existing_qr_generation_row("") is None
    g = fs.grid(bq.OPS_SHEET_ID, bq.QR_GEN_TAB)
    g.append(["u", "", "", "M-1"])
    g.append(["u", "", "", "M-2"])
    assert bq.find_existing_qr_generation_row("M-2") == 3
    assert bq.find_existing_qr_generation_row("M-9") is None


def test_chat_log_row(fs):
    assert bq.chat_log_row(None) is None
    seed(fs, currency=False, listing=None, sigs=False)
    row, values = bq.chat_log_row(UPD_ID)
    assert row == 2 and values[3] == MSG_ID
    assert bq.chat_log_row("nope") is None


def test_submission_text_by_message_id(fs):
    assert bq.get_telegram_submission_text_by_message_id("") == ""
    seed(fs, currency=False, listing=None, sigs=False)
    assert bq.get_telegram_submission_text_by_message_id(MSG_ID).startswith(bq.TAG)
    assert bq.get_telegram_submission_text_by_message_id("other") == ""
    fs.raise_tabs.add(bq.CHAT_LOGS_TAB)
    assert bq.get_telegram_submission_text_by_message_id(MSG_ID) == ""


# --------------------------------------------------------------------------- ledger guard


@pytest.mark.parametrize(
    "url,want",
    [
        ("", ""),
        ("https://agroverse.shop/shipments/agl13/index.html", "AGL13"),
        ("https://agroverse.shop/agl4", "AGL4"),
        ("https://truesight.me/sunmint/bec", "BEC"),
        ("https://truesight.me/ledgers/main/?x=1", "MAIN"),
        ("///", ""),
    ],
)
def test_extract_ledger_id(url, want):
    assert bq.extract_ledger_id(url) == want


@pytest.mark.parametrize(
    "url,want",
    [
        ("", ""),
        ("https://example.com/agl13", "https://example.com/agl13"),
        ("https://agroverse.shop/about", "https://agroverse.shop/about"),
        ("https://www.agroverse.shop/shipments/agl13/index.html?x#y", LEDGER),
        ("/agl13/", LEDGER),
    ],
)
def test_canonical_ledger_url(url, want):
    assert bq.canonical_ledger_url(url) == want


def test_build_valid_ledger_listing(fs):
    g = fs.grid(bq.MAIN_LEDGER_ID, bq.SHIPMENT_LEDGER_LISTING_TAB)
    g.append([""] * 11 + [""])
    g.append([""] * 11 + ["https://agroverse.shop/shipments/agl13"])
    g.append([""] * 11 + ["///"])
    assert bq.build_valid_ledger_listing() == {"AGL13": LEDGER}


def test_build_valid_ledger_listing_disabled(fs):
    fs.raise_tabs.add(bq.SHIPMENT_LEDGER_LISTING_TAB)
    assert bq.build_valid_ledger_listing() is None
    fs.raise_tabs.clear()
    fs.none_tabs.add(bq.SHIPMENT_LEDGER_LISTING_TAB)
    assert bq.build_valid_ledger_listing() is None


def test_canonical_from_listing():
    listing = {"AGL13": LEDGER}
    assert bq.canonical_ledger_url_from_listing("", listing) == ""
    assert bq.canonical_ledger_url_from_listing(LEDGER, None) == ""
    assert bq.canonical_ledger_url_from_listing("https://x/agl13", listing) == LEDGER
    assert bq.canonical_ledger_url_from_listing("https://x/agl99", listing) == ""


def test_validate_ledger_url():
    listing = {"AGL13": LEDGER}
    ids = {"AGL13": True}
    assert bq.validate_ledger_url("anything", None, None) is None
    assert bq.validate_ledger_url("", ids, listing) == "it is blank"
    assert bq.validate_ledger_url("///", ids, listing).startswith("cannot parse")
    assert "not listed in" in bq.validate_ledger_url("https://agroverse.shop/agl99", ids, listing)
    bad = bq.validate_ledger_url("https://agroverse.shop/shipments/agl13", ids, listing)
    assert "not the canonical" in bad and "KAN-208" in bad
    assert bq.validate_ledger_url(LEDGER, ids, listing) is None


# --------------------------------------------------------------------------- currency


def test_find_currency_in_agroverse(fs):
    assert bq.find_currency_in_agroverse("") is None
    g = fs.grid(bq.MAIN_LEDGER_ID, bq.CURRENCIES_TAB)
    g.append(currency_row(name="Not Serial", serializable="FALSE"))
    g.append(currency_row(name="Bool Serial", serializable=True))
    g.append(currency_row())
    assert bq.find_currency_in_agroverse("not serial") is None
    assert bq.find_currency_in_agroverse("bool serial")["product_name"] == "Bool Serial"
    got = bq.find_currency_in_agroverse(CURRENCY.upper())
    assert got == {
        "product_name": CURRENCY,
        "product_image": "img.png",
        "landing_page": "https://agroverse.shop/oscar",
        "ledger": LEDGER,
        "farm_name": "Oscar Farm",
        "state": "Bahia",
        "country": "Brazil",
        "year": "2024",
    }
    assert bq.find_currency_in_agroverse("missing") is None


DEFINE = (
    "- Landing Page: https://agroverse.shop/x\n- Ledger: " + LEDGER + "\n- Farm Name: F\n"
    "- State: S\n- Country: C\n- Year: 2025\n"
)


@pytest.fixture
def cd_calls(monkeypatch):
    calls = SimpleNamespace(exists=False, sku=None, inserted=[], sorted=0)
    monkeypatch.setattr(cd, "currency_definition_record_exists", lambda name: calls.exists)
    monkeypatch.setattr(cd, "resolve_serializable_from_sku_stock", lambda sku: calls.sku)
    monkeypatch.setattr(cd, "insert_currency_definition_record", calls.inserted.append)

    def _sort():
        calls.sorted += 1
        return True

    monkeypatch.setattr(cd, "sort_currencies_az", _sort)
    return calls


def test_auto_define_guards(cd_calls):
    assert bq.auto_define_currency_if_missing("", "X") is False
    assert bq.auto_define_currency_if_missing("text", "") is False
    cd_calls.exists = True
    assert bq.auto_define_currency_if_missing(DEFINE, "X") is False
    cd_calls.exists = False
    assert bq.auto_define_currency_if_missing("- Ledger: x\n", "X") is False
    assert cd_calls.inserted == []


def test_auto_define_inserts(cd_calls):
    assert bq.auto_define_currency_if_missing(DEFINE, "New Bar") is True
    (details,) = cd_calls.inserted
    assert details.currency == "New Bar" and details.year == "2025"
    assert cd_calls.sorted == 1


def test_auto_define_sku_inference(cd_calls):
    text = DEFINE + "- SKU Product ID: sku-1\n"
    cd_calls.sku = False
    assert bq.auto_define_currency_if_missing(text, "X") is False
    cd_calls.sku = True
    assert bq.auto_define_currency_if_missing(text, "X") is True
    cd_calls.sku = None
    assert bq.auto_define_currency_if_missing(text, "X") is True
    assert bq.auto_define_currency_if_missing(text + "- Serializable: FALSE\n", "X") is False


def test_auto_define_swallows_errors(cd_calls, monkeypatch):
    def boom(details):
        raise RuntimeError("sheets down")

    monkeypatch.setattr(cd, "insert_currency_definition_record", boom)
    assert bq.auto_define_currency_if_missing(DEFINE, "X") is False


# --------------------------------------------------------------------------- QR values


def test_qr_date_and_year(monkeypatch):
    assert re.fullmatch(r"\d{8}", bq.qr_date_str())
    assert bq.qr_year_prefix("2024") == "2024"
    assert re.fullmatch(r"\d{4}", bq.qr_year_prefix(""))


def test_last_non_empty_row(fs):
    assert bq.find_last_non_empty_row_in_column_a() == 1
    g = fs.grid(bq.MAIN_LEDGER_ID, bq.QR_CODES_TAB)
    g.extend([["a"], ["b"], [""]])
    assert bq.find_last_non_empty_row_in_column_a() == 3


def test_running_number_is_per_prefix_and_date(fs):
    seed(
        fs,
        chat=False,
        currency=False,
        listing=None,
        sigs=False,
        codes=(
            "2024_20261223_2",
            "2024_20261223_7",
            "2025_20261223_40",
            "2024_20261222_99",
            "2024OSCAR_20260121_12",
            "junk",
        ),
    )
    assert bq.find_next_running_number("2024", "20261223") == 8
    assert bq.find_next_running_number("2030", "20261223") == 1
    assert bq.generate_qr_code_values("2024", "20261223", 2) == [
        "2024_20261223_8",
        "2024_20261223_9",
    ]


def test_batch_id_and_zip_name():
    assert re.fullmatch(r"BATCH_\d{8}_\d{6}_[A-Z0-9]{6}", bq.generate_batch_id())
    assert bq.generate_zip_file_name("Oscar's Bar  2024!", "B1") == "Oscars_Bar_2024_B1.zip"


def test_create_qr_code_row_is_26_columns():
    row = bq.create_qr_code_row(
        "2024_20261223_1", {"product_name": CURRENCY, "ledger": LEDGER}, " Bob "
    )
    assert len(row) == 26
    assert row[0] == "2024_20261223_1" and row[2] == LEDGER and row[3] == "MINTED"
    assert row[19] == 25 and row[20] == "Bob" and row[21:] == [""] * 5


def test_append_qr_rows_single_call(fs):
    resp = bq.append_qr_rows([["=x"], ["y"]])
    assert fs.calls == [("append_rows", bq.QR_CODES_TAB, [["'=x"], ["y"]])]
    assert real_sheets.appended_rows(resp) == [2, 3]


# --------------------------------------------------------------------------- pipeline


class _Resp:
    def __init__(self, code, text=""):
        self.status_code = code
        self.text = text


def test_webhook_without_token(monkeypatch):
    monkeypatch.delenv(bq.GITHUB_PAT_ENV, raising=False)
    ok, msg = bq.trigger_batch_github_webhook(2, 4, "z.zip", "Alice", "M", "")
    assert ok is False and "not configured" in msg


def test_webhook_success_and_payload(monkeypatch):
    monkeypatch.setenv(bq.GITHUB_PAT_ENV, "tok")
    seen = {}

    def post(url, headers, data, timeout):
        seen.update(url=url, headers=headers, data=data)
        return _Resp(204)

    monkeypatch.setattr(bq.requests, "post", post)
    ok, msg = bq.trigger_batch_github_webhook(2, 4, "z.zip", "Alice", "M-1", "")
    assert ok and "rows 2-4" in msg
    assert seen["url"].endswith("/repos/TrueSightDAO/tokenomics/dispatches")
    assert seen["headers"]["Authorization"] == "token tok"
    import json

    payload = json.loads(seen["data"])
    assert payload["event_type"] == "qr-code-batch-generation"
    cp = payload["client_payload"]
    assert (cp["start_row"], cp["end_row"], cp["manager_name"], cp["message_id"]) == (
        "2",
        "4",
        "Alice",
        "M-1",
    )


def test_webhook_failure_and_error(monkeypatch):
    monkeypatch.setenv(bq.GITHUB_PAT_ENV, "tok")
    monkeypatch.setattr(bq.requests, "post", lambda *a, **k: _Resp(422, "bad"))
    ok, msg = bq.trigger_batch_github_webhook(2, 4, "z", None, "M", "Mgr")
    assert ok is False and "422 - bad" in msg

    def boom(*a, **k):
        raise OSError("no route")

    monkeypatch.setattr(bq.requests, "post", boom)
    ok, msg = bq.trigger_batch_github_webhook(2, 4, "z", "A", "M", "")
    assert ok is False and "no route" in msg


# --------------------------------------------------------------------------- email


def test_email_body():
    body = bq.email_body(CURRENCY, 3, "B1", "z.zip", "https://x/z.zip", 10, 12)
    assert "- Currency: " + CURRENCY in body
    assert "- Total Records: 3" in body
    assert "TrueSight DAO QR Code System" in body


def _settings(token):
    return SimpleNamespace(gmail_token_json=token, tree_notification_from="", gmail_timeout_s=5)


def test_email_skipped_without_token(monkeypatch, tmp_path):
    monkeypatch.setattr(bq, "get_settings", lambda: _settings(""))
    assert bq.send_email_notification("a@x", CURRENCY, 1, "B", "z", "u", 2, 2) is False
    monkeypatch.setattr(bq, "get_settings", lambda: _settings(str(tmp_path / "missing.json")))
    assert bq.send_email_notification("a@x", CURRENCY, 1, "B", "z", "u", 2, 2) is False


def test_email_sent_and_failed(monkeypatch, tmp_path):
    token = tmp_path / "t.json"
    token.write_text("{}")
    monkeypatch.setattr(bq, "get_settings", lambda: _settings(str(token)))
    sent = []
    monkeypatch.setattr(bq.order_notification, "_gmail_send", lambda msg, p, t: sent.append(msg))
    assert bq.send_email_notification("a@x", CURRENCY, 1, "B", "z", "u", 2, 2) is True
    assert sent[0]["To"] == "a@x" and sent[0]["Subject"] == bq.EMAIL_SUBJECT
    assert sent[0]["From"] == bq.DEFAULT_FROM

    def boom(*a):
        raise RuntimeError("smtp")

    monkeypatch.setattr(bq.order_notification, "_gmail_send", boom)
    assert bq.send_email_notification("a@x", CURRENCY, 1, "B", "z", "u", 2, 2) is False


# --------------------------------------------------------------------------- writers


def test_qr_generation_row_layout():
    row = bq.qr_generation_row(
        chat_row=chat_row(),
        contributor_name="Alice",
        message_text="t",
        status="PENDING",
        expected_zip_file="z.zip",
    )
    assert len(row) == 15
    assert row[:4] == [UPD_ID, "chat-1", "Edgar", MSG_ID]
    assert row[6] == "20261223" and row[10] == "z.zip" and row[11] == "PENDING"
    assert row[12] == "" and row[13] == "" and row[14] == ""


def test_set_status(fs):
    assert bq.set_qr_generation_status("M-x", "FAILED") is False
    fs.grid(bq.OPS_SHEET_ID, bq.QR_GEN_TAB).append([""] * 3 + ["M-1"] + [""] * 11)
    assert bq.set_qr_generation_status("M-1", "FAILED") is True
    assert fs.calls[-1] == ("batch_update", ["'QR Code Generation'!L2"])
    bq.set_qr_generation_status(
        "M-1", "PROCESSING", processing_notes="n", zip_file_url="u", start_row=5, end_row=6
    )
    row = fs.grid(bq.OPS_SHEET_ID, bq.QR_GEN_TAB)[1]
    assert (row[7], row[8], row[9], row[11], row[13]) == ("5", "6", "u", "PROCESSING", "n")


# --------------------------------------------------------------------------- mint


def test_create_records_success(fs, quiet):
    seed(fs, codes=("2024_20261223_4",))
    result = bq.create_qr_records(bq.parse(request_text()), "Alice", MSG_ID, "Bob")
    assert result.success
    assert result.codes == ["2024_20261223_5", "2024_20261223_6", "2024_20261223_7"]
    assert (result.start_row, result.end_row) == (3, 5)
    assert result.zip_file_name == "oscar.zip"
    assert result.zip_file_url == bq.ZIP_FILE_DOWNLOAD_BASE_URL + "oscar.zip"
    appends = [c for c in fs.calls if c[0] == "append_rows"]
    assert len(appends) == 1 and len(appends[0][2]) == 3
    assert appends[0][2][0][20] == "Bob"
    assert quiet.webhook == [(3, 5, "oscar.zip", "Alice", MSG_ID, "Bob")]


def test_create_records_falls_back_when_response_empty(fs, quiet):
    seed(fs)
    fs.append_response_empty = True
    details = bq.parse(request_text(**{"Expected Zip File": None}))
    result = bq.create_qr_records(details, "Alice", MSG_ID, "")
    assert (result.start_row, result.end_row) == (2, 4)
    assert result.zip_file_name == "N/A"  # GAS extractExpectedZipFile default, kept
    assert quiet.webhook[0][5] == "Alice"


def test_create_records_canonicalises_ledger_when_guard_disabled(fs, quiet):
    seed(fs, listing=None)
    fs.grid(bq.MAIN_LEDGER_ID, bq.CURRENCIES_TAB)[1][5] = "https://agroverse.shop/shipments/agl13"
    fs.raise_tabs.add(bq.SHIPMENT_LEDGER_LISTING_TAB)
    result = bq.create_qr_records(bq.parse(request_text()), "Alice", MSG_ID, "")
    assert result.success
    rows = [c for c in fs.calls if c[0] == "append_rows"][0][2]
    assert rows[0][2] == LEDGER


def test_create_records_unknown_currency(fs, quiet, cd_calls):
    seed(fs, currency=False)
    result = bq.create_qr_records(bq.parse(request_text()), "Alice", MSG_ID, "", request_text())
    assert result.success is False and result.error == f"Currency not found: {CURRENCY}"
    assert not [c for c in fs.calls if c[0] == "append_rows"]


def test_create_records_auto_defines_from_chat_log(fs, quiet, monkeypatch):
    seed(fs, currency=False)
    looked = []

    def define(text, name):
        looked.append(text)
        fs.grid(bq.MAIN_LEDGER_ID, bq.CURRENCIES_TAB).append(currency_row())
        return True

    monkeypatch.setattr(bq, "auto_define_currency_if_missing", define)
    result = bq.create_qr_records(bq.parse(request_text()), "Alice", MSG_ID, "")
    assert result.success and looked[0].startswith(bq.TAG)


def test_create_records_bad_ledger(fs, quiet):
    seed(fs, listing=("https://agroverse.shop/agl4",))
    result = bq.create_qr_records(bq.parse(request_text()), "Alice", MSG_ID, "")
    assert result.success is False
    assert result.error.startswith(f'Refusing to mint "{CURRENCY}"')
    assert "Shipment Ledger Listing col L before generating QR codes." in result.error


def test_create_records_zero_quantity(fs, quiet):
    seed(fs)
    result = bq.create_qr_records(bq.parse(request_text(Quantity="0")), "Alice", MSG_ID, "")
    assert result.success is False and "at least 1" in result.error


# --------------------------------------------------------------------------- claim


def meta(text=None, message_id=MSG_ID):
    return IntakeMeta(text=text or request_text(), update_id=UPD_ID, message_id=message_id)


def test_claim_appends_marker_row(fs):
    bq.claim(meta())
    row = fs.grid(bq.OPS_SHEET_ID, bq.QR_GEN_TAB)[1]
    assert row[0] == UPD_ID and row[3] == MSG_ID and row[11] == bq.STATUS_CLAIMED
    assert len(row) == bq.QR_GEN_WIDTH
    assert bq.open_claims() == [UPD_ID]


def test_claim_refusals(fs):
    with pytest.raises(NotApplicable):
        bq.claim(meta(message_id=""))
    with pytest.raises(NotApplicable):
        bq.claim(meta(text=f"{bq.TAG}\nnothing here"))
    fs.grid(bq.OPS_SHEET_ID, bq.QR_GEN_TAB).append(["x", "", "", MSG_ID])
    with pytest.raises(NotApplicable):
        bq.claim(meta())


def test_release_blanks_only_our_claim(fs):
    bq.release(meta())  # nothing to release
    assert fs.calls == []
    g = fs.grid(bq.OPS_SHEET_ID, bq.QR_GEN_TAB)
    g.append([UPD_ID, "", "", MSG_ID] + [""] * 7 + ["PROCESSING", "", "", ""])
    bq.release(meta())
    assert g[1][11] == "PROCESSING"
    bq.claim(meta(message_id="M-2"))
    bq.release(meta(message_id="M-2"))
    assert g[2] == [""] * bq.QR_GEN_WIDTH
    assert bq.open_claims() == []
    assert bq.claimed_qr_gen_row("") is None


# --------------------------------------------------------------------------- handler


def test_handle_rejects_other_tags(fs):
    with pytest.raises(NotApplicable):
        bq.handle(ctx(text="[SOMETHING ELSE]"))


def test_handle_leaves_foreign_row_alone(fs):
    fs.grid(bq.OPS_SHEET_ID, bq.QR_GEN_TAB).append(["x", "", "", MSG_ID] + [""] * 7 + ["PENDING"])
    with pytest.raises(NotApplicable):
        bq.handle(ctx())


def test_handle_needs_chat_row(fs):
    with pytest.raises(NotApplicable):
        bq.handle(ctx())


def test_handle_full_success_fills_claim(fs, quiet):
    seed(fs)
    bq.claim(meta())
    plan = bq.handle(ctx())
    assert plan.outcome == bq.STATUS_PROCESSING
    assert plan.contributor == "Alice Grower" and plan.manager == "Bob Manager"
    assert plan.qr_gen_row == 2 and len(plan.qr_codes) == 3
    g = fs.grid(bq.OPS_SHEET_ID, bq.QR_GEN_TAB)
    assert len(g) == 2  # filled in place, never a second row
    row = g[1]
    assert row[4] == "Alice Grower" and row[11] == bq.STATUS_PROCESSING
    assert row[13].startswith("QR codes created in Agroverse spreadsheet. Batch ID: BATCH_")
    assert row[13].endswith("GitHub webhook triggered successfully.")
    assert row[9] == bq.ZIP_FILE_DOWNLOAD_BASE_URL + "oscar.zip"
    assert (row[7], row[8]) == ("2", "4")
    assert quiet.email[0][0] == "alice@example.com"
    assert plan.email_to == "alice@example.com" and plan.email_sent is True


def test_handle_appends_without_claim_and_uses_signature_fallbacks(fs, quiet, monkeypatch):
    seed(fs)
    monkeypatch.setattr(bq, "trigger_batch_github_webhook", lambda *a: (False, "Response: 500 - x"))
    plan = bq.handle(ctx(submitter=None, text=request_text(**{"Manager Name": None})))
    assert plan.contributor == "Alice Grower" and plan.manager == "Alice Grower"
    g = fs.grid(bq.OPS_SHEET_ID, bq.QR_GEN_TAB)
    assert len(g) == 2 and plan.qr_gen_row == 2
    assert g[1][13].endswith("GitHub webhook failed: Response: 500 - x")
    assert quiet.email[0][0] == "alice-sig@example.com"


def test_handle_without_any_email(fs, quiet):
    seed(fs, sigs=False)
    plan = bq.handle(ctx(submitter=Submitter(name="Alice Grower", email="")))
    assert plan.outcome == bq.STATUS_PROCESSING
    assert quiet.email == [] and plan.email_to == ""


def test_handle_unknown_contributor(fs, quiet):
    seed(fs, sigs=False)
    plan = bq.handle(ctx(submitter=None))
    assert plan.contributor == "Unknown"


def test_handle_signature_not_verified(fs, quiet):
    seed(fs, chat=False)
    fs.grid(bq.OPS_SHEET_ID, bq.CHAT_LOGS_TAB).append(chat_row(sig="failed"))
    bq.claim(meta())
    plan = bq.handle(ctx())
    assert plan.outcome == bq.STATUS_SIG_FAILED and plan.signature_verified is False
    row = fs.grid(bq.OPS_SHEET_ID, bq.QR_GEN_TAB)[1]
    assert row[11] == bq.STATUS_SIG_FAILED and "column P = failed" in row[13]
    assert quiet.webhook == [] and not [c for c in fs.calls if c[0] == "append_rows"]


def test_handle_mint_failure_marks_failed(fs, quiet, cd_calls):
    seed(fs, currency=False)
    bq.claim(meta())
    plan = bq.handle(ctx(text=request_text()))
    assert plan.outcome == bq.STATUS_FAILED
    row = fs.grid(bq.OPS_SHEET_ID, bq.QR_GEN_TAB)[1]
    assert row[11] == bq.STATUS_FAILED
    assert row[13] == f"Failed to create QR codes: Currency not found: {CURRENCY}"


def test_handle_mint_exception_marks_failed(fs, quiet, monkeypatch):
    seed(fs)
    bq.claim(meta())

    def boom(*a, **k):
        raise RuntimeError("quota")

    monkeypatch.setattr(bq, "create_qr_records", boom)
    plan = bq.handle(ctx())
    assert plan.outcome == bq.STATUS_FAILED and plan.reason == "quota"


def test_handle_dry_run_writes_nothing(fs, quiet):
    seed(fs)
    plan = bq.handle(ctx(dry_run=True))
    assert plan.outcome == "WOULD_PROCESS" and len(plan.values) == 15
    fs.grid(bq.OPS_SHEET_ID, bq.CHAT_LOGS_TAB).append(chat_row(update_id="U2", sig="x"))
    plan = bq.handle(ctx(dry_run=True, update_id="U2", message_id="M-2"))
    assert plan.outcome == bq.STATUS_SIG_FAILED
    assert fs.calls == [] and quiet.webhook == [] and quiet.email == []


def test_handle_without_intake_meta(fs):
    with pytest.raises(NotApplicable):
        bq.handle(ctx(intake=False))


def test_registered_spec():
    spec = REGISTRY[bq.FLOW]
    assert spec.event_tags == (bq.TAG,)
    assert spec.replaces_actions == ("processQRCodeGenerationTelegramLogs",)
    assert not spec.intake_status
    assert spec.claim is bq.claim and spec.release is bq.release


def test_code_suffix_marks_every_code(fs, quiet):
    """Gary 2026-12-29: codes end in the product, e.g. _C81 / _C70."""
    seed(fs, codes=("2024_20261223_4_C70",))
    result = bq.create_qr_records(
        bq.parse(request_text(**{"Code Suffix": " _c81 "})), "Alice", MSG_ID, "Bob"
    )
    assert result.success
    # numbering continues past suffixed codes of the same day
    assert result.codes == ["2024_20261223_5_C81", "2024_20261223_6_C81", "2024_20261223_7_C81"]


def test_code_suffix_rejects_bad_value(fs, quiet):
    seed(fs)
    result = bq.create_qr_records(
        bq.parse(request_text(**{"Code Suffix": "C-81"})), "Alice", MSG_ID, "Bob"
    )
    assert result.success is False and "Code Suffix" in result.error


def test_parse_code_suffix_default_empty():
    assert bq.parse(request_text()).code_suffix == ""
