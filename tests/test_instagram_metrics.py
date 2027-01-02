"""KAN-361: daily Instagram stats into Published Content Index (jobs/instagram_metrics.py)."""

from __future__ import annotations

import pytest

from truesight_dao_client.server.jobs import instagram_metrics as im
from truesight_dao_client.server.services import instagram

NOW = 1_798_416_000.0  # 2026-12-28T00:00:00Z

OLD_HEADER = im.BASE_HEADERS


def media(mid, code, product="REELS", ts="2026-12-13T18:00:00+0000", caption="Hi #cacao"):
    return {
        "id": mid,
        "shortcode": code,
        "permalink": f"https://www.instagram.com/reel/{code}/",
        "media_product_type": product,
        "media_type": "VIDEO" if product == "REELS" else "IMAGE",
        "timestamp": ts,
        "caption": caption,
        "like_count": 4,
        "comments_count": 1,
    }


def test_shortcode():
    assert im.shortcode("https://www.instagram.com/reel/Df1WNc-x2g5/?cplk=M") == "Df1WNc-x2g5"
    assert im.shortcode("https://www.instagram.com/p/ABC_1/") == "ABC_1"
    assert im.shortcode("https://www.instagram.com/agroverse.shop/reel/XYZ/") == "XYZ"
    assert im.shortcode("https://www.instagram.com/share/ELlOAly5a") == ""
    assert im.shortcode("") == ""


def test_content_type():
    assert im.content_type({"media_product_type": "REELS"}) == "Reel"
    assert (
        im.content_type({"media_product_type": "FEED", "media_type": "CAROUSEL_ALBUM"})
        == "Carousel"
    )
    assert im.content_type({"media_product_type": "FEED", "media_type": "IMAGE"}) == "Image"
    assert im.content_type({"media_product_type": "FEED", "media_type": "VIDEO"}) == "Video"


def test_title_and_hashtags():
    cap = "Export day #cacao packing   the pallet\nsecond line #Cacao #brazil #cacao"
    assert im.title_from_caption(cap) == "Export day packing the pallet"
    assert im.hashtags(cap) == "#cacao #brazil"
    assert len(im.title_from_caption("x" * 200)) == 80
    assert im.title_from_caption("") == "" and im.hashtags(None) == ""


def test_stat_values_reel_and_fallbacks():
    ins = {
        "views": 313,
        "reach": 252,
        "likes": 11,
        "comments": 0,
        "shares": 0,
        "saved": 2,
        "ig_reels_avg_watch_time": 9461,
        "ig_reels_video_view_total_time": 2497751,
    }
    assert im.stat_values(media("1", "a"), ins, "2026-12-28") == [
        313,
        "2026-12-28",
        252,
        11,
        0,
        0,
        2,
        9.5,
        0.69,
        "1",
    ]
    # no insights: like/comment counts from the media object, the rest blank
    assert im.stat_values(media("2", "b"), {}, "d") == ["", "d", "", 4, 1, "", "", "", "", "2"]


def test_new_row_shape():
    row = im.new_row(media("9", "abc"), ["s"] * len(im.STAT_HEADERS + ["v", "d"]))
    assert len(row) == len(im.HEADERS)
    assert row[:6] == [
        "2026-12-13",
        "Instagram",
        "Reel",
        "https://www.instagram.com/reel/abc/",
        "PUBLISHED",
        "Hi",
    ]
    assert row[7] == "#cacao" and "KAN-361" in row[13]


class FakeSpreadsheets:
    def __init__(self, cols=18):
        self.cols = cols
        self.requests = []
        self.raw_updates = []
        self.appended = []

    # spreadsheets().get / batchUpdate
    def get(self, spreadsheetId, fields):
        outer = self

        class Ex:
            def execute(self):
                return {
                    "sheets": [
                        {
                            "properties": {
                                "sheetId": 77,
                                "gridProperties": {"columnCount": outer.cols},
                            }
                        }
                    ]
                }

        return Ex()

    def batchUpdate(self, spreadsheetId, body):
        self.requests += body["requests"]
        return type("Ex", (), {"execute": lambda s: {}})()

    # spreadsheets().values()
    def values(self):
        outer = self

        class Values:
            def batchUpdate(self, spreadsheetId, body):
                assert body["valueInputOption"] == "RAW"
                outer.raw_updates += body["data"]
                return type("Ex", (), {"execute": lambda s: {}})()

            def append(self, spreadsheetId, range, valueInputOption, insertDataOption, body):
                assert valueInputOption == "RAW"
                outer.appended += body["values"]
                return type("Ex", (), {"execute": lambda s: {}})()

        return Values()


