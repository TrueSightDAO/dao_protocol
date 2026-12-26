"""[KAN-319] tests for the native design upload / order flow.

Every branch of ``truesight_dao_client/server/native/design_events.py`` runs against
in-process fakes of the sheets layer, the GitHub design store and Telegram.
"""

from __future__ import annotations

import json
import re

import pytest

from truesight_dao_client.server.native import design_events as de
from truesight_dao_client.server.native.base import (
    REGISTRY,
    IntakeMeta,
    NativeContext,
    NotApplicable,
    Submitter,
)
from truesight_dao_client.server.sheets import base as real_sheets
from truesight_dao_client.server.sheets import design_events_log

OPS = de.OPS_SHEET_ID
EMAIL = "Brand@Example.com"
DESIGN = "1408d0f5-ccff-49df-b023-99be36"
TS = "2026-12-24T10:00:00Z"
UPD = "Edgar_U300"
WHO = Submitter(name="Brand Buyer", email="brand@example.com")


def upload(**over) -> str:
    fields = {
        "Email": EMAIL,
        "Design ID": DESIGN,
        "Filename": "logo.png",
        "Dimensions": None,
        "Timestamp": TS,
    }
    fields.update(over)
    body = "\n".join(f"- {k}: {v}" for k, v in fields.items() if v is not None)
    return f"{de.TAG_UPLOAD}\n{body}\n--------\nMy Digital Signature: PK\n"


def order(**over) -> str:
    fields = {
        "Timestamp": TS,
        "Email": EMAIL,
        "Design ID": DESIGN,
        "Quantity": "50",
        "SKU": "custom-white-label-chocolate-bar-50g",
        "Unit Price": "15",
    }
    fields.update(over)
    body = "\n".join(f"- {k}: {v}" for k, v in fields.items() if v is not None)
    return f"{de.TAG_ORDER}\n{body}\n--------\nMy Digital Signature: PK\n"


_A1 = re.compile(
    r"^'(?P<tab>(?:[^']|'')+)'!(?P<c1>[A-Z]+)(?P<r1>\d*)(?::(?P<c2>[A-Z]+)(?P<r2>\d*))?$"
)


def _col(letters: str) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    return n - 1


class FakeSheets:
    quoted_prefix = staticmethod(real_sheets.quoted_prefix)
    cell = staticmethod(real_sheets.cell)

    def __init__(self):
        self.tabs: dict = {}
        self.calls: list = []

    @staticmethod
    def _parse(rng):
        m = _A1.match(rng)
        assert m, rng
        c1 = _col(m["c1"])
        r1 = int(m["r1"]) if m["r1"] else 1
        c2 = _col(m["c2"]) if m["c2"] else c1
        r2 = int(m["r2"]) if m["r2"] else (r1 if not m["c2"] else None)
        return m["tab"].replace("''", "'"), c1, r1, c2, r2

    def get_values(self, sid, rng, *a, **k):
        tab, c1, r1, c2, r2 = self._parse(rng)
        grid = self.tabs.get(tab)
        if grid is None:
            return None
        last = len(grid) if r2 is None else min(r2, len(grid))
        return [list(row[c1 : c2 + 1]) for row in grid[r1 - 1 : last]]

    def append_row_raw(self, sid, rng, row, *a, **k):
        self.calls.append(("append",))
        self.tabs[self._parse(rng)[0]].append(list(row))

    def batch_update(self, sid, data, *a, **k):
        for item in data:
            self._put(item["range"], item["values"])

    def update_cell(self, sid, rng, value, *a, **k):
        self.calls.append(("update_cell", rng, value))
        self._put(rng, [[value]])

    def _put(self, rng, vals):
        tab, c1, r1, _c2, _r2 = self._parse(rng)
        grid = self.tabs[tab]
        for dr, row_vals in enumerate(vals):
            while len(grid) < r1 + dr:
                grid.append([])
            row = grid[r1 + dr - 1]
            while len(row) < c1 + len(row_vals):
                row.append("")
            for dc, v in enumerate(row_vals):
                row[c1 + dc] = v

    def sheets_service(self, key=None):
        fake = self

        class _Exec:
            def __init__(self, fn):
                self.fn = fn

            def execute(self):
                return self.fn()

        class _Spreadsheets:
            def get(self, spreadsheetId, fields):
                return _Exec(lambda: {"sheets": [{"properties": {"title": t}} for t in fake.tabs]})

            def batchUpdate(self, spreadsheetId, body):
                def run():
                    title = body["requests"][0]["addSheet"]["properties"]["title"]
                    fake.tabs[title] = []
                    fake.calls.append(("add_sheet", title))
                    return {}

                return _Exec(run)

        class _Service:
            def spreadsheets(self):
                return _Spreadsheets()

        return _Service()


