"""KAN-361: Instagram Graph API for @agroverse.shop -- read stats, publish posts.

Uses the "Instagram API with Facebook Login" (the only flavour that can tag shop products)
with a never-expiring System User token (``DAO_PROTOCOL_INSTAGRAM_TOKEN``): system user
"content-engine" in the Agroverse business portfolio, app "Agroverse Content Engine".

Everything Envoy and Sophia need goes through the ``truesight-dao-instagram`` console script
on the Edgar box (``ssh dao_protocol`` / Sophia: ``ssh dao-protocol``)::

    truesight-dao-instagram media --limit 10          # recent posts with their stats
    truesight-dao-instagram products                  # shop catalog (ids to tag)
    truesight-dao-instagram quota                     # API posts used in the last 24 h
    truesight-dao-instagram get /{ig_user_id} fields=username,followers_count
    truesight-dao-instagram publish-reel --video-file clip.mp4 --caption-file cap.txt \\
        --product 25245612891748094                   # DRY RUN: prints the plan only
    truesight-dao-instagram publish-reel ... --confirm  # really posts (needs Gary's OK)

Publishing is outward-facing: without ``--confirm`` nothing is sent to Instagram. Every post
gets the default collaborator(s) (``instagram_default_collaborators``, Gary's @garyjob)
unless ``--no-collaborators`` is given; the invitee accepts in the Instagram app.

Local video files: ``--video-file`` is copied into ``instagram_staging_dir`` under a random
token and Meta fetches it from ``{instagram_public_base_url}/instagram/staged/<token>.mp4``
(routes/instagram_staging.py); the copy is deleted once the post is published or fails.
Meta's resumable upload (rupload) fails with ``ProcessingFailedError`` for any Reel longer
than about 30 s, so it is not used.

Facebook: every Reel is also posted to the Agroverse Facebook Page (``facebook_page_id``)
through the Page Reels API with the same video URL and caption, the way the Instagram app
shares to Facebook. ``--no-facebook`` skips it. A Facebook failure never undoes the
Instagram post: it is reported under ``facebook.error``. Facebook's Reels API has no
product tags and cannot tag a personal profile (checked 2026-12-29: ``product_tags`` is
accepted and silently dropped, ``collaborators``/``tags`` are rejected), so the Facebook
caption gets one "name: shop link" line per tagged product instead; tag people by hand
in Meta Business Suite.

Limits (Meta): 100 API posts per 24 h; no music library, stickers or polls (bake audio into
the video); up to 3 collaborators; up to 30 product tags on a Reel (5 per image), and only
products whose ``review_status`` is ``approved``.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import shutil
import time
from pathlib import Path

import requests

from ..config import get_settings

logger = logging.getLogger("dao_protocol.instagram")

GRAPH = "https://graph.facebook.com"
FB_RUPLOAD = "https://rupload.facebook.com/video-upload"
TIMEOUT_S = 60
POLL_S = 5
POLL_MAX_S = 15 * 60

MAX_COLLABORATORS = 3
MAX_REEL_PRODUCT_TAGS = 30
MAX_IMAGE_PRODUCT_TAGS = 5
MAX_CAROUSEL_ITEMS = 10
MAX_CAPTION = 2200
STAGED_NAME = re.compile(r"^([0-9a-f]{32})\.mp4$")

# Insight metrics, most to least specific. Reels answer the first set; feed videos and
# images reject the reel-only watch-time metrics, so we fall back.
METRICS_REELS = (
    "views",
    "reach",
    "likes",
    "comments",
    "shares",
    "saved",
    "ig_reels_avg_watch_time",
    "ig_reels_video_view_total_time",
)
METRICS_FEED = ("views", "reach", "likes", "comments", "shares", "saved")
METRICS_MIN = ("reach", "likes", "comments", "saved")

MEDIA_FIELDS = (
    "id,caption,media_type,media_product_type,permalink,shortcode,timestamp,"
    "like_count,comments_count"
)


class InstagramError(RuntimeError):
    """A Graph API call failed (message carries Meta's error text, never the token)."""


class NotConfigured(InstagramError):
    """No ``DAO_PROTOCOL_INSTAGRAM_TOKEN`` on this host."""


def _token() -> str:
    token = (get_settings().instagram_token or "").strip()
    if not token:
        raise NotConfigured("DAO_PROTOCOL_INSTAGRAM_TOKEN is not set on this host (KAN-361)")
    return token


def ig_user_id() -> str:
    return get_settings().instagram_user_id


def catalog_id() -> str:
    return get_settings().instagram_catalog_id


def _url(path: str) -> str:
    return f"{GRAPH}/{get_settings().instagram_graph_version}/{path.lstrip('/')}"


def _check(resp: requests.Response, what: str) -> dict:
    try:
        data = resp.json()
    except ValueError:
        data = {}
    if resp.status_code >= 400 or (isinstance(data, dict) and "error" in data):
        err = data.get("error", {}) if isinstance(data, dict) else {}
        msg = err.get("error_user_msg") or err.get("message") or resp.text[:300]
        raise InstagramError(f"{what} failed: HTTP {resp.status_code} {msg}")
    return data


def get(path: str, params: dict | None = None) -> dict:
    q = dict(params or {})
    q["access_token"] = _token()
    return _check(requests.get(_url(path), params=q, timeout=TIMEOUT_S), f"GET {path}")


def post(path: str, data: dict | None = None) -> dict:
    body = {k: v for k, v in (data or {}).items() if v not in (None, "")}
    body["access_token"] = _token()
    return _check(requests.post(_url(path), data=body, timeout=TIMEOUT_S), f"POST {path}")


# -- reading -------------------------------------------------------------------------------


def list_media(limit: int | None = None) -> list[dict]:
    """Posts of @agroverse.shop, newest first (all of them when ``limit`` is None)."""
    out: list[dict] = []
    params = {"fields": MEDIA_FIELDS, "limit": 100}
    data = get(f"/{ig_user_id()}/media", params)
    while True:
        out += data.get("data") or []
        if limit is not None and len(out) >= limit:
            return out[:limit]
        nxt = (data.get("paging") or {}).get("next")
        if not nxt:
            return out
        data = _check(requests.get(nxt, timeout=TIMEOUT_S), "GET media (next page)")


DISCOVERY_MEDIA_FIELDS = (
    "id,caption,media_type,media_product_type,permalink,timestamp,"
    "like_count,comments_count,view_count"
)


def list_discovered_media(username: str, limit: int = 100) -> list[dict]:
    """Public posts of another professional account (``business_discovery``), newest first."""
    out: list[dict] = []
    after = ""
    while len(out) < limit:
        page = min(50, limit - len(out))
        edge = f"media.limit({page})" + (f".after({after})" if after else "")
        data = get(
            f"/{ig_user_id()}",
            {
                "fields": f"business_discovery.username({username}){{{edge}{{{DISCOVERY_MEDIA_FIELDS}}}}}"
            },
        )
        media = ((data.get("business_discovery") or {}).get("media")) or {}
        rows = media.get("data") or []
        out += rows
        paging = media.get("paging") or {}
        after = (paging.get("cursors") or {}).get("after") or ""
        if not rows or not after or not paging.get("next", True):
            break
    return out[:limit]


def media_insights(media: dict) -> dict:
    """``{metric: value}`` for one post; tries the richest metric set the post accepts."""
    sets = [METRICS_FEED, METRICS_MIN]
    if media.get("media_product_type") == "REELS":
        sets.insert(0, METRICS_REELS)
    last: Exception | None = None
    for metrics in sets:
        try:
            data = get(f"/{media['id']}/insights", {"metric": ",".join(metrics)})
        except InstagramError as e:
            last = e
            continue
        out = {}
        for d in data.get("data") or []:
            values = d.get("values") or [{}]
            out[d.get("name")] = values[0].get("value", d.get("total_value", {}).get("value"))
        return out
    raise InstagramError(f"insights for {media.get('id')}: {last}")


def catalog_products(query: str = "") -> list[dict]:
    """Products of the shop catalog (``product_id`` is what a product tag needs)."""
    params = {"catalog_id": catalog_id()}
    if query:
        params["q"] = query
    out: list[dict] = []
    data = get(f"/{ig_user_id()}/catalog_product_search", params)
    while True:
        out += data.get("data") or []
        nxt = (data.get("paging") or {}).get("next")
        if not nxt:
            return out
        data = _check(requests.get(nxt, timeout=TIMEOUT_S), "GET catalog (next page)")


def publishing_quota() -> dict:
    data = get(f"/{ig_user_id()}/content_publishing_limit", {"fields": "quota_usage,config"})
    row = (data.get("data") or [{}])[0]
    return {
        "used": row.get("quota_usage"),
        "total": (row.get("config") or {}).get("quota_total"),
        "window_s": (row.get("config") or {}).get("quota_duration"),
    }


# -- publishing ----------------------------------------------------------------------------


def default_collaborators() -> list[str]:
    raw = get_settings().instagram_default_collaborators or ""
    return [h.strip().lstrip("@") for h in re.split(r"[,\s]+", raw) if h.strip()]


def validate_plan(plan: dict) -> list[str]:
    """Problems that would make Meta reject the post (empty list = fine)."""
    errors = []
    kind = plan["kind"]
    caption = plan.get("caption") or ""
    if len(caption) > MAX_CAPTION:
        errors.append(f"caption is {len(caption)} characters (max {MAX_CAPTION})")
    if caption.count("#") > 30:
        errors.append("caption has more than 30 hashtags")
    if len(plan.get("collaborators") or []) > MAX_COLLABORATORS:
        errors.append(f"at most {MAX_COLLABORATORS} collaborators")
    products = plan.get("products") or []
    if kind == "reel":
        if not (plan.get("video_url") or plan.get("video_file")):
            errors.append("a reel needs --video-file or --video-url")
        if plan.get("video_file") and not Path(plan["video_file"]).is_file():
            errors.append(f"video file not found: {plan['video_file']}")
        if len(products) > MAX_REEL_PRODUCT_TAGS:
            errors.append(f"at most {MAX_REEL_PRODUCT_TAGS} product tags on a reel")
    elif kind == "image":
        if not plan.get("image_url"):
            errors.append("an image post needs --image-url (a public https URL)")
        if len(products) > MAX_IMAGE_PRODUCT_TAGS:
            errors.append(f"at most {MAX_IMAGE_PRODUCT_TAGS} product tags on an image")
    elif kind == "carousel":
        items = plan.get("items") or []
        if not 2 <= len(items) <= MAX_CAROUSEL_ITEMS:
            errors.append(f"a carousel needs 2 to {MAX_CAROUSEL_ITEMS} items")
        if products:
            errors.append("product tags on carousels are not supported by this tool yet")
    return errors


def check_products(product_ids: list[str]) -> list[str]:
    """Problems with the product ids (unknown, or not approved for tagging)."""
    if not product_ids:
        return []
    known = {str(p.get("product_id")): p for p in catalog_products()}
    errors = []
    for pid in product_ids:
        p = known.get(str(pid))
        if not p:
            errors.append(f"product {pid} is not in catalog {catalog_id()}")
        elif p.get("review_status") not in (None, "approved"):
            errors.append(f"product {pid} is not approved for tagging ({p.get('review_status')})")
    return errors


def _product_tags(product_ids: list[str], with_position: bool) -> str | None:
    if not product_ids:
        return None
    tags = [{"product_id": str(pid)} for pid in product_ids]
    if with_position:  # image tags need a position; spread them down the middle
        for i, tag in enumerate(tags):
            tag.update({"x": 0.5, "y": round((i + 1) / (len(tags) + 1), 2)})
    return json.dumps(tags)


def _wait_ready(container_id: str, sleep=time.sleep) -> None:
    waited = 0
    while True:
        st = get(f"/{container_id}", {"fields": "status_code,status"})
        code = st.get("status_code")
        if code in ("FINISHED", "PUBLISHED"):
            return
        if code in ("ERROR", "EXPIRED"):
            raise InstagramError(f"container {container_id} {code}: {st.get('status')}")
        if waited >= POLL_MAX_S:
            raise InstagramError(f"container {container_id} still {code} after {waited}s")
        sleep(POLL_S)
        waited += POLL_S


def _staging_dir() -> Path:
    return Path(get_settings().instagram_staging_dir)


def stage_video(video_file: str) -> tuple[Path, str]:
    """Copy a local video where the API serves it; return (staged path, public URL)."""
    d = _staging_dir()
    d.mkdir(parents=True, exist_ok=True)
    now = time.time()
    for old in d.glob("*.mp4"):  # leftovers from a crashed run
        if now - old.stat().st_mtime > get_settings().instagram_staging_ttl_s:
            old.unlink(missing_ok=True)
    name = f"{secrets.token_hex(16)}.mp4"
    staged = d / name
    shutil.copyfile(video_file, staged)
    base = get_settings().instagram_public_base_url.rstrip("/")
    return staged, f"{base}/instagram/staged/{name}"


def staged_video(name: str) -> Path | None:
    """The staged file for ``name`` (``<32 hex>.mp4``) if it exists and has not expired."""
    if not STAGED_NAME.match(name):
        return None
    path = _staging_dir() / name
    if not path.is_file():
        return None
    if time.time() - path.stat().st_mtime > get_settings().instagram_staging_ttl_s:
        return None
    return path


def _publish(container_id: str) -> dict:
    media = post(f"/{ig_user_id()}/media_publish", {"creation_id": container_id})
    media_id = media.get("id")
    info = get(f"/{media_id}", {"fields": "id,permalink,shortcode,timestamp"})
    return info


def publish(plan: dict, sleep=time.sleep) -> dict:
    """Create the container(s), wait for Meta to process them, publish. Returns the post."""
    errors = validate_plan(plan) + check_products(plan.get("products") or [])
    if errors:
        raise InstagramError("; ".join(errors))
    collaborators = json.dumps(plan["collaborators"]) if plan.get("collaborators") else None
    common = {"caption": plan.get("caption") or "", "collaborators": collaborators}
    if plan.get("location_id"):
        common["location_id"] = plan["location_id"]
    kind = plan["kind"]
    ig = ig_user_id()
    if kind == "reel":
        body = dict(
            common,
            media_type="REELS",
            share_to_feed="true" if plan.get("share_to_feed", True) else "false",
            cover_url=plan.get("cover_url"),
            thumb_offset=plan.get("thumb_offset_ms"),
            product_tags=_product_tags(plan.get("products") or [], with_position=False),
        )
        staged = None
        if plan.get("video_file"):
            staged, video_url = stage_video(plan["video_file"])
        else:
            video_url = plan["video_url"]
        body["video_url"] = video_url
        try:
            container = post(f"/{ig}/media", body)["id"]
            _wait_ready(container, sleep=sleep)
            result = _publish(container)
            logger.info("instagram: published reel %s", result.get("permalink"))
            if plan.get("facebook"):
                description = _with_product_links(
                    plan.get("caption") or "", plan.get("products") or []
                )
                result["facebook"] = _facebook_or_error(video_url, description, sleep=sleep)
        finally:
            if staged is not None:
                staged.unlink(missing_ok=True)
        return result
    elif kind == "image":
        created = post(
            f"/{ig}/media",
            dict(
                common,
                image_url=plan["image_url"],
                product_tags=_product_tags(plan.get("products") or [], with_position=True),
            ),
        )
        container = created["id"]
    elif kind == "carousel":
        children = []
        for item in plan["items"]:
            is_video = bool(re.search(r"\.(mp4|mov)(\?|$)", item, re.I))
            child = {"is_carousel_item": "true"}
            if is_video:
                child.update(media_type="VIDEO", video_url=item)
            else:
                child["image_url"] = item
            cid = post(f"/{ig}/media", child)["id"]
            if is_video:
                _wait_ready(cid, sleep=sleep)
            children.append(cid)
        container = post(
            f"/{ig}/media", dict(common, media_type="CAROUSEL", children=",".join(children))
        )["id"]
    else:
        raise InstagramError(f"unknown post kind {kind!r}")
    _wait_ready(container, sleep=sleep)
    result = _publish(container)
    logger.info("instagram: published %s %s", kind, result.get("permalink"))
    return result


# -- Facebook Page Reels -------------------------------------------------------------------


def page_token() -> str:
    """The Agroverse Page's access token (the Page Reels API refuses the System User's)."""
    page = get_settings().facebook_page_id
    tok = get(f"/{page}", {"fields": "access_token"}).get("access_token")
    if not tok:
        raise InstagramError(f"no Page access token for Facebook Page {page}")
    return tok


def publish_facebook_reel(video_url: str, description: str, sleep=time.sleep) -> dict:
    """Post a Reel to the Facebook Page: start, Meta fetches ``video_url``, finish."""
    tok = page_token()
    page = get_settings().facebook_page_id

    def fb_post(data: dict) -> dict:
        resp = requests.post(
            _url(f"/{page}/video_reels"), data=dict(data, access_token=tok), timeout=TIMEOUT_S
        )
        return _check(resp, f"facebook reel {data['upload_phase']}")

    vid = fb_post({"upload_phase": "start"})["video_id"]
    version = get_settings().instagram_graph_version
    resp = requests.post(
        f"{FB_RUPLOAD}/{version}/{vid}",
        headers={"Authorization": f"OAuth {tok}", "file_url": video_url},
        timeout=TIMEOUT_S,
    )
    _check(resp, "facebook reel upload")
    waited = 0
    while True:
        resp = requests.get(
            _url(f"/{vid}"), params={"fields": "status", "access_token": tok}, timeout=TIMEOUT_S
        )
        st = _check(resp, "facebook reel status").get("status") or {}
        phase = (st.get("uploading_phase") or {}).get("status")
        if phase == "complete":
            break
        if phase == "error" or st.get("video_status") == "error":
            raise InstagramError(f"facebook reel {vid} upload failed: {st}")
        if waited >= POLL_MAX_S:
            raise InstagramError(f"facebook reel {vid} still uploading after {waited}s")
        sleep(POLL_S)
        waited += POLL_S
    done = fb_post(
        {
            "upload_phase": "finish",
            "video_id": vid,
            "video_state": "PUBLISHED",
            "description": description,
        }
    )
    logger.info("facebook: published reel %s", vid)
    return {
        "video_id": vid,
        "post_id": done.get("post_id"),
        "permalink": f"https://www.facebook.com/reel/{vid}",
    }


def _with_product_links(caption: str, product_ids: list[str]) -> str:
    """Facebook stand-in for product tags: append "name: url" for each product."""
    lines = []
    for pid in product_ids:
        info = get(f"/{pid}", {"fields": "name,url"})
        if info.get("url"):
            lines.append(f"{info.get('name') or pid}: {info['url']}")
    if not lines:
        return caption
    return (caption + "\n\n" if caption else "") + "\n".join(lines)


def _facebook_or_error(video_url: str, description: str, sleep=time.sleep) -> dict:
    try:
        return publish_facebook_reel(video_url, description, sleep=sleep)
    except InstagramError as e:
        logger.warning("facebook: reel cross-post failed: %s", e)
        return {"error": str(e)}


# -- console script ------------------------------------------------------------------------


def _plan_from_args(args) -> dict:
    caption = args.caption or ""
    if args.caption_file:
        caption = Path(args.caption_file).read_text(encoding="utf-8").strip()
    collaborators = [] if args.no_collaborators else default_collaborators()
    for h in args.collaborator or []:
        h = h.strip().lstrip("@")
        if h and h not in collaborators:
            collaborators.append(h)
    plan = {
        "kind": args.cmd.replace("publish-", ""),
        "caption": caption,
        "collaborators": collaborators,
        "products": list(args.product or []),
        "location_id": args.location_id,
    }
    if plan["kind"] == "reel":
        plan.update(
            video_file=args.video_file,
            video_url=args.video_url,
            cover_url=args.cover_url,
            thumb_offset_ms=args.thumb_offset_ms,
            share_to_feed=not args.reels_tab_only,
            facebook=not args.no_facebook,
        )
    elif plan["kind"] == "image":
        plan["image_url"] = args.image_url
    else:
        plan["items"] = list(args.item or [])
    return plan


def _print(obj) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=False))


