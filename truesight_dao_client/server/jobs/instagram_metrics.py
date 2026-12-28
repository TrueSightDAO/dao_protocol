"""KAN-361: daily Instagram stats into the ``Published Content Index`` tab.

The Content Marketing Schedule sheet (``1ghZXe…``; custodian SA agroverse_ledger_manager)
already lists published posts in ``Published Content Index``, with ``views`` and
``metrics_snapshot_date`` columns. Gary (2026-12-28): extend that tab rather than add a new
one. Once a day this job:

* refreshes ``views`` + ``metrics_snapshot_date`` (O:P) and the stat columns it owns (Q:X:
  reach, likes, comments, shares, saves, avg watch secs, total watch hours, media id) on every
  Instagram row whose URL is an @agroverse.shop post (matched on the post's shortcode), and
* appends a row for every @agroverse.shop post not listed yet.

Human-owned columns (A:N: title, master asset, notes, ...) of existing rows are never
written. TikTok rows and Instagram rows from other accounts are left alone. The tab holds
the latest numbers; history lives in Meta (and in the sheet's version history).

Run daily by ``deploy/truesight-dao-instagram-metrics.timer`` (console script
``truesight-dao-sync-instagram-metrics``). Without a token it logs and exits.
"""

from __future__ import annotations

import argparse
import logging
import re
import time
from datetime import datetime, timezone

from ..config import get_settings
from ..services import instagram
from ..sheets import base as sheets

logger = logging.getLogger("dao_protocol.jobs.instagram_metrics")

SHEET_ID = "1ghZXeMqFq97Vl6yLKrtDmMQdQkd-4EN5yQs34NA_sBQ"
TAB = "Published Content Index"

BASE_HEADERS = [
    "publish_date",
    "platform",
    "content_type",
    "url",
    "status",
    "title_topic",
    "caption",
    "hashtags",
    "duration_secs",
    "resolution",
    "master_asset",
    "da_record",
    "collection",
    "notes",
    "views",
    "metrics_snapshot_date",
]
STAT_HEADERS = [
    "reach",
    "likes",
    "comments",
    "shares",
    "saves",
    "avg_watch_secs",
    "total_watch_hours",
    "ig_media_id",
]
HEADERS = BASE_HEADERS + STAT_HEADERS
COL_PLATFORM = 1  # B
COL_URL = 3  # D
FIRST_STAT_COL = "O"  # views
LAST_COL = "X"

CONTENT_TYPES = {"REELS": "Reel", "CAROUSEL_ALBUM": "Carousel", "IMAGE": "Image"}
_SHORTCODE_RE = re.compile(r"instagram\.com/(?:[^/]+/)?(?:reel|reels|p|tv)/([A-Za-z0-9_-]+)")
_HASHTAG_RE = re.compile(r"#[\wÀ-ɏ]+")


def key_path() -> str:
    return get_settings().google_sa_json_content


def shortcode(url: str) -> str:
    m = _SHORTCODE_RE.search(url or "")
    return m.group(1) if m else ""


def content_type(media: dict) -> str:
    product = media.get("media_product_type") or ""
    if product in CONTENT_TYPES:
        return CONTENT_TYPES[product]
    return CONTENT_TYPES.get(media.get("media_type") or "", "Video")


def title_from_caption(caption: str) -> str:
    first = (caption or "").strip().split("\n", 1)[0]
    first = _HASHTAG_RE.sub("", first)
    first = " ".join(first.split())
    return first if len(first) <= 80 else first[:79].rstrip() + "…"


def hashtags(caption: str) -> str:
    seen: list[str] = []
    for tag in _HASHTAG_RE.findall(caption or ""):
        if tag.lower() not in (t.lower() for t in seen):
            seen.append(tag)
    return " ".join(seen)


def stat_values(media: dict, insights: dict, snapshot: str) -> list:
    """Values for O:X (views, snapshot date, reach … media id)."""

    def n(key, fallback=None):
        v = insights.get(key)
        if v is None:
            v = fallback
        return "" if v is None else v

    avg_ms = insights.get("ig_reels_avg_watch_time")
    total_ms = insights.get("ig_reels_video_view_total_time")
    return [
        n("views"),
        snapshot,
        n("reach"),
        n("likes", media.get("like_count")),
        n("comments", media.get("comments_count")),
        n("shares"),
        n("saved"),
        "" if avg_ms is None else round(avg_ms / 1000, 1),
        "" if total_ms is None else round(total_ms / 3_600_000, 2),
        str(media.get("id") or ""),
    ]