class FakeStore:
    """agroverse-designs, path -> JSON body."""

    def __init__(self):
        self.files: dict = {}
        self.write_ok = True
        self.append_ok = True
        self.appended: list = []

    def get_file_content(self, owner, repo, path):
        body = self.files.get(path)
        if body is None:
            return None
        return body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")

    def write_design_json(self, owner, repo, branch, path, content):
        if self.write_ok:
            self.files[path] = content
        return self.write_ok

    def append_order_to_design(self, owner, repo, branch, path, entry):
        self.appended.append(entry)
        if self.append_ok:
            self.files[path]["orders"].append(entry)
        return self.append_ok


@pytest.fixture
def fs(monkeypatch):
    fake = FakeSheets()
    fake.tabs["Telegram Chat Logs"] = [["Update ID"]]
    fake.tabs[de.TAB] = [list(de.HEADERS)]
    monkeypatch.setattr(de, "sheets", fake)
    monkeypatch.setattr(de, "_tab_ready", False)
    return fake


@pytest.fixture
def store(monkeypatch):
    fake = FakeStore()
    for name in ("get_file_content", "write_design_json", "append_order_to_design"):
        monkeypatch.setattr(de.github_upload, name, getattr(fake, name))
    return fake


@pytest.fixture
def notices(monkeypatch):
    sent: list = []
    monkeypatch.setattr(de, "_telegram", lambda text: sent.append(text) or True)
    return sent


def meta(text, update_id=UPD) -> IntakeMeta:
    return IntakeMeta(text=text, update_id=update_id, message_id="M1")


def ctx(text, dry_run=False, submitter=WHO, intake=True, update_id=UPD):
    return NativeContext(
        text=text,
        flow=de.FLOW,
        mode="on",
        dry_run=dry_run,
        intake=meta(text, update_id) if intake else None,
        submitter=submitter,
    )


def tab(fs):
    return fs.tabs[de.TAB]


# --------------------------------------------------------------------------- helpers + parse