def cli_main(argv: list[str] | None = None) -> None:
    """Console script ``truesight-dao-instagram`` (see the module docstring)."""
    import argparse
    import sys

    ap = argparse.ArgumentParser(
        prog="truesight-dao-instagram",
        description="Instagram (@agroverse.shop) stats and publishing (KAN-361).",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("get", help="read-only Graph API GET")
    g.add_argument("path", help="e.g. /{ig_user_id}/media ({ig_user_id} is filled in)")
    g.add_argument("params", nargs="*", help="key=value")
    m = sub.add_parser("media", help="recent posts with their stats")
    m.add_argument("--limit", type=int, default=10)
    m.add_argument("--no-insights", action="store_true")
    p = sub.add_parser("products", help="shop catalog products (ids for product tags)")
    p.add_argument("--query", default="")
    sub.add_parser("quota", help="API posts used in the last 24 h")

    for kind in ("reel", "image", "carousel"):
        sp = sub.add_parser(f"publish-{kind}", help=f"publish a {kind} (dry run unless --confirm)")
        cap = sp.add_mutually_exclusive_group()
        cap.add_argument("--caption", help="caption text (hashtags included)")
        cap.add_argument("--caption-file", help="read the caption from a UTF-8 file")
        sp.add_argument("--collaborator", action="append", help="extra handle (repeatable)")
        sp.add_argument(
            "--no-collaborators", action="store_true", help="skip the default collaborator(s)"
        )
        sp.add_argument("--product", action="append", help="catalog product_id to tag")
        sp.add_argument("--location-id", help="Facebook Page id of a place")
        sp.add_argument("--confirm", action="store_true", help="really publish (outward-facing)")
        if kind == "reel":
            src = sp.add_mutually_exclusive_group(required=True)
            src.add_argument("--video-file", help="local MP4 (H.264/AAC, 9:16, <=15 min)")
            src.add_argument("--video-url", help="public https URL of the MP4")
            sp.add_argument("--cover-url", help="public https URL of a cover image")
            sp.add_argument("--thumb-offset-ms", type=int, help="cover frame, ms into the video")
            sp.add_argument(
                "--reels-tab-only", action="store_true", help="do not also show it in the feed"
            )
            sp.add_argument(
                "--no-facebook",
                action="store_true",
                help="do not also post it to the Agroverse Facebook Page",
            )
        elif kind == "image":
            sp.add_argument("--image-url", required=True, help="public https URL of a JPEG")
        else:
            sp.add_argument(
                "--item", action="append", required=True, help="public URL of an image/MP4"
            )

    args = ap.parse_args(argv)
    try:
        if args.cmd == "get":
            path = args.path.replace("{ig_user_id}", ig_user_id())
            if ".." in path or "?" in path:
                ap.error("put query parameters after the path as key=value")
            params = {}
            for kv in args.params:
                k, sep, v = kv.partition("=")
                if not sep or not k:
                    ap.error(f"bad parameter {kv!r}: use key=value")
                params[k] = v
            _print(get(path, params))
        elif args.cmd == "media":
            rows = []
            for media in list_media(limit=args.limit):
                row = {
                    k: media.get(k)
                    for k in ("timestamp", "media_product_type", "media_type", "permalink", "id")
                }
                row["caption"] = (media.get("caption") or "").split("\n", 1)[0][:80]
                if not args.no_insights:
                    try:
                        row["insights"] = media_insights(media)
                    except InstagramError as e:
                        row["insights_error"] = str(e)
                rows.append(row)
            _print(rows)
        elif args.cmd == "products":
            _print(
                [
                    {
                        k: p.get(k)
                        for k in ("product_id", "retailer_id", "product_name", "review_status")
                    }
                    for p in catalog_products(args.query)
                ]
            )
        elif args.cmd == "quota":
            _print(publishing_quota())
        else:
            plan = _plan_from_args(args)
            errors = validate_plan(plan) + check_products(plan["products"])
            shown = dict(plan, caption_preview=(plan["caption"] or "")[:300])
            shown.pop("caption", None)
            if errors:
                _print({"ok": False, "errors": errors, "plan": shown})
                raise SystemExit(2)
            if not args.confirm:
                _print({"dry_run": True, "plan": shown, "quota": publishing_quota()})
                print("Nothing was posted. Re-run with --confirm to publish.", file=sys.stderr)
                return
            result = publish(plan)
            _print({"published": result})
            fb_error = (result.get("facebook") or {}).get("error")
            if fb_error:
                print(f"warning: Instagram posted, Facebook failed: {fb_error}", file=sys.stderr)
    except InstagramError as e:
        print(f"error: {e}", file=sys.stderr)
        raise SystemExit(1) from None
