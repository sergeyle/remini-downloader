"""Phase 0 probe: answer the open API questions from remini-api-findings.md.

Uses the saved token (`remini-dl login`). Paced politely: one API call every ~2 s, one download at a
time. Writes raw responses, sample media and a report to probe-out/ (gitignored: personal data).

    python scripts/probe.py --frame ID      # everything
    python scripts/probe.py frames paging --frame ID   # selected steps (IDs: remini-dl discover)
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import random
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

import httpx

from remini_dl.auth import load_credentials
from remini_dl.client import USER_AGENT, Client, as_dict

OUT = Path("probe-out")
CLASS_FRAME_ID: int | None = None  # --frame: a busy classroom feed, for the paging step
STEPS = ("profile", "frames", "paging", "multi", "cdn", "videos")
MAX_PAGES = 8
MAX_VIDEOS = 10


def save(name: str, data: Any) -> None:
    path = OUT / "raw" / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1))


def feed_stats(feed: dict[str, Any]) -> dict[str, Any]:
    posts = as_dict(feed.get("posts"))
    dc = as_dict(feed.get("digitalContent"))
    times = sorted(p["timeCreation"] for p in posts.values() if p.get("timeCreation"))
    events = sorted(p["eventDate"] for p in posts.values() if p.get("eventDate"))
    media_ids = {m for p in posts.values() for m in as_dict(p.get("digitalContents"))}
    return {
        "posts": len(posts),
        "post_ids": sorted(posts, key=int),
        "groups": len({p.get("groupId") for p in posts.values()}),
        "time_creation": [times[0], times[-1]] if times else None,
        "event_date": [events[0], events[-1]] if events else None,
        "media": len(media_ids),
        "media_types": dict(Counter(dc[m]["type"] for m in media_ids if m in dc)),
        "post_types": dict(Counter(p.get("type") for p in posts.values())),
        "duplicated": dict(Counter(p.get("duplicatedPost") for p in posts.values())),
    }


def compact(stats: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in stats.items() if k != "post_ids"}


class Probe:
    def __init__(self, client: Client) -> None:
        self.client = client
        self.report: dict[str, Any] = {}
        self.feeds: dict[str, dict[str, Any]] = {}  # name -> raw newsFeed, for media sampling

    # --- steps --------------------------------------------------------------------------------

    def profile(self) -> None:
        profile = self.client.adult_profile(dt.date.today().isoformat())
        save("profile", profile)
        children, frames = {}, {}
        for child in as_dict(profile.get("myChildren")).values():
            children[child["id"]] = f"{child.get('firstName')} {child.get('lastName')}"
            for f in as_dict(child.get("frames")).values():
                frames.setdefault(f["frameId"], {"name": f.get("frameName"), "children": []})
                frames[f["frameId"]]["children"].append(child["id"])
        self.report["children"] = children
        self.report["frames"] = frames
        print(f"profile: {len(children)} children, {len(frames)} frames")

    def frames(self) -> None:
        """Page 1 of every personal and classroom feed: which ones have content?"""
        self._need("profile")
        out = {}
        for child_id, name in self.report["children"].items():
            feed = self.client.news_feed([child_id], is_frame=False)
            self.feeds[f"child-{child_id}"] = feed
            save(f"feed-child-{child_id}-p1", feed)
            out[f"child {child_id} ({name})"] = compact(feed_stats(feed))
            print(f"  child {child_id}: {out[f'child {child_id} ({name})']['posts']} posts")
        for frame_id, info in self.report["frames"].items():
            feed = self.client.news_feed([frame_id], is_frame=True)
            self.feeds[f"frame-{frame_id}"] = feed
            save(f"feed-frame-{frame_id}-p1", feed)
            key = f"frame {frame_id} ({info['name']})"
            out[key] = compact(feed_stats(feed))
            print(f"  {key}: {out[key]['posts']} posts, {out[key]['media']} media")
        self.report["feeds_page1"] = out

    def paging(self) -> None:
        """Class feed: what do pages 2+ return, and what does numberOfPosts mean?"""
        out = {}
        for per_page in (20, 60):
            pages, seen = [], set()
            for page in range(1, MAX_PAGES + 1):
                feed = self.client.news_feed(
                    [CLASS_FRAME_ID], is_frame=True, page=page, posts_per_page=per_page
                )
                save(f"paging-{per_page}-p{page}", feed)
                s = feed_stats(feed)
                ids = set(s.pop("post_ids"))
                s["overlap_with_previous_pages"] = len(ids & seen)
                seen |= ids
                pages.append(s)
                print(
                    f"  numberOfPosts={per_page} page {page}: {s['posts']} posts, "
                    f"{s['groups']} groups, {s['time_creation']}, "
                    f"overlap {s['overlap_with_previous_pages']}"
                )
                if not ids or s["overlap_with_previous_pages"] == len(ids):
                    break  # empty, or the API keeps returning the same posts
            out[f"numberOfPosts={per_page}"] = {"pages": pages, "distinct_posts": len(seen)}
        self.report["class_paging"] = out

    def multi(self) -> None:
        """Does entityIdCollection[] accept several IDs at once?"""
        self._need("profile")
        kids = list(self.report["children"])
        singles: set[str] = set()
        for k in kids:
            feed = self.feeds.get(f"child-{k}") or self.client.news_feed([k], is_frame=False)
            singles |= set(as_dict(feed.get("posts")))
        combined = self.client.news_feed(kids, is_frame=False)
        save("multi-children", combined)
        ids = set(as_dict(combined.get("posts")))
        self.report["multi_entity"] = {
            "union_of_single_calls": len(singles),
            "combined_call": len(ids),
            "in_both": len(ids & singles),
            "only_in_combined": len(ids - singles),
        }
        print(f"  multi: {self.report['multi_entity']}")

    def cdn(self) -> None:
        """Can media be fetched outside a browser (no cookies, no referer)? Range support?"""
        self._need_feeds()
        by_type: dict[str, list[dict[str, Any]]] = {}
        for feed in self.feeds.values():
            for m in as_dict(feed.get("digitalContent")).values():
                by_type.setdefault(m.get("type"), []).append(m)
        out = {}
        samples = OUT / "samples"
        samples.mkdir(parents=True, exist_ok=True)
        with httpx.Client(
            headers={"User-Agent": USER_AGENT}, timeout=60, follow_redirects=True
        ) as h:
            for mtype, items in by_type.items():
                picks = random.sample(items, min(3, len(items)))
                results = []
                for m in picks:
                    url = m["url"]
                    entry: dict[str, Any] = {"url": url}
                    if mtype == "video":
                        r = h.get(url, headers={"Range": "bytes=0-1023"})
                        entry["range_status"] = r.status_code
                        entry["content_range"] = r.headers.get("content-range")
                        time.sleep(1.5)
                    r = h.get(url)
                    entry |= {
                        "status": r.status_code,
                        "type": r.headers.get("content-type"),
                        "bytes": len(r.content),
                    }
                    if r.status_code == 200:
                        (samples / url.rsplit("/", 1)[-1]).write_bytes(r.content)
                    results.append(entry)
                    print(f"  {mtype}: {entry['status']} {entry['type']} {entry['bytes']} B")
                    time.sleep(1.5)
                out[mtype] = results
        self.report["cdn"] = out

    def videos(self) -> None:
        """Is the MP4 container creation time the capture time? Compare to post dates."""
        self._need_feeds()
        candidates = []
        for feed in self.feeds.values():
            dc = as_dict(feed.get("digitalContent"))
            for p in as_dict(feed.get("posts")).values():
                for mid in as_dict(p.get("digitalContents")):
                    if dc.get(mid, {}).get("type") == "video":
                        candidates.append((dc[mid]["url"], p))
        unique = list({url: (url, p) for url, p in candidates}.values())
        picks = random.sample(unique, min(MAX_VIDEOS, len(unique)))
        vdir = OUT / "samples" / "videos"
        vdir.mkdir(parents=True, exist_ok=True)
        rows = []
        with httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=120) as h:
            for url, post in picks:
                path = vdir / url.rsplit("/", 1)[-1]
                if not path.exists():
                    for attempt in range(4):  # CDN returns intermittent 503s for videos
                        r = h.get(url)
                        if r.status_code == 200:
                            path.write_bytes(r.content)
                            break
                        time.sleep(3 * 2**attempt)
                    time.sleep(1.5)
                if not path.exists():
                    rows.append({"url": url, "error": "download failed"})
                    continue
                meta = exif(path)
                rows.append(
                    {
                        "post": post["postID"],
                        "eventDate": post.get("eventDate"),
                        "timeCreation_utc": post.get("timeCreation"),
                        "container_create_utc": meta.get("CreateDate"),
                        "duration": meta.get("Duration"),
                    }
                )
                print(
                    f"  video: event {rows[-1]['eventDate']} posted {rows[-1]['timeCreation_utc']} "
                    f"container {rows[-1]['container_create_utc']}"
                )
        self.report["video_dates"] = rows

    # --- helpers ------------------------------------------------------------------------------

    def _need(self, step: str) -> None:
        if step == "profile" and "children" not in self.report:
            self.profile()

    def _need_feeds(self) -> None:
        if not self.feeds:
            for raw in sorted((OUT / "raw").glob("feed-*-p1.json")):
                self.feeds[raw.stem] = json.loads(raw.read_text())
        if not self.feeds:
            self.frames()


def exif(path: Path) -> dict[str, Any]:
    # QuickTime times are stored in UTC; print them unconverted.
    out = subprocess.run(
        ["exiftool", "-j", "-n", "-QuickTime:CreateDate", "-QuickTime:Duration", str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    try:
        return json.loads(out.stdout)[0]
    except (ValueError, IndexError):
        return {}


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("steps", nargs="*", choices=STEPS, help="default: all")
    parser.add_argument("--frame", type=int, help="busy classroom frame ID (needed for paging)")
    args = parser.parse_args()
    global CLASS_FRAME_ID
    CLASS_FRAME_ID = args.frame
    if "paging" in (args.steps or STEPS) and CLASS_FRAME_ID is None:
        parser.error("the paging step needs --frame ID (see `remini-dl discover`)")

    OUT.mkdir(exist_ok=True)
    report_path = OUT / "report.json"
    with Client(load_credentials()) as client:
        session = client.login_with_token()
        print(f"logged in as user {session.user_id}")
        probe = Probe(client)
        if report_path.exists():
            probe.report = json.loads(report_path.read_text())
        for step in args.steps or STEPS:
            print(f"== {step}")
            getattr(probe, step)()
            report_path.write_text(
                json.dumps(probe.report, ensure_ascii=False, indent=1, default=str)
            )
    print(f"report: {report_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
