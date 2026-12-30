"""Edgar issues a tree's certificate on link / on naming (certificates/tree_certificate.py).

The sheet layer, GitHub and the renderer subprocess are all fakes: these tests pin what
is read, what config the renderer gets, what is uploaded where, and that nothing here can
ever fail the ledger event that triggered it.
"""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path

import pytest

from truesight_dao_client.server.certificates import plot_proximity, tree_certificate as tc
from truesight_dao_client.server.native import qr_code_update as qru
from truesight_dao_client.server.native import tree_planting_link as tpl
from truesight_dao_client.server.native.base import NativeContext

QR = "2024_20261027_17"
TREE = "Edgar_20260908011156_177"
PDF = b"%PDF-1.4 fake certificate"
OLD_SHA = "a" * 40  # blob of the certificate already published


def qr_rows(status="ASSIGNED_TO_TREE", guardian="Alina Aeby", qr=QR):
    header = [""] * 36
    header[0], header[4], header[5] = "QR Code", "Farm name", "State"
    row = [""] * 36
    row[0], row[3], row[4], row[5], row[29] = qr, status, "Oscar's Farm", "Bahia", guardian
    return [header, row]


def tree_row(qr=QR, tree=TREE, **over):
    row = [""] * 22
    row[3], row[6], row[8] = tree, "20260908", "https://example.org/tree.jpg"
    row[10], row[11], row[12] = "-3.3898389", "-51.8511278", "LINKED"
    row[13], row[16], row[17] = "Cacao - Forastero", "2026-09-07T21:30:00-03:00", qr
    for k, v in over.items():
        row[int(k[1:])] = v
    return row


def plot_row(pid, farm, lat, lon):
    r = [""] * 20
    r[0], r[1], r[4], r[13], r[14] = pid, farm, "VALID", str(lat), str(lon)
    return r


PLOTS = [
    ["Plot ID", "Farm"],
    plot_row("V-06-29_plot_1", "paulo-la-do-sitio-para", -3.3899, -51.8512),
    plot_row("FAR_plot", "oscar-bahia", -14.0, -39.0),
]


class Sheets:
    def __init__(self, qr=None, sunmint=None, plots=None):
        self.tabs = {
            tc.QR_TAB: qr if qr is not None else qr_rows(),
            tc.SUNMINT_TAB: sunmint if sunmint is not None else [["hdr"], tree_row()],
            tc.PLOTS_TAB: plots if plots is not None else PLOTS,
        }
        self.reads: list[str] = []

    def get_values(self, spreadsheet_id, rng, key_path=None):
        tab = rng.split("!")[0].strip("'")
        self.reads.append(tab)
        return self.tabs.get(tab, [])


class Resp:
    def __init__(self, status, body=None, content=b""):
        self.status_code, self._body, self.content = status, body or {}, content
        self.text = json.dumps(self._body)

    def json(self):
        return self._body


class GitHub:
    """requests.get/put/post stand-in for the three GitHub calls tree_certificate makes."""

    def __init__(self, exists=False, put_status=201, blob=None, dispatch=204):
        self.exists, self.put_status, self.blob, self.dispatch = exists, put_status, blob, dispatch
        self.puts: list[tuple] = []
        self.posts: list[str] = []
        self.gets: list[str] = []

    def get(self, url, headers=None, timeout=None):
        self.gets.append(url)
        if url.endswith(tc.MARK_PATH):
            return Resp(200, content=b"\x89PNG mark")
        if self.exists:
            return Resp(200, {"sha": OLD_SHA}, content=b"{}")
        return Resp(404)

    def put(self, url, headers=None, json=None, timeout=None):
        self.puts.append((url, json))
        sha = self.blob or tc.git_blob_sha(base64.b64decode(json["content"]))
        return Resp(self.put_status, {"content": {"sha": sha}})

    def post(self, url, headers=None, json=None, timeout=None):
        self.posts.append((url, json))
        return Resp(self.dispatch)


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv(tc.MODE_ENV, "on")
    monkeypatch.setattr(tc, "_headers", lambda: {"Authorization": "Bearer t"})