def test_helpers():
    assert de._s(None) == ""
    assert de._text("=X") == "'=X" and de._text(1) == 1
    assert re.match(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$", de._now())
    assert de._local_id().startswith("DE_")
    assert de._extract("- A: 1\r\n--------\n- B: 2", "B") == ""


def test_parse_errors():
    assert de.parse("nothing").error == "Missing event tag."
    assert de.parse(upload(Email=None)).error == "Missing - Email: line."
    assert de.parse(upload(Email="nobody")).error == 'Email does not contain "@".'
    assert de.parse(upload(**{"Design ID": None})).error == "Missing - Design ID: line."
    assert (
        de.parse(upload(**{"Design ID": "../etc"})).error == "Design ID is not a safe path segment."
    )


def test_parse_upload_and_order():
    up = de.parse(upload())
    assert up.event_name == de.EVENT_UPLOAD and up.email_norm == "brand@example.com"
    assert up.filename == "logo.png" and up.dedupe_id == TS
    assert up.json_path == f"designs/{up.email_hash}/{DESIGN}.json"
    od = de.parse(order(**{"Order ID": "ORD-1"}))
    assert od.event_name == de.EVENT_ORDER and od.quantity == "50" and od.dedupe_id == "ORD-1"
    assert de.parse(order(Timestamp=None)).dedupe_id == ""


def test_log_order_dedupe_id():
    assert design_events_log.order_dedupe_id(" ORD-9 ", order()) == "ORD-9"
    assert design_events_log.order_dedupe_id("", order()) == TS
    assert design_events_log.order_dedupe_id("", order(Timestamp=None)) == ""


# --------------------------------------------------------------------------- tab + rows


def test_ensure_tab_creates_once(fs):
    del fs.tabs[de.TAB]
    de._ensure_tab()
    assert tab(fs) == [de.HEADERS]
    de._ensure_tab()
    assert [c for c in fs.calls if c[0] == "add_sheet"] == [("add_sheet", de.TAB)]


def test_ensure_tab_existing(fs):
    de._ensure_tab()
    assert fs.calls == []


def test_rows_empty_tab(fs):
    fs.tabs[de.TAB] = []
    assert de._rows() == []


def test_row_values_and_matching():
    od = de.parse(order())
    row = de._row_values(UPD, od, de.STATUS_PENDING, "x" * 600)
    assert row[:7] == [UPD, de.EVENT_ORDER, "brand@example.com", DESIGN, TS, "qty=50", "Pending"]
    assert len(row[9]) == 500
    assert de._matches(row, od)
    assert not de._matches(row, de.parse(upload()))
    assert not de._matches(row, de.parse(order(Email="other@example.com")))
    assert not de._matches(row, de.parse(order(**{"Order ID": "ORD-2"})))
    up = de.parse(upload())
    up_row = de._row_values(UPD, up, de.STATUS_PENDING, "")
    assert up_row[5] == "logo.png" and de._matches(up_row, up)
    assert not de._matches(up_row, de.parse(upload(**{"Design ID": "other"})))


def test_job_key():
    od = de.parse(order(Timestamp=None))
    assert de._job_key(od, UPD).dedupe_id == UPD
    up = de.parse(upload(Timestamp=None))
    assert de._job_key(up, UPD) is up


# --------------------------------------------------------------------------- claim / release


def test_claim_appends_then_release(fs):
    de.claim(meta(order()))
    row = tab(fs)[1]
    assert row[6] == de.STATUS_PROCESSING and row[0] == UPD
    assert de.open_claims() == [UPD]
    de.release(meta(order()))
    assert tab(fs)[1][6] == de.STATUS_PENDING
    assert de.open_claims() == []
    de.release(meta(order()))  # no longer Processing: untouched
    assert tab(fs)[1][6] == de.STATUS_PENDING


def test_claim_flips_a_route_logged_row(fs):
    fs.tabs[de.TAB] = [
        de.HEADERS,
        [],
        de._row_values("DE_1", de.parse(upload()), de.STATUS_PENDING, ""),
    ]
    de.claim(meta(upload()))
    assert tab(fs)[2][6] == de.STATUS_PROCESSING
    assert len(tab(fs)) == 3


def test_claim_refusals(fs):
    with pytest.raises(NotApplicable, match="Missing event tag"):
        de.claim(meta("nothing"))
    with pytest.raises(NotApplicable, match="no update id"):
        de.claim(meta(upload(), update_id=""))
    fs.tabs[de.TAB].append(de._row_values(UPD, de.parse(upload()), de.STATUS_RECORDED, ""))
    with pytest.raises(NotApplicable, match="already Recorded"):
        de.claim(meta(upload()))


def test_release_ignores_unparseable_and_missing(fs):
    de.release(meta("nothing"))
    de.release(meta(upload()))
    assert fs.calls == []


def test_open_claims_skips_rows_without_update_id(fs):
    fs.tabs[de.TAB] = [de.HEADERS, ["", de.EVENT_UPLOAD, "", "", "", "", de.STATUS_PROCESSING]]
    assert de.open_claims() == []


def test_seen(fs):
    assert de.seen("nothing") is False
    assert de.seen(upload()) is False
    fs.tabs[de.TAB].append(de._row_values(UPD, de.parse(upload()), de.STATUS_PENDING, ""))
    assert de.seen(upload()) is False
    fs.tabs[de.TAB][1][6] = de.STATUS_RECORDED
    assert de.seen(upload()) is True


# --------------------------------------------------------------------------- design JSON


def test_ensure_design_json(store):
    up = de.parse(upload())
    assert de._ensure_design_json(up) is True
    body = store.files[up.json_path]
    assert body["dimensions"] == "4x2in" and body["orders"] == []
    assert body["image_path"] == f"designs/{up.email_hash}/{DESIGN}.png"
    assert "image_url" not in body
    assert de._ensure_design_json(up) is True  # already there
    store.files.clear()
    store.write_ok = False
    assert de._ensure_design_json(up) is False


def test_order_present(store):
    od = de.parse(order())
    assert de._order_present(od) is False
    store.files[od.json_path] = b"not json"
    assert de._order_present(od) is False
    store.files[od.json_path] = {"orders": [{"ordered_at": TS, "sku": "other", "quantity": "50"}]}
    assert de._order_present(od) is False
    store.files[od.json_path]["orders"].append(de._order_entry(od))
    assert de._order_present(od) is True
    store.files[od.json_path] = {}
    assert de._order_present(od) is False


# --------------------------------------------------------------------------- telegram


class _Resp:
    def __init__(self, code):
        self.status_code = code


def test_telegram(monkeypatch):
    monkeypatch.delenv(de.TOKEN_ENV, raising=False)
    assert de._telegram("hi") is False
    monkeypatch.setenv(de.TOKEN_ENV, "tok")
    monkeypatch.delenv(de.CHAT_ENV, raising=False)
    sent = {}

    def post(url, json, timeout):
        sent.update(url=url, body=json)
        return _Resp(200)

    monkeypatch.setattr(de.requests, "post", post)
    assert de._telegram("hi") is True
    assert sent["url"] == "https://api.telegram.org/bottok/sendMessage"
    assert sent["body"] == {"chat_id": de.DAO_GROUP_CHAT_ID, "text": "hi"}
    monkeypatch.setenv(de.CHAT_ENV, "-100")
    assert de._chat_id() == "-100"

    def boom(*a, **k):
        raise OSError("down")

    monkeypatch.setattr(de.requests, "post", boom)
    assert de._telegram("hi") is False


def test_notify_text_has_no_pii(notices):
    de._notify(de.parse(order()))
    de._notify(de.parse(order(Quantity=None, SKU=None)))
    assert notices == [
        "White-label order: 50 x custom-white-label-chocolate-bar-50g, design 1408d0f5",
        "White-label order: 1 x unknown-sku, design 1408d0f5",
    ]
    assert all("@" not in n for n in notices)


# --------------------------------------------------------------------------- handle


def test_handle_refusals(fs, store):
    with pytest.raises(NotApplicable, match="Missing event tag"):
        de.handle(ctx("nothing"))
    with pytest.raises(NotApplicable, match="signature not verified"):
        de.handle(ctx(upload(), submitter=None))
    with pytest.raises(NotApplicable, match="verified signer has no email"):
        de.handle(ctx(upload(), submitter=Submitter(name="X", email="")))
    with pytest.raises(NotApplicable, match="no Order ID"):
        de.handle(ctx(order(Timestamp=None), intake=False))
    row = de._row_values(UPD, de.parse(upload()), de.STATUS_PENDING, "")
    row[8] = "failed"
    fs.tabs[de.TAB].append(row)
    with pytest.raises(NotApplicable, match="logged row"):
        de.handle(ctx(upload()))


def test_handle_dry_run(fs, store):
    plan = de.handle(ctx(upload(), dry_run=True))
    assert plan.outcome == "SHADOW" and plan.status == de.STATUS_PENDING
    fs.tabs[de.TAB].append(de._row_values(UPD, de.parse(upload()), de.STATUS_PROCESSING, ""))
    assert de.handle(ctx(upload(), dry_run=True)).status == de.STATUS_PROCESSING
    assert store.files == {}


def test_handle_upload_records(fs, store, notices):
    de.claim(meta(upload()))
    plan = de.handle(ctx(upload()))
    assert plan.outcome == "RECORDED"
    assert tab(fs)[1][6] == de.STATUS_RECORDED
    assert notices == []
    assert de.handle(ctx(upload())).outcome == "ALREADY"


def test_handle_upload_without_any_row_appends(fs, store, notices):
    plan = de.handle(ctx(upload(), intake=False))
    assert plan.outcome == "RECORDED"
    assert tab(fs)[1][0].startswith("DE_")


def test_handle_row_vanishes_after_append(fs, store, monkeypatch):
    monkeypatch.setattr(de, "_find", lambda parsed: (None, []))
    with pytest.raises(RuntimeError, match="not found after append"):
        de.handle(ctx(upload()))


def test_handle_pending_row_is_moved_to_processing(fs, store, notices):
    fs.tabs[de.TAB].append(de._row_values("DE_1", de.parse(upload()), de.STATUS_PENDING, ""))
    de.handle(ctx(upload()))
    statuses = [c[2] for c in fs.calls if c[0] == "update_cell"]
    assert statuses == [de.STATUS_PROCESSING, de.STATUS_RECORDED]


def test_handle_design_json_failure(fs, store):
    store.write_ok = False
    de.claim(meta(upload()))
    plan = de.handle(ctx(upload()))
    assert plan.outcome == "ERROR" and tab(fs)[1][6] == de.STATUS_ERROR


def test_handle_order_appends_and_notifies(fs, store, notices):
    de.claim(meta(order()))
    plan = de.handle(ctx(order()))
    assert plan.outcome == "ORDERED" and plan.appended_order and plan.notified
    path = de.parse(order()).json_path
    assert store.files[path]["orders"] == [
        {
            "quantity": "50",
            "sku": "custom-white-label-chocolate-bar-50g",
            "unit_price": "15",
            "ordered_at": TS,
        }
    ]
    assert tab(fs)[1][6] == de.STATUS_ORDERED
    assert len(notices) == 1


def test_handle_order_already_in_json(fs, store, notices):
    od = de.parse(order())
    store.files[od.json_path] = {"orders": [de._order_entry(od)]}
    de.claim(meta(order()))
    plan = de.handle(ctx(order()))
    assert plan.outcome == "ORDERED" and not plan.appended_order
    assert plan.notes == "order already in the design json"
    assert store.appended == []


def test_handle_order_append_failure(fs, store, notices):
    store.append_ok = False
    de.claim(meta(order()))
    plan = de.handle(ctx(order()))
    assert plan.outcome == "ERROR" and tab(fs)[1][6] == de.STATUS_ERROR
    assert notices == []


def test_handle_order_keyed_on_update_id(fs, store, notices):
    text = order(Timestamp=None)
    de.claim(meta(text))
    assert tab(fs)[1][4] == UPD
    assert de.handle(ctx(text)).outcome == "ORDERED"


# --------------------------------------------------------------------------- spec


def test_dedupe_key_and_spec():
    assert de.dedupe_key("nothing") == ""
    assert de.dedupe_key(order()) == f"{de.EVENT_ORDER}:{DESIGN}:{TS}"
    spec = REGISTRY[de.FLOW]
    assert spec is de.SPEC
    assert spec.event_tags == (de.TAG_UPLOAD, de.TAG_ORDER)
    assert spec.replaces_actions == ("processDesignEvents", "processDesignOrderEvents")
    assert spec.seen is de.seen and spec.claim is de.claim


def test_handle_files_under_the_verified_signer_not_the_typed_email(fs, store):
    """KAN-328: a typed Email for another customer must not reach their folder."""
    signer = de.parse(upload())  # EMAIL normalises to WHO.email
    plan = de.handle(ctx(upload(Email="victim@example.com")))
    assert plan.json_path == signer.json_path
    victim = de.parse(upload(Email="victim@example.com"))
    assert victim.json_path not in store.files
    assert signer.json_path in store.files
