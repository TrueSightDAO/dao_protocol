"""[KAN-317] tests for the native [PARTNER ADD EVENT] flow."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from truesight_dao_client.server.native import partner_add as pa
from truesight_dao_client.server.native.base import REGISTRY, NativeContext, NotApplicable
from truesight_dao_client.server.sheets import base as real_sheets

NOW = datetime(2026, 6, 14, 21, 59, 56, 850123, tzinfo=timezone.utc)


def event(**over) -> str:
    fields = {
        "Partner Name": "Kopi Bar & Bakery",
        "Email": "owner@example.com",
        "Address": "2155 Center St, 2nd Floor, Berkeley, CA 94704",
        "Type": "Wholesale",
        "Website": "thekopibar.com",
        "About": "Cafe: pastries and coffee.",
        "Governor Name": "Gary Teh",
    }
    fields.update(over)
    body = "\n".join(f"- {k}: {v}" for k, v in fields.items() if v is not None)
    return f"{pa.EVENT_TAG}\n{body}\n--------\n\nMy Digital Signature: PK\n- Note: ignored\n"


class FakeSheets:
    quoted_prefix = staticmethod(real_sheets.quoted_prefix)

    def __init__(self):
        self.tab = [list(pa.HEADERS)]
        self.exists = True
        self.appends: list = []
        self.created = False

    def sheet_id(self, sid, tab, key_path=None):
        assert (sid, tab) == (pa.MAIN_LEDGER_ID, pa.TAB)
        if not self.exists:
            raise KeyError(tab)
        return 7

    def get_values(self, sid, rng, *a, **k):
        assert rng == "'DAO Partners'!A2:A"
        return [r[:1] for r in self.tab[1:]] or None

    def append_row_raw(self, sid, rng, row, *a, **k):
        assert rng == "'DAO Partners'!A:J"
        self.appends.append(row)
        self.tab.append(row)

    def batch_update(self, sid, data, *a, **k):
        assert data == [{"range": "'DAO Partners'!A1:J1", "values": [pa.HEADERS]}]
        self.tab = [list(pa.HEADERS)]

    def sheets_service(self, key=None):
        fake = self

        class _Exec:
            def execute(self):
                fake.created = True
                fake.exists = True
                return {}

        class _Spreadsheets:
            def batchUpdate(self, spreadsheetId, body):
                assert body["requests"][0]["addSheet"]["properties"]["title"] == pa.TAB
                return _Exec()

        class _Service:
            def spreadsheets(self):
                return _Spreadsheets()

        return _Service()


@pytest.fixture
def fs(monkeypatch):
    fake = FakeSheets()
    monkeypatch.setattr(pa, "sheets", fake)
    return fake


def ctx(text, dry_run=False):
    return NativeContext(text=text, flow=pa.FLOW, mode="on", dry_run=dry_run)


def test_parse_matches_the_apps_script():
    f = pa.parse(event() + "\n- Ignored: after signature")
    assert f["partner_name"] == "Kopi Bar & Bakery"
    assert f["governor_name"] == "Gary Teh"
    assert f["about"] == "Cafe: pastries and coffee."
    assert "ignored" not in f and "note" not in f
    assert pa.parse("[PARTNER ADD EVENT]\r\n\r\nno colon line\r\nPartner-Type x: y\r\n") == {
        "partner_type_x": "y"
    }
    assert pa.parse(None) == {}


def test_helpers():
    assert pa.slugify("  Kopi Bar & Bakery!! ") == "kopi-bar-bakery"
    assert pa.slugify(None) == ""
    assert pa.location("2155 Center St, 2nd Floor, Berkeley, CA 94704") == "Berkeley, CA 94704"
    assert pa.location("Berkeley") == "Berkeley"
    assert pa._text("=SUM(1)") == "'=SUM(1)" and pa._text("ok") == "ok"


def test_partner_row_matches_live_layout():
    row = pa.partner_row(pa.parse(event()), NOW)
    assert row == [
        "kopi-bar-bakery",
        "Kopi Bar & Bakery",
        "https://agroverse.shop/partners/kopi-bar-bakery/",
        "active",
        "Gary Teh - Kopi Bar & Bakery",
        "Berkeley, CA 94704",
        "Wholesale partner. Onboarded 2026-06-14. Cafe: pastries and coffee.",
        "2026-06-14T21:59:56.850Z",
        "Wholesale",
        "2155 Center St, 2nd Floor, Berkeley, CA 94704",
    ]
    bare = pa.partner_row({"partner_name": "=X"}, NOW)
    assert bare[1] == "'=X" and bare[4] == " - =X" and bare[6] == " partner. Onboarded 2026-06-14."


def test_handle_adds_once(fs):
    plan = pa.handle(ctx(event()))
    assert plan.outcome == "ADD" and plan.slug == "kopi-bar-bakery"
    assert len(fs.appends) == 1
    again = pa.handle(ctx(event(**{"Governor Name": "Nora"})))
    assert again.outcome == "DUPLICATE" and len(fs.appends) == 1


def test_handle_missing_fields(fs):
    assert pa.handle(ctx(event(Email=None))).outcome == "SKIPPED_MISSING_FIELDS"
    assert pa.handle(ctx(event(**{"Partner Name": " "}))).outcome == "SKIPPED_MISSING_FIELDS"
    assert fs.appends == []


def test_handle_empty_slug_is_not_a_duplicate(fs):
    fs.tab.append(["", "Old"])
    assert pa.handle(ctx(event(**{"Partner Name": "&&&"}))).outcome == "ADD"


def test_handle_dry_run_and_refusal(fs):
    assert pa.handle(ctx(event(), dry_run=True)).outcome == "ADD"
    assert fs.appends == []
    with pytest.raises(NotApplicable):
        pa.handle(ctx("[STORE ADD EVENT]"))


def test_ensure_tab_creates_missing_tab(fs):
    fs.exists = False
    fs.tab = []
    pa.handle(ctx(event()))
    assert fs.created and fs.tab[0] == pa.HEADERS and len(fs.tab) == 2


def test_spec():
    spec = REGISTRY[pa.FLOW]
    assert spec is pa.SPEC and spec.claim is None
    assert spec.replaces_actions == ("processPartnerAddsFromTelegramChatLogs",)
    assert pa.dedupe_key(event()) == "kopi-bar-bakery"