@pytest.fixture
def world(monkeypatch, on):
    s, gh = Sheets(), GitHub()
    rendered: list[dict] = []

    def fake_render(cfg, workdir):
        rendered.append(cfg)
        return PDF

    monkeypatch.setattr(tc.sheets, "get_values", s.get_values)
    monkeypatch.setattr(tc.requests, "get", gh.get)
    monkeypatch.setattr(tc.requests, "put", gh.put)
    monkeypatch.setattr(tc.requests, "post", gh.post)
    monkeypatch.setattr(tc, "render", fake_render)
    return s, gh, rendered


# --- vendored files stay canonical -------------------------------------------------

# sha256 of the canonical files' bytes (agentic_ai_context 312c55c / autopilot 83f8149).
RENDERER_SHA = "2e48a97bb245a1d860197703b906cc62fc42510e1fc95fae7b009f8265327fcc"
PROXIMITY_SHA = "1d10a8fbc2d9fae68a4390e8410a90649d02413a1be9047c63c55713b3e7095f"


def _body_sha(path: Path, header_lines: range) -> str:
    lines = path.read_bytes().splitlines(keepends=True)
    return hashlib.sha256(
        b"".join(ln for i, ln in enumerate(lines) if i not in header_lines)
    ).hexdigest()


def test_vendored_renderer_is_byte_identical_to_the_canonical_copy():
    assert _body_sha(tc.RENDERER, range(1, 8)) == RENDERER_SHA


def test_vendored_plot_proximity_is_byte_identical_to_the_canonical_copy():
    assert _body_sha(Path(plot_proximity.__file__), range(0, 4)) == PROXIMITY_SHA


def test_border_asset_ships_with_the_package():
    assert tc.BORDER.is_file() and tc.BORDER.read_bytes()[:4] == b"\x89PNG"


# --- off by default -----------------------------------------------------------------


def test_off_by_default_touches_nothing(monkeypatch):
    monkeypatch.delenv(tc.MODE_ENV, raising=False)
    boom = lambda *a, **k: pytest.fail("must not be called when off")  # noqa: E731
    monkeypatch.setattr(tc.sheets, "get_values", boom)
    monkeypatch.setattr(tc.requests, "post", boom)
    assert tc.issue_for_qr(QR, sync_always=True) == {"status": "off", "qr_code": QR}


# --- the happy path -----------------------------------------------------------------


def test_publishes_the_institutional_certificate_and_dispatches_the_sync(world):
    s, gh, rendered = world
    out = tc.issue_for_qr(QR)
    assert out == {
        "status": "published",
        "qr_code": QR,
        "path": f"certs/{QR}__cert.pdf",
        "synced": True,
    }
    ((url, body),) = gh.puts
    assert url.endswith(f"/repos/TrueSightDAO/lineage-assets/contents/certs/{QR}__cert.pdf")
    assert base64.b64decode(body["content"]) == PDF and body["branch"] == "main"
    assert "sha" not in body  # create only, never an overwrite
    # repository_dispatch, not workflow_dispatch: Edgar's PAT has Contents: write only.
    assert gh.posts == [
        (
            "https://api.github.com/repos/TrueSightDAO/lineage-assets/dispatches",
            {"event_type": "sync-lineage-assets"},
        )
    ]
    (cfg,) = rendered
    assert cfg["awardee"] == "Alina Aeby"  # read from col AD, never passed in
    assert list(cfg["variants"]) == ["institutional"]
    assert cfg["ledger_ref"] == TREE


def test_config_fields_come_from_the_tree_row_and_the_bag(world):
    _, _, rendered = world
    tc.issue_for_qr(QR)
    cfg = rendered[0]
    assert cfg["date_display"] == "7 September 2026"  # planter's local day, not UTC's 8th
    assert cfg["coords_line"] == "3.389839° S,   51.851128° W"
    assert cfg["species_line"] == "Species: Cacao - Forastero"
    assert cfg["batch_line"] == "Linked cacao batch: Oscar's Farm, Bahia"
    assert cfg["location_line"] == "La do Sitio (Paulo)"
    assert cfg["photo_url"] == "https://example.org/tree.jpg" and cfg["with_photo"] is True
    assert Path(cfg["border"]) == tc.BORDER


def test_renderer_keys_are_always_present_even_when_the_row_is_sparse(world, monkeypatch):
    s, _, rendered = world
    s.tabs[tc.SUNMINT_TAB] = [["hdr"], tree_row(c8="", c10="", c11="", c13="", c16="")]
    s.tabs[tc.QR_TAB][1][4] = s.tabs[tc.QR_TAB][1][5] = ""
    assert tc.issue_for_qr(QR)["status"] == "published"
    cfg = rendered[0]
    for key in ("location_line", "coords_line", "species_line", "batch_line", "date_display"):
        assert key in cfg
    assert cfg["with_photo"] is False and "photo_url" not in cfg
    assert cfg["date_display"] == "8 September 2026"  # Status date fallback