def new_row(media: dict, stats: list) -> list:
    caption = media.get("caption") or ""
    return [
        (media.get("timestamp") or "")[:10],
        "Instagram",
        content_type(media),
        media.get("permalink") or "",
        "PUBLISHED",
        title_from_caption(caption),
        caption,
        hashtags(caption),
        "",
        "",
        "",
        "",
        "",
        "Added by Edgar from @agroverse.shop (KAN-361)",
        *stats,
    ]


def _service():
    return sheets.sheets_service(key_path()).spreadsheets()


def ensure_columns(rows: list[list]) -> list[list]:
    """Make sure the tab is wide enough and row 1 names the stat columns."""
    header = rows[0] if rows else []
    if header[: len(HEADERS)] == HEADERS:
        return rows
    svc = _service()
    sid = sheets.sheet_id(SHEET_ID, TAB, key_path=key_path())
    meta = svc.get(
        spreadsheetId=SHEET_ID, fields="sheets(properties(sheetId,gridProperties))"
    ).execute()
    cols = next(
        s["properties"]["gridProperties"].get("columnCount", 26)
        for s in meta["sheets"]
        if s["properties"]["sheetId"] == sid
    )
    if cols < len(HEADERS):
        svc.batchUpdate(
            spreadsheetId=SHEET_ID,
            body={
                "requests": [
                    {
                        "appendDimension": {
                            "sheetId": sid,
                            "dimension": "COLUMNS",
                            "length": len(HEADERS) - cols,
                        }
                    }
                ]
            },
        ).execute()
    _write_raw([{"range": f"{sheets.quoted_prefix(TAB)}!A1:{LAST_COL}1", "values": [HEADERS]}])
    rows = [HEADERS] + rows[1:] if rows else [HEADERS]
    return rows


def _write_raw(data: list[dict]) -> None:
    """RAW, so a caption starting with '=' or '+' is never parsed as a formula."""
    _service().values().batchUpdate(
        spreadsheetId=SHEET_ID, body={"valueInputOption": "RAW", "data": data}
    ).execute()


def _append_raw(rows: list[list]) -> None:
    _service().values().append(
        spreadsheetId=SHEET_ID,
        range=sheets.anchored_append_range(
            SHEET_ID, f"{sheets.quoted_prefix(TAB)}!A:{LAST_COL}", key_path=key_path()
        ),
        valueInputOption="RAW",
        insertDataOption="INSERT_ROWS",
        body={"values": rows},
    ).execute()


def run(now: float | None = None) -> dict:
    now = time.time() if now is None else now
    snapshot = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")
    result = {"updated": 0, "added": 0, "insight_errors": 0, "skipped": ""}
    try:
        media = instagram.list_media()
    except instagram.NotConfigured as e:
        result["skipped"] = str(e)
        logger.info("instagram metrics: %s", e)
        return result
    prefix = sheets.quoted_prefix(TAB)
    rows = sheets.get_values(SHEET_ID, f"{prefix}!A:{LAST_COL}", key_path=key_path())
    rows = ensure_columns(rows)
    listed: dict[str, int] = {}
    for i, r in enumerate(rows[1:], start=2):
        platform = r[COL_PLATFORM] if len(r) > COL_PLATFORM else ""
        url = r[COL_URL] if len(r) > COL_URL else ""
        code = shortcode(url)
        if code and str(platform).strip().lower() == "instagram":
            listed.setdefault(code, i)
    updates, appends = [], []
    for m in sorted(media, key=lambda x: x.get("timestamp") or ""):
        try:
            insights = instagram.media_insights(m)
        except instagram.InstagramError as e:
            logger.warning("instagram metrics: %s", e)
            insights = {}
            result["insight_errors"] += 1
        stats = stat_values(m, insights, snapshot)
        code = m.get("shortcode") or shortcode(m.get("permalink") or "")
        if code in listed:
            r = listed[code]
            updates.append(
                {"range": f"{prefix}!{FIRST_STAT_COL}{r}:{LAST_COL}{r}", "values": [stats]}
            )
        else:
            appends.append(new_row(m, stats))
            listed[code] = -1
    if updates:
        _write_raw(updates)
        result["updated"] = len(updates)
    if appends:
        _append_raw(appends)
        result["added"] = len(appends)
    logger.info("instagram metrics: %s", result)
    return result


def main(argv: list[str] | None = None) -> None:
    argparse.ArgumentParser(description=__doc__.split("\n", 1)[0]).parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    print(run())