@pytest.fixture(autouse=True)
def no_tracked_by_default(monkeypatch):
    monkeypatch.setattr(instagram, "list_discovered_media", lambda u, limit=100: [])


@pytest.fixture
def sheet(monkeypatch):
    fake = FakeSpreadsheets()
    state = {"rows": []}
    monkeypatch.setattr(im, "_service", lambda: fake)
    monkeypatch.setattr(im.sheets, "get_values", lambda sid, a1, **_: state["rows"])
    monkeypatch.setattr(im.sheets, "sheet_id", lambda sid, tab, **_: 77)
    monkeypatch.setattr(im.sheets, "anchored_append_range", lambda sid, a1, **_: a1)
    fake.state = state
    return fake


def test_run_updates_listed_and_appends_new(sheet, monkeypatch):
    sheet.state["rows"] = [
        OLD_HEADER,
        [
            "2026-11-17",
            "Instagram",
            "Reel",
            "https://www.instagram.com/reel/AAA/?cplk=M",
            "PUBLISHED",
        ],
        ["2026-11-20", "TikTok", "video", "https://www.tiktok.com/@x/video/1"],
        ["2026-12-01", "Instagram", "reel", "https://www.instagram.com/reel/GARY/"],
    ]
    posts = [
        media("1", "AAA", ts="2026-11-17T10:00:00+0000"),
        media("2", "NEW", product="FEED", ts="2026-12-20T10:00:00+0000", caption="=1+1 hi"),
    ]
    monkeypatch.setattr(instagram, "list_media", lambda limit=None: posts)
    monkeypatch.setattr(instagram, "media_insights", lambda m: {"views": int(m["id"]) * 10})
    out = im.run(now=NOW)
    assert out == {
        "updated": 1,
        "added": 1,
        "insight_errors": 0,
        "skipped": "",
        "tracked": {"garyjob": {"updated": 0, "added": 0, "error": ""}},
    }
    # widened 18 -> 24 columns and wrote the full header
    assert sheet.requests[0]["appendDimension"]["length"] == 6
    header = next(u for u in sheet.raw_updates if u["range"].endswith("A1:X1"))
    assert header["values"] == [im.HEADERS]
    # listed reel: only O:X of row 2
    upd = next(u for u in sheet.raw_updates if u["range"].endswith("O2:X2"))
    assert upd["values"][0][:2] == [10, "2026-12-28"]
    assert not any(u["range"].endswith("4:X4") for u in sheet.raw_updates)  # Gary's row untouched
    # new post appended RAW (a caption starting with '=' stays text)
    assert len(sheet.appended) == 1 and sheet.appended[0][2] == "Image"
    assert sheet.appended[0][6] == "=1+1 hi" and sheet.appended[0][14] == 20


def test_run_header_already_current(sheet, monkeypatch):
    sheet.state["rows"] = [im.HEADERS]
    monkeypatch.setattr(instagram, "list_media", lambda limit=None: [])
    assert im.run(now=NOW)["added"] == 0
    assert sheet.requests == [] and sheet.raw_updates == []


def test_run_wide_enough_tab_and_empty_sheet(sheet, monkeypatch):
    sheet.cols = 30
    monkeypatch.setattr(instagram, "list_media", lambda limit=None: [media("1", "Z")])
    monkeypatch.setattr(instagram, "media_insights", lambda m: {})
    out = im.run(now=NOW)
    assert sheet.requests == []  # no widening needed
    assert out["added"] == 1


def test_run_insight_errors_still_write(sheet, monkeypatch):
    sheet.state["rows"] = [im.HEADERS]

    def boom(m):
        raise instagram.InstagramError("insights unavailable")

    monkeypatch.setattr(
        instagram, "list_media", lambda limit=None: [media("1", "Q"), media("2", "Q")]
    )
    monkeypatch.setattr(instagram, "media_insights", boom)
    out = im.run(now=NOW)
    assert out["insight_errors"] == 2
    assert out["added"] == 1  # same shortcode twice is only appended once
    assert sheet.appended[0][17:19] == [4, 1]