# --- not issuable: skip, report, never raise -----------------------------------------


@pytest.mark.parametrize(
    "qr,why",
    [
        (qr_rows(status="SOLD"), "not ASSIGNED_TO_TREE"),
        (qr_rows(guardian=""), "no guardian name yet"),
        (qr_rows(guardian="x" * 81), "over 80"),
        (qr_rows(qr="OTHER"), "QR code not found"),
    ],
)
def test_skips_a_qr_that_is_not_issuable(world, qr, why):
    s, gh, rendered = world
    s.tabs[tc.QR_TAB] = qr
    out = tc.issue_for_qr(QR)
    assert out["status"] == "skipped" and why in out["reason"]
    assert rendered == [] and gh.puts == [] and gh.posts == []


@pytest.mark.parametrize(
    "rows,why",
    [
        ([["hdr"]], "no SunMint tree row"),
        ([["hdr"], tree_row(), tree_row(tree="Edgar_dup")], "linked to 2 trees"),
        ([["hdr"], tree_row(tree="")], "no col D tree id"),
    ],
)
def test_skips_without_exactly_one_linked_tree(world, rows, why):
    s, gh, rendered = world
    s.tabs[tc.SUNMINT_TAB] = rows
    out = tc.issue_for_qr(QR)
    assert out["status"] == "skipped" and why in out["reason"] and rendered == []


def test_an_existing_certificate_is_never_overwritten(world):
    s, gh, rendered = world
    gh.exists = True
    assert tc.issue_for_qr(QR) == {
        "status": "exists",
        "qr_code": QR,
        "path": f"certs/{QR}__cert.pdf",
    }
    assert rendered == [] and gh.puts == []


def test_a_reissue_replaces_the_existing_certificate_in_place(world):
    s, gh, rendered = world
    gh.exists = True
    out = tc.issue_for_qr(QR, reissue=True)
    assert out == {
        "status": "reissued",
        "qr_code": QR,
        "path": f"certs/{QR}__cert.pdf",
        "synced": True,
    }
    ((url, body),) = gh.puts
    assert url.endswith(f"/contents/certs/{QR}__cert.pdf")  # same path: links keep working
    assert body["sha"] == OLD_SHA  # replaces exactly the blob that was probed
    assert "re-issued" in body["message"]
    (cfg,) = rendered
    assert cfg["awardee"] == "Alina Aeby"  # the NEW name, re-read from col AD
    assert len(gh.posts) == 1  # provenance sync dispatched


def test_a_reissue_with_no_certificate_yet_is_a_first_issue(world):
    _, gh, _ = world
    out = tc.issue_for_qr(QR, reissue=True)
    assert out["status"] == "published"
    ((_, body),) = gh.puts
    assert "sha" not in body


def test_a_reissue_conflict_is_a_failure_not_a_silent_keep(world):
    _, gh, _ = world
    gh.exists, gh.put_status = True, 409
    out = tc.issue_for_qr(QR, reissue=True)
    assert out["status"] == "failed" and "re-issue conflict" in out["reason"]


def test_a_reissue_still_needs_a_linked_tree_and_a_name(world):
    s, gh, rendered = world
    gh.exists = True
    s.tabs[tc.QR_TAB] = qr_rows(guardian="")
    assert tc.issue_for_qr(QR, reissue=True)["status"] == "skipped"
    assert rendered == [] and gh.puts == []


def test_a_certificate_created_concurrently_is_kept(world):
    _, gh, _ = world
    gh.put_status = 422
    out = tc.issue_for_qr(QR)
    assert out["status"] == "skipped" and "appeared while rendering" in out["reason"]


def test_sync_always_refreshes_the_cache_even_when_nothing_is_issued(world):
    s, gh, _ = world
    s.tabs[tc.QR_TAB] = qr_rows(guardian="")
    assert tc.issue_for_qr(QR, sync_always=True)["synced"] is True
    gh.exists, s.tabs[tc.QR_TAB] = True, qr_rows()
    assert tc.issue_for_qr(QR, sync_always=True)["synced"] is True
    assert len(gh.posts) == 2


