"""values.append must land after the tab's LAST row, never inside it.

2026-12-21: on a copy of AGL13 ``Transactions`` (last row 240) a bare
``append('Transactions!A:F')`` landed at row 119 and shoved rows 119-240 down,
because ``values.append`` writes after the first *table* it finds in the range.
``anchored_append_range`` pins the range to the first empty row.
"""

from __future__ import annotations

import pytest

from truesight_dao_client.server.sheets import base


class _Svc:
    """Records every values.get / values.append call."""

    def __init__(self, column_len: int):
        self.column = [["x"]] * column_len
        self.gets: list[dict] = []
        self.appends: list[dict] = []

    def spreadsheets(self):
        return self

    def values(self):
        return self

    def get(self, **kw):
        self.gets.append(kw)
        self._next = {"values": self.column}
        return self

    def append(self, **kw):
        self.appends.append(kw)
        self._next = {"updates": {"updatedRange": kw["range"]}}
        return self

    def execute(self):
        return self._next


@pytest.fixture
def svc(monkeypatch):
    fake = _Svc(column_len=240)
    monkeypatch.setattr(base, "sheets_service", lambda key_path=None: fake)
    return fake


@pytest.mark.parametrize(
    ("given", "read", "want"),
    [
        ("'Transactions'!A:F", "'Transactions'!A:A", "'Transactions'!A241:F241"),
        ("Inventory Movement!A1:N", "Inventory Movement!A:A", "Inventory Movement!A241:N241"),
        ("'offchain transactions'!A2:G", "'offchain transactions'!A:A",
         "'offchain transactions'!A241:G241"),
    ],
)
def test_range_is_pinned_to_the_first_empty_row(svc, given, read, want):
    assert base.anchored_append_range("sid", given) == want
    assert svc.gets[-1]["range"] == read


def test_empty_tab_anchors_on_row_one(monkeypatch):
    fake = _Svc(column_len=0)
    monkeypatch.setattr(base, "sheets_service", lambda key_path=None: fake)
    assert base.anchored_append_range("sid", "T!A:C") == "T!A1:C1"


@pytest.mark.parametrize("odd", ["", "Sheet1", "'Tab'!A1", "Named_Range"])
def test_ranges_that_are_not_tab_columns_pass_through_unread(svc, odd):
    assert base.anchored_append_range("sid", odd) == odd
    assert svc.gets == []


def test_append_row_raw_sends_the_anchored_range(svc):
    out = base.append_row_raw("sid", "'Transactions'!A:F", ["d", "desc", "who", -5, "USD", "Assets"])
    sent = svc.appends[-1]
    assert sent["range"] == "'Transactions'!A241:F241"
    assert sent["insertDataOption"] == "INSERT_ROWS"  # OVERWRITE loses a racing row
    assert sent["body"] == {"values": [["d", "desc", "who", -5, "USD", "Assets"]]}
    assert out["updates"]["updatedRange"] == "'Transactions'!A241:F241"


def test_append_row_sends_the_anchored_range_and_coerces(svc):
    base.append_row("sid", "Telegram Chat Logs!A:T", ["1", "2.50", "name"])
    sent = svc.appends[-1]
    assert sent["range"] == "Telegram Chat Logs!A241:T241"
    assert sent["insertDataOption"] == "INSERT_ROWS"
    assert sent["body"] == {"values": [[1, 2.5, "name"]]}


def test_key_path_reaches_the_anchor_read(monkeypatch):
    fake = _Svc(column_len=3)
    seen = []

    def svc_for(key_path=None):
        seen.append(key_path)
        return fake

    monkeypatch.setattr(base, "sheets_service", svc_for)
    base.append_row_raw("sid", "T!A:B", ["a", "b"], key_path="/k.json")
    assert seen == ["/k.json", "/k.json"]
