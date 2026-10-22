"""Which feeds to sync, and walking a feed page by page (newest first)."""

from __future__ import annotations

import datetime as dt
import logging
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Literal
from zoneinfo import ZoneInfo

from remini_dl.client import Client
from remini_dl.config import Config
from remini_dl.models import Child, FeedPage, parse_feed

log = logging.getLogger(__name__)

SUSPICIOUS_PAGE_POSTS = 200  # class responses silently truncate around ~260 posts


@dataclass(frozen=True)
class Feed:
    kind: Literal["child", "frame"]
    id: int
    name: str
    child_ids: tuple[int, ...]  # children the feed belongs to

    @property
    def key(self) -> str:
        return f"{self.kind}-{self.id}"


def select_feeds(children: list[Child], config: Config) -> list[Feed]:
    """Personal feeds of the selected children, then their frames (deduplicated)."""
    wanted = (
        children if config.children == "auto" else [c for c in children if c.id in config.children]
    )
    if config.children != "auto":
        unknown = set(config.children) - {c.id for c in children}
        if unknown:
            log.warning("configured children not on this account: %s", sorted(unknown))

    feeds = [Feed("child", c.id, c.name, (c.id,)) for c in wanted]

    frames: dict[int, tuple[str, list[int]]] = {}
    for child in wanted:
        for frame in child.frames:
            frames.setdefault(frame.id, (frame.name, []))[1].append(child.id)
    if config.frames != "auto":
        unknown = set(config.frames) - set(frames)
        if unknown:
            log.warning("configured frames not linked to selected children: %s", sorted(unknown))
        frames = {fid: v for fid, v in frames.items() if fid in config.frames}
    for fid, (name, child_ids) in frames.items():
        if fid not in config.exclude_frames:
            feeds.append(Feed("frame", fid, name, tuple(child_ids)))
    return feeds


def walk_feed(
    client: Client,
    feed: Feed,
    config: Config,
    *,
    since: dt.date | None = None,
    stop: Callable[[FeedPage], bool] | None = None,
) -> Iterator[FeedPage]:
    """Yield pages newest → oldest until the feed ends, a page lies entirely before `since`,
    `stop(page)` says so, or `max_pages` is reached. Pages are yielded unfiltered."""
    since = since or config.since
    page_size = config.class_page_size if feed.kind == "frame" else config.personal_page_size
    for page_num in range(1, config.max_pages + 1):
        raw = client.news_feed(
            [feed.id], is_frame=feed.kind == "frame", page=page_num, posts_per_page=page_size
        )
        page = parse_feed(raw)
        if not page.posts:
            return
        if feed.kind == "frame" and len(page.posts) > SUSPICIOUS_PAGE_POSTS:
            log.warning(
                "%s page %d returned %d posts; responses may be truncated — lower class_page_size",
                feed.key,
                page_num,
                len(page.posts),
            )
        yield page
        if all(local_date(p.time_created, config.tz) < since for p in page.posts):
            return
        if stop is not None and stop(page):
            return
    log.warning("%s: stopped at max_pages=%d before reaching %s", feed.key, config.max_pages, since)


def local_date(ts: dt.datetime, tz: ZoneInfo) -> dt.date:
    return ts.astimezone(tz).date()