def test_unsafe_qr_ids_are_refused_before_any_io(world):
    s, gh, _ = world
    assert tc.issue_for_qr("../etc")["status"] == "skipped" and s.reads == []


# --- failures are reported, never raised ---------------------------------------------


def test_a_blob_mismatch_is_a_failure(world):
    _, gh, _ = world
    gh.blob = "0" * 40
    out = tc.issue_for_qr(QR)
    assert out["status"] == "failed" and "verification failed" in out["reason"]
    assert gh.posts == []


def test_a_renderer_failure_is_reported_and_nothing_is_uploaded(world, monkeypatch):
    _, gh, _ = world

    def broken(cfg, workdir):
        raise RuntimeError("renderer failed (exit 1): FAIL: does not decode")

    monkeypatch.setattr(tc, "render", broken)
    out = tc.issue_for_qr(QR, sync_always=True)
    assert out["status"] == "failed" and "does not decode" in out["reason"]
    assert gh.puts == [] and out["synced"] is True


def test_a_sheet_outage_is_a_failure_not_an_exception(world, monkeypatch):
    def down(*a, **k):
        raise OSError("sheets down")

    monkeypatch.setattr(tc.sheets, "get_values", down)
    assert tc.issue_for_qr(QR)["status"] == "failed"


def test_a_failed_dispatch_does_not_undo_a_published_certificate(world):
    _, gh, _ = world
    gh.dispatch = 500
    out = tc.issue_for_qr(QR)
    assert out["status"] == "published" and "synced" not in out


def test_missing_pat_is_a_failure(monkeypatch, world):
    monkeypatch.setattr(tc, "_headers", lambda: (_ for _ in ()).throw(RuntimeError("no PAT")))
    assert tc.issue_for_qr(QR)["status"] == "failed"


# --- render() drives the vendored renderer as a child process ------------------------


def test_render_runs_the_vendored_renderer_and_returns_the_institutional_pdf(monkeypatch, tmp_path):
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        out = Path(cmd[cmd.index("--outdir") + 1])
        out.mkdir(parents=True)
        (out / "certificate_institutional.pdf").write_bytes(PDF)

        class P:
            returncode, stdout, stderr = 0, "QR_OK", ""

        return P()

    monkeypatch.setattr(tc, "fetch_mark", lambda dest: dest)
    monkeypatch.setattr(tc.subprocess, "run", fake_run)
    assert tc.render({"with_photo": False, "qr_id": QR}, tmp_path) == PDF
    (cmd,) = calls
    assert cmd[1] == str(tc.RENDERER) and "--no-photo" in cmd and "--mark" in cmd
    assert json.loads((tmp_path / "config.json").read_text())["qr_id"] == QR


def test_render_raises_when_the_gate_fails(monkeypatch, tmp_path):
    class P:
        returncode, stdout, stderr = 1, "", "FAIL: finished certificate does not decode"

    monkeypatch.setattr(tc, "fetch_mark", lambda dest: dest)
    monkeypatch.setattr(tc.subprocess, "run", lambda cmd, **kw: P())
    with pytest.raises(RuntimeError, match="does not decode"):
        tc.render({"with_photo": True}, tmp_path)


def test_fetch_mark_reads_the_private_mark(monkeypatch, on, tmp_path):
    gh = GitHub()
    monkeypatch.setattr(tc.requests, "get", gh.get)
    assert tc.fetch_mark(tmp_path / "m.png").read_bytes() == b"\x89PNG mark"
    assert gh.gets[0].endswith("/repos/TrueSightDAO/signature_assets/contents/" + tc.MARK_PATH)


def test_fetch_mark_failure_raises(monkeypatch, on, tmp_path):
    monkeypatch.setattr(tc.requests, "get", lambda *a, **k: Resp(404))
    with pytest.raises(RuntimeError, match="mark fetch"):
        tc.fetch_mark(tmp_path / "m.png")


def test_certificate_probe_error_is_raised(monkeypatch, on):
    monkeypatch.setattr(tc.requests, "get", lambda *a, **k: Resp(500))
    with pytest.raises(RuntimeError, match="probe HTTP 500"):
        tc.certificate_exists(QR)


def test_ambiguous_plot_leaves_the_farm_blank():
    twin = PLOTS + [plot_row("TWIN", "oscar-bahia", -3.3899, -51.8512)]
    assert tc.farm_line(-3.3898389, -51.8511278, twin) == ""
    assert tc.farm_line(None, None, PLOTS) == ""