def test_run_without_token(monkeypatch):
    def nope(limit=None):
        raise instagram.NotConfigured("no token")

    monkeypatch.setattr(instagram, "list_media", nope)
    out = im.run(now=NOW)
    assert out["skipped"] == "no token" and out["updated"] == 0


def test_main(monkeypatch, capsys):
    monkeypatch.setattr(im, "run", lambda: {"updated": 0})
    im.main([])
    assert "updated" in capsys.readouterr().out


def test_key_path_is_content_sa():
    assert im.key_path().endswith("agroverse_ledger_manager_gdrive_key.json")


def test_service_uses_content_sa(monkeypatch):
    seen = []

    class Svc:
        def spreadsheets(self):
            return "S"

    monkeypatch.setattr(im.sheets, "sheets_service", lambda key: seen.append(key) or Svc())
    assert im._service() == "S" and seen == [im.key_path()]


def public(mid, code, product="REELS", views=1440, ts="2027-01-01T04:59:24+0000"):
    m = {
        "id": mid,
        "permalink": f"https://www.instagram.com/reel/{code}/",
        "media_product_type": product,
        "media_type": "VIDEO" if product == "REELS" else "IMAGE",
        "timestamp": ts,
        "caption": "Bean to bar #cacao",
        "like_count": 11,
        "comments_count": 2,
    }
    if views is not None:
        m["view_count"] = views
    return m


def test_public_stat_values():
    assert im.public_stat_values(public("9", "R"), "2027-01-02") == [
        1440,
        "2027-01-02",
        "",
        11,
        2,
        "",
        "",
        "",
        "",
        "9",
    ]
    assert im.public_stat_values(public("9", "R", views=None), "d")[0] == ""


def test_tracked_accounts(monkeypatch):
    monkeypatch.setattr(im.get_settings(), "instagram_tracked_accounts", " @garyjob, ,x ")
    assert im.tracked_accounts() == ["garyjob", "x"]
    monkeypatch.setattr(im.get_settings(), "instagram_tracked_accounts", "")
    assert im.tracked_accounts() == []


def test_run_tracked_account(sheet, monkeypatch):
    sheet.state["rows"] = [
        im.HEADERS,
        ["2026-12-01", "Instagram", "reel", "https://www.instagram.com/reel/GARY/"],
        ["2026-12-02", "Instagram (@garyjob)", "Reel", "https://www.instagram.com/reel/OLD/"],
    ]
    monkeypatch.setattr(im.get_settings(), "instagram_tracked_accounts", "garyjob")
    monkeypatch.setattr(instagram, "list_media", lambda limit=None: [media("1", "COLLAB")])
    monkeypatch.setattr(instagram, "media_insights", lambda m: {"views": 5})
    seen = []
    posts = [
        public("2", "GARY"),  # listed manually as "Instagram": refreshed
        public("3", "OLD"),  # listed under the account label: refreshed
        public("4", "NEW", product="FEED", views=None),  # appended
        public("5", "COLLAB"),  # already written for @agroverse.shop this run
        {"id": "6"},  # no permalink: skipped
    ]
    monkeypatch.setattr(
        instagram, "list_discovered_media", lambda u, limit=100: seen.append((u, limit)) or posts
    )
    out = im.run(now=NOW)
    assert seen == [("garyjob", 100)]
    assert out["tracked"] == {"garyjob": {"updated": 2, "added": 1, "error": ""}}
    ranges = {u["range"].split("!")[1]: u["values"][0] for u in sheet.raw_updates}
    assert ranges["O2:X2"][:5] == [1440, "2026-12-28", "", 11, 2]
    assert ranges["O3:X3"][-1] == "3"
    new = [r for r in sheet.appended if r[1] == "Instagram (@garyjob)"]
    assert len(new) == 1 and new[0][2] == "Image" and new[0][14] == ""
    assert "public stats" in new[0][13]
    assert sum(1 for r in sheet.appended if "COLLAB" in r[3]) == 1


def test_run_tracked_account_error(sheet, monkeypatch):
    sheet.state["rows"] = [im.HEADERS]
    monkeypatch.setattr(im.get_settings(), "instagram_tracked_accounts", "garyjob")
    monkeypatch.setattr(instagram, "list_media", lambda limit=None: [])

    def boom(u, limit=100):
        raise instagram.InstagramError("not a business account")

    monkeypatch.setattr(instagram, "list_discovered_media", boom)
    out = im.run(now=NOW)
    assert out["tracked"]["garyjob"]["error"] == "not a business account"
    assert sheet.appended == []
