"""[KAN-318] tests for the native [FARM BOUNDARY EVIDENCE EVENT] flow.

Every branch of ``truesight_dao_client/server/native/farm_boundary.py`` runs against an
in-process fake of the sheets layer and a fake GitHub POST: no network, no spreadsheet.
"""

from __future__ import annotations

import re

import pytest

from truesight_dao_client.server.native import farm_boundary as fb
from truesight_dao_client.server.native.base import (
    REGISTRY,
    IntakeMeta,
    NativeContext,
    NotApplicable,
)
from truesight_dao_client.server.sheets import base as real_sheets

SID = fb.SHEET_ID
MSG = "M-500"
PLOTS_HEADER = [
    "Plot ID",
    "Farm ID",
    "Plot Name",
    "Hectares",
    "Status",
    "Boundary Authority",
    "Plot Type",
]


def event(**over) -> str:
    fields = {
        "Farm Name": "Fazenda Boa Vista",
        "Plot ID": None,
        "Boundary Type": "gps_walk",
        "Plot Type": "restoration",
        "Media URLs": "https://raw.githubusercontent.com/a.jpg, https://x/b.jpg ,",
        "Extracted GPS": "-14.1,-39.2",
        "Area (ha)": "2.5",
        "Is New Farm": "yes",
        "Submission Source": "web",
    }
    fields.update(over)
    body = "\n".join(f"- {k}: {v}" for k, v in fields.items() if v is not None)
    return (
        f"{fb.TAG}\n{body}\n--------\n\nMy Digital Signature: PK1\n\nRequest Transaction ID: TX-9\n"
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
    quoted_prefix = staticmethod(real_sheets.quoted_prefix)

    def __init__(self):
        self.tabs: dict = {}
        self.calls: list = []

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
        grid = self.tabs.get(tab)
        if grid is None:
            return None
        last = len(grid) if r2 is None else min(r2, len(grid))
        return [list(row[c1 : c2 + 1]) for row in grid[r1 - 1 : last]]

    def append_row_raw(self, sid, rng, row, *a, **k):
        tab = self._parse(rng)[0]
        self.calls.append(("append", tab))
        self.tabs[tab].append(list(row))

    def batch_update(self, sid, data, *a, **k):
        self.calls.append(("batch_update", [d["range"] for d in data]))
        for item in data:
            tab, c1, r1, _c2, _r2 = self._parse(item["range"])
            grid = self.tabs[tab]
            for dr, vals in enumerate(item["values"]):
                while len(grid) < r1 + dr:
                    grid.append([])
                row = grid[r1 + dr - 1]
                while len(row) < c1 + len(vals):
                    row.append("")
                for dc, v in enumerate(vals):
                    row[c1 + dc] = v


@pytest.fixture
def fs(monkeypatch):
    fake = FakeSheets()
    fake.tabs[fb.PLOTS_TAB] = [
        list(PLOTS_HEADER),
        ["PL-001", "fazenda-sol", "Fazenda Sol", "1", "verified", "incra", "mature"],
        ["PL-007", "", "Other", "", "proposed", "approx", ""],
        ["junk"],
    ]
    fake.tabs[fb.TRACKING_TAB] = [list(fb.TRACKING_HEADERS)]
    monkeypatch.setattr(fb, "sheets", fake)
    return fake


@pytest.fixture
def pings(monkeypatch):
    calls: list = []
    monkeypatch.setattr(fb, "ping_plots_index_rebuild", lambda: calls.append(1) or True)
    return calls


def meta(text: str = "", message_id: str = MSG, name: str | None = "Ana Farmer") -> IntakeMeta:
    return IntakeMeta(text=text, update_id="Edgar_U5", message_id=message_id, contributor_name=name)


def ctx(text: str, dry_run: bool = False, intake: IntakeMeta | None = None, no_intake=False):
    m = None if no_intake else (intake or meta(text))
    return NativeContext(text=text, flow=fb.FLOW, mode="on", dry_run=dry_run, intake=m)


# --------------------------------------------------------------------------- helpers


def test_small_helpers():
    assert fb._cell([None], 0) == ""
    assert fb._cell(["a"], 2) == ""
    assert fb._cell(["a"], -1) == ""
    assert fb._s(None) == ""
    assert fb._text("=X") == "'=X"
    assert fb._text(3) == 3
    assert re.match(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$", fb._now())
    assert fb._col_letter(0) == "A"
    assert fb._col_letter(26) == "AA"


def test_normalize():
    assert fb.normalize("a\r\nb\rc\u2013d\u00a0e") == "a\nb\nc-d e"
    assert fb.normalize(None) == ""


def test_parse_full():
    p = fb.parse(event())
    assert p.farm_name == "Fazenda Boa Vista"
    assert p.plot_id == ""
    assert p.boundary_type == "gps_walk"
    assert p.media_urls == ("https://raw.githubusercontent.com/a.jpg", "https://x/b.jpg")
    assert p.is_new_farm is True
    assert p.public_signature == "PK1"
    assert p.request_transaction_id == "TX-9"
    assert p.plot_type_warning == ""
    assert fb.parse(event(**{"Is New Farm": "true"})).is_new_farm
    assert not fb.parse(event(**{"Is New Farm": "no"})).is_new_farm


def test_parse_warnings_and_empty():
    assert "MISSING" in fb.parse(event(**{"Plot Type": None})).plot_type_warning
    assert "off-vocabulary" in fb.parse(event(**{"Plot Type": "young"})).plot_type_warning
    assert fb.parse(event(**{"Media URLs": None})).media_urls == ()
    empty = fb.parse("")
    assert empty.farm_name == "" and empty.public_signature == ""


def test_farm_slug_and_header_index():
    assert fb.farm_slug("  Sítio  Boa Vista! ") == "stio-boa-vista"
    assert fb.farm_slug(None) == ""
    header = ["Plot ID", "Plot Name", "Farm Identifier"]
    assert fb.header_index(header, ("plot id", "plot")) == 0
    assert fb.header_index(header, ("farm id", "farm")) == 2  # prefix match
    assert fb.header_index(header, ("status",)) == -1
    assert fb.header_index(["", "Status x"], ("status",)) == 1


def test_plots_columns_fallbacks():
    plots = fb.Plots(header=["A", "B"], rows=[["A", "B"]])
    assert plots.plot_col == 0
    assert plots.farm_col == 1
    assert plots.next_row == 2
    named = fb.Plots(header=["x", "Farm ID", "Plot ID"], rows=[])
    assert named.plot_col == 2 and named.farm_col == 1


def test_next_plot_id_scans_col_a():
    plots = fb.Plots(
        header=["Name", "Plot ID"], rows=[["Name", "Plot ID"], ["PL-009", "PL-050"], [], ["pl-010"]]
    )
    assert fb.next_plot_id(plots) == "PL-011"
    assert fb.next_plot_id(fb.Plots(header=[], rows=[[]])) == "PL-001"


def test_read_plots(fs):
    plots = fb.read_plots()
    assert plots.header == PLOTS_HEADER
    del fs.tabs[fb.PLOTS_TAB]
    assert fb.read_plots().rows == []


# --------------------------------------------------------------------------- plan_for


def _plots(fs):
    return fb.read_plots()


def test_plan_skips(fs):
    p = fb.plan_for(fb.parse(event(**{"Farm Name": None})), _plots(fs))
    assert p.outcome == fb.SKIPPED and p.skip == "missing Farm Name"
    p = fb.plan_for(fb.parse(event(**{"Media URLs": None})), _plots(fs))
    assert p.outcome == fb.SKIPPED and p.skip == "no Media URLs"


def test_plan_no_plot(fs):
    empty = fb.Plots(header=[], rows=[])
    p = fb.plan_for(fb.parse(event(**{"Plot ID": "PL-1"})), empty)
    assert p.outcome == fb.NO_PLOT and p.plot_id == "PL-1"
    p = fb.plan_for(fb.parse(event(**{"Farm Name": "!!!"})), _plots(fs))
    assert p.outcome == fb.NO_PLOT and p.plot_id == ""


def test_plan_update_by_plot_id(fs):
    p = fb.plan_for(fb.parse(event(**{"Plot ID": "pl-007"})), _plots(fs))
    assert p.outcome == fb.UPDATED and p.plot_row == 3 and p.plot_id == "PL-007"
    assert p.plot_cells == [(5, "gps_walk"), (6, "restoration")]


def test_plan_update_by_raw_farm_id(fs):
    p = fb.plan_for(fb.parse(event(**{"Farm Name": "Fazenda Sol"})), _plots(fs))
    assert p.outcome == fb.UPDATED and p.plot_row == 2 and p.plot_id == "PL-001"


def test_plan_update_without_submitted_values_or_columns(fs):
    p = fb.plan_for(
        fb.parse(event(**{"Farm Name": "Fazenda Sol", "Boundary Type": None, "Plot Type": None})),
        _plots(fs),
    )
    assert p.plot_cells == []
    bare = fb.Plots(
        header=["Plot ID", "Farm ID"], rows=[["Plot ID", "Farm ID"], ["", "fazenda-sol"]]
    )
    p = fb.plan_for(fb.parse(event(**{"Farm Name": "Fazenda Sol"})), bare)
    assert p.plot_cells == [] and p.plot_id == ""


def test_plan_update_falls_back_to_submitted_plot_id():
    plots = fb.Plots(header=["Plot ID", "Farm ID"], rows=[["Plot ID", "Farm ID"], ["", "pl-x"]])
    p = fb.plan_for(fb.parse(event(**{"Plot ID": "PL-X"})), plots)
    assert p.outcome == fb.UPDATED and p.plot_id == "PL-X"


def test_plan_plot_name_does_not_match(fs):
    """Parity: the GAS never matches on Plot Name, so this creates a new plot (FB-1)."""
    p = fb.plan_for(fb.parse(event(**{"Farm Name": "Other"})), _plots(fs))
    assert p.outcome == fb.CREATED


def test_plan_create_defaults(fs):
    p = fb.plan_for(
        fb.parse(event(**{"Boundary Type": None, "Plot Type": None, "Farm Name": "=Nova"})),
        _plots(fs),
    )
    assert p.outcome == fb.CREATED and p.created
    assert p.plot_id == "PL-008"
    assert p.new_plot_row == ["PL-008", "", "'=Nova", "", "proposed", "approx", ""]


def test_plan_create_with_submitted_values(fs):
    p = fb.plan_for(fb.parse(event(**{"Plot ID": "PL-100"})), _plots(fs))
    assert p.plot_id == "PL-100"
    assert p.new_plot_row[5:7] == ["gps_walk", "restoration"]


def test_plan_create_on_a_minimal_header():
    plots = fb.Plots(header=["Hectares"], rows=[["Hectares"]])
    p = fb.plan_for(fb.parse(event()), plots)
    assert p.new_plot_row == ["PL-001"]


# --------------------------------------------------------------------------- tracking / claims


def test_tracking_row_defaults():
    row = fb.tracking_row(
        fb.parse(event(**{"Boundary Type": None, "Submission Source": None})),
        "U1",
        MSG,
        "Ana",
        "PL-1",
        False,
        "T",
    )
    assert row[4] == "approx" and row[9] == "false" and row[10] == "web"
    assert row[13] == fb.PROCESSED and row[14] == "T"
    assert fb.tracking_row(fb.parse(event()), "U1", MSG, "Ana", "PL-1", True, "T")[9] == "true"


def _claim_row(msg=MSG, status=fb.CLAIMED, extra=""):
    row = [""] * fb.TRACKING_WIDTH
    row[fb.D_MESSAGE_ID] = msg
    row[fb.D_STATUS] = status
    row[0] = extra
    return row


def test_claim_release_open_claims(fs):
    with pytest.raises(NotApplicable, match="no message id"):
        fb.claim(meta(message_id=""))
    fb.claim(meta())
    assert fb.open_claims() == [MSG]
    with pytest.raises(NotApplicable, match="already on"):
        fb.claim(meta())
    fb.release(meta())
    assert fs.tabs[fb.TRACKING_TAB][1] == [""] * fb.TRACKING_WIDTH
    assert fb.open_claims() == []
    fb.release(meta())  # nothing left to release


def test_claim_rows_lookup(fs):
    grid = fs.tabs[fb.TRACKING_TAB]
    grid.append(_claim_row(extra="filled"))  # row 2: ours, but carries a result
    grid.append(_claim_row(status=fb.PROCESSED))  # row 3: processed
    grid.append(_claim_row(msg="OTHER"))  # row 4: someone else's claim
    grid.append(_claim_row(msg=""))  # row 5: blank id
    assert fb._claimed_row(MSG) == 2
    assert fb._bare_claim_row(MSG) is None
    grid.append(_claim_row())  # row 6: our bare claim
    assert fb._claimed_row(MSG) == 6
    assert fb._bare_claim_row(MSG) == 6
    assert fb.open_claims() == [MSG, "OTHER", MSG]
    fs.tabs[fb.TRACKING_TAB] = []
    assert fb._tracking_rows() == []


# --------------------------------------------------------------------------- handle


def test_handle_dry_run(fs, pings):
    fb.claim(meta())
    fs.calls.clear()
    plan = fb.handle(ctx(event(), dry_run=True))
    assert plan.outcome == fb.CREATED
    assert fs.calls == [] and pings == []


def test_handle_guards(fs, pings):
    with pytest.raises(RuntimeError, match="no intake meta"):
        fb.handle(ctx(event(), no_intake=True))
    with pytest.raises(RuntimeError, match="is gone"):
        fb.handle(ctx(event()))


def test_handle_skip_blanks_the_claim(fs, pings):
    fb.claim(meta())
    plan = fb.handle(ctx(event(**{"Media URLs": None})))
    assert plan.outcome == fb.SKIPPED
    assert fs.tabs[fb.TRACKING_TAB][1] == [""] * fb.TRACKING_WIDTH
    assert pings == []


def test_handle_create_fills_claim_and_pings(fs, pings):
    fb.claim(meta())
    plan = fb.handle(ctx(event(**{"Plot Type": "young"})))
    assert plan.outcome == fb.CREATED
    plots = fs.tabs[fb.PLOTS_TAB]
    assert plots[4][:3] == ["PL-008", "", "Fazenda Boa Vista"]
    track = fs.tabs[fb.TRACKING_TAB][1]
    assert track[:4] == ["Edgar_U5", MSG, "Fazenda Boa Vista", "PL-008"]
    assert track[9] == "true" and track[12] == "Ana Farmer" and track[13] == fb.PROCESSED
    assert pings == [1]
    batch = [c for c in fs.calls if c[0] == "batch_update"]
    assert len(batch) == 1 and len(batch[0][1]) == 2  # plot row + tracking row together


def test_handle_update(fs, pings):
    fb.claim(meta(name=None))
    plan = fb.handle(ctx(event(**{"Farm Name": "Fazenda Sol"}), intake=meta(name=None)))
    assert plan.outcome == fb.UPDATED
    assert fs.tabs[fb.PLOTS_TAB][1][5:7] == ["gps_walk", "restoration"]
    track = fs.tabs[fb.TRACKING_TAB][1]
    assert track[3] == "PL-001" and track[9] == "false" and track[12] == ""
    assert pings == []


def test_handle_no_plot_writes_tracking_only(fs, pings):
    fb.claim(meta())
    plan = fb.handle(ctx(event(**{"Farm Name": "!!!", "Plot ID": "PL-3"})))
    assert plan.outcome == fb.NO_PLOT
    assert len(fs.tabs[fb.PLOTS_TAB]) == 4
    assert fs.tabs[fb.TRACKING_TAB][1][3] == "PL-3"
    assert pings == []


# --------------------------------------------------------------------------- ping


class _Resp:
    def __init__(self, code):
        self.status_code = code


def test_ping_without_token(monkeypatch):
    monkeypatch.delenv(fb.GITHUB_PAT_ENV, raising=False)
    assert fb.ping_plots_index_rebuild() is False


@pytest.mark.parametrize("code, ok", [(204, True), (202, True), (500, False)])
def test_ping_status(monkeypatch, code, ok):
    monkeypatch.setenv(fb.GITHUB_PAT_ENV, "tok")
    seen = {}

    def post(url, headers, json, timeout):
        seen.update(url=url, auth=headers["Authorization"], body=json)
        return _Resp(code)

    monkeypatch.setattr(fb.requests, "post", post)
    assert fb.ping_plots_index_rebuild() is ok
    assert seen["url"] == "https://api.github.com/repos/TrueSightDAO/sunmint/dispatches"
    assert seen["auth"] == "Bearer tok"
    assert seen["body"] == {"event_type": "plots-index-rebuild"}


def test_ping_never_raises(monkeypatch):
    monkeypatch.setenv(fb.GITHUB_PAT_ENV, "tok")

    def boom(*a, **k):
        raise OSError("down")

    monkeypatch.setattr(fb.requests, "post", boom)
    assert fb.ping_plots_index_rebuild() is False


# --------------------------------------------------------------------------- spec


def test_dedupe_key_and_spec():
    assert fb.dedupe_key(event()) == "TX-9"
    assert fb.dedupe_key("") == ""
    spec = REGISTRY[fb.FLOW]
    assert spec is fb.SPEC
    assert spec.replaces_actions == ("processFarmBoundaryEvidenceFromTelegramChatLogs",)
    assert (
        spec.claim is fb.claim and spec.release is fb.release and spec.open_claims is fb.open_claims
    )