# --- the two triggers ---------------------------------------------------------------


class Spy:
    def __init__(self):
        self.calls = []

    def __call__(self, qr_code, **kw):
        self.calls.append((qr_code, kw))
        return {"status": "published", "qr_code": qr_code}


def test_a_committed_tree_link_issues_and_syncs(monkeypatch):
    spy = Spy()
    monkeypatch.setattr(tpl.tree_certificate, "issue_for_qr", spy)
    plan = tpl.Plan(qr_code=QR, outcome="LINKED", qr_row=5, planting=object())
    tpl._issue_certificate(plan)
    assert spy.calls == [(QR, {"sync_always": True})]
    assert plan.certificate["status"] == "published"


@pytest.mark.parametrize(
    "plan",
    [
        tpl.Plan(qr_code=QR, outcome="LINKED", qr_row=5, planting=None),  # plot-only link
        tpl.Plan(qr_code=QR, outcome="REJECTED", qr_row=5, planting=object()),
        tpl.Plan(qr_code=QR, outcome="LINKED", qr_row=None, planting=object()),
    ],
)
def test_no_certificate_without_a_committed_tree_link(monkeypatch, plan):
    spy = Spy()
    monkeypatch.setattr(tpl.tree_certificate, "issue_for_qr", spy)
    tpl._issue_certificate(plan)
    assert spy.calls == []


def test_link_handle_calls_the_certificate_step_after_writing(monkeypatch):
    order = []
    plan = tpl.Plan(qr_code=QR, outcome="LINKED")
    monkeypatch.setattr(tpl, "build_plan", lambda e, now: plan)
    monkeypatch.setattr(tpl, "_send_notifications", lambda p: order.append("mail"))
    monkeypatch.setattr(tpl, "_issue_certificate", lambda p: order.append("cert"))
    ctx = NativeContext(text=tpl.LINK_TAG, flow=tpl.FLOW, mode="on", dry_run=False, intake=None)
    tpl.handle(ctx)
    assert order == ["mail", "cert"]


def test_link_dry_run_issues_nothing(monkeypatch):
    monkeypatch.setattr(tpl, "build_plan", lambda e, now: tpl.Plan(qr_code=QR, outcome="LINKED"))
    monkeypatch.setattr(tpl, "_issue_certificate", lambda p: pytest.fail("dry run issued"))
    ctx = NativeContext(text=tpl.LINK_TAG, flow=tpl.FLOW, mode="shadow", dry_run=True, intake=None)
    tpl.handle(ctx)


def test_naming_the_guardian_issues_the_certificate(monkeypatch):
    spy = Spy()
    monkeypatch.setattr(qru.tree_certificate, "issue_for_qr", spy)
    update = qru.QrUpdate(qr_code=QR, guardian_name="Alina Aeby")
    plan = qru.Plan(qr_code=QR, outcome="updated", cells={"AD5": "Alina Aeby"})
    qru._issue_certificate(update, plan)
    assert spy.calls == [(QR, {"reissue": False})]  # a first naming never replaces


@pytest.mark.parametrize(
    "update,plan",
    [
        (qru.QrUpdate(qr_code=QR), qru.Plan(qr_code=QR, outcome="updated", cells={"D5": "SOLD"})),
        (
            qru.QrUpdate(qr_code=QR, guardian_name="Alina"),
            qru.Plan(qr_code=QR, outcome="no updates made"),  # guarded write refused
        ),
        (
            qru.QrUpdate(qr_code=QR, guardian_name="Alina", status="SOLD"),
            qru.Plan(qr_code=QR, outcome="updated", cells={"D5": "SOLD"}),
        ),
    ],
)
def test_no_certificate_unless_a_guardian_name_was_written(monkeypatch, update, plan):
    spy = Spy()
    monkeypatch.setattr(qru.tree_certificate, "issue_for_qr", spy)
    qru._issue_certificate(update, plan)
    assert spy.calls == []


# --- edges --------------------------------------------------------------------------


def test_helpers_on_short_rows_and_odd_values():
    assert tc._cell(["a"], 5) == "" and tc._cell([None], 0) == ""
    assert tc._header_index(["x"], "farm name") is None
    assert tc._display_date("20261340") == "20261340"  # not a real date
    assert tc._display_date("") == "" and tc._display_date("Sept 2026") == "Sept 2026"
    row = tree_row(c16="not-a-time", c6="20261224")
    assert tc.planted_date(row) == "24 December 2026"
    assert tc.coords_line(1.5, 2.5) == "1.500000° N,   2.500000° E"


def test_an_empty_qr_tab_is_a_skip(world):
    s, _, _ = world
    s.tabs[tc.QR_TAB] = []
    assert "tab is empty" in tc.issue_for_qr(QR)["reason"]


def test_bad_coordinates_render_without_coordinates(world):
    s, _, rendered = world
    s.tabs[tc.SUNMINT_TAB] = [["hdr"], tree_row(c10="n/a")]
    tc.issue_for_qr(QR)
    assert rendered[0]["coords_line"] == "" and rendered[0]["location_line"] == ""


def test_an_upload_error_is_a_failure(world):
    _, gh, _ = world
    gh.put_status = 500
    out = tc.issue_for_qr(QR)
    assert out["status"] == "failed" and "upload HTTP 500" in out["reason"]


def test_a_network_error_on_dispatch_is_logged_not_raised(world, monkeypatch):
    def offline(*a, **k):
        raise tc.requests.ConnectionError("offline")

    monkeypatch.setattr(tc.requests, "post", offline)
    assert tc.dispatch_sync() is False


def test_headers_need_the_pat(monkeypatch):
    class S:
        github_pat = ""

    monkeypatch.setattr(tc, "get_settings", lambda: S())
    with pytest.raises(RuntimeError, match="DAO_PROTOCOL_GITHUB_PAT"):
        tc._headers()
    S.github_pat = " tok "
    assert tc._headers()["Authorization"] == "Bearer tok"


# --- photo URL (CFR plantings record github.com tree URLs) ----------------------------


@pytest.mark.parametrize(
    "given,expected",
    [
        (
            "https://github.com/TrueSightDAO/sunmint/tree/main/images/a.jpg",
            "https://raw.githubusercontent.com/TrueSightDAO/sunmint/main/images/a.jpg",
        ),
        (
            "https://github.com/TrueSightDAO/sunmint/blob/main/images/a.jpg?raw=true",
            "https://raw.githubusercontent.com/TrueSightDAO/sunmint/main/images/a.jpg",
        ),
        (
            "https://raw.githubusercontent.com/TrueSightDAO/sunmint/main/images/a.jpg",
            "https://raw.githubusercontent.com/TrueSightDAO/sunmint/main/images/a.jpg",
        ),
        ("https://example.com/p.jpg", "https://example.com/p.jpg"),
    ],
)
def test_photo_fetch_url(given, expected):
    assert tc.photo_fetch_url(given) == expected


def test_build_config_uses_the_raw_photo_url():
    row = [""] * 14
    row[8] = "https://github.com/TrueSightDAO/sunmint/tree/main/images/a.jpg"
    cfg = tc.build_config("pk-x", "A B", {}, row, [])
    assert (
        cfg["photo_url"]
        == "https://raw.githubusercontent.com/TrueSightDAO/sunmint/main/images/a.jpg"
    )
    assert cfg["with_photo"] is True


def test_pledge_qr_certificate_has_no_cacao_batch_line():
    row = [""] * 14
    facts = {
        "farm_name": "ERA Butterfly Effect Club",
        "state": "",
        "currency": "Butterfly Effect Club Tree Planting Pledge - QR Code",
    }
    assert tc.build_config("pk-x", "A B", facts, row, [])["batch_line"] == ""
    bar = {**facts, "farm_name": "Fazenda X", "state": "Bahia", "currency": "Tree Bar 81%"}
    assert tc.build_config("pk-x", "A B", bar, row, [])["batch_line"] == (
        "Linked cacao batch: Fazenda X, Bahia"
    )


def test_pledge_qr_gets_no_sunmint_certificate_but_still_syncs(world):
    s, gh, rendered = world
    row = s.tabs[tc.QR_TAB][1]
    row.extend([""] * (9 - len(row)))
    row[8] = "Butterfly Effect Club Tree Planting Pledge - QR Code"
    out = tc.issue_for_qr(QR, sync_always=True)
    assert out["status"] == "skipped" and "pledge" in out["reason"]
    assert out["synced"] is True
    assert gh.puts == [] and rendered == []
