"""Walk feeds and record posts/media in the store. Downloading happens separately."""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import asdict, dataclass

from remini_dl.client import AuthError, Client, SessionExpired
from remini_dl.config import Config
from remini_dl.feeds import Feed, local_date, walk_feed
from remini_dl.models import FeedPage
from remini_dl.store import Store

log = logging.getLogger(__name__)


@dataclass
class FeedResult:
    feed: str
    pages: int = 0
    posts_seen: int = 0
    new_posts: int = 0
    changed_posts: int = 0
    new_media: int = 0
    error: str | None = None


def sync_feed(
    client: Client,
    store: Store,
    feed: Feed,
    config: Config,
    *,
    full: bool = False,
    since: dt.date | None = None,
) -> FeedResult:
    """Walk one feed and record what it contains. Caller owns the transaction."""
    since = since or config.since
    result = FeedResult(feed.key)
    store.upsert_feed(feed)

    watermark = None if full else store.feed_watermark(feed.key)
    cutoff = watermark - dt.timedelta(days=config.lookback_days) if watermark else None
    page_all_known = False

    def stop(page: FeedPage) -> bool:
        # Evaluated after the page was processed below; page_all_known was computed before upsert.
        return (
            cutoff is not None
            and page_all_known
            and all(p.time_created < cutoff for p in page.posts)
        )

    newest: dt.datetime | None = None
    for page in walk_feed(client, feed, config, since=since, stop=stop):
        result.pages += 1
        ids = [p.id for p in page.posts]
        page_all_known = store.known_post_ids(ids) == set(ids)
        for post in page.posts:
            if local_date(post.time_created, config.tz) < since:
                continue
            result.posts_seen += 1
            newest = max(newest, post.time_created) if newest else post.time_created
            r = store.upsert_post(post, feed, page.entities)
            result.new_posts += r.new_post
            result.changed_posts += r.changed_post
            result.new_media += r.new_media
    store.finish_feed(feed.key, newest)
    return result


def sync_all(
    client: Client,
    store: Store,
    feeds: list[Feed],
    config: Config,
    *,
    full: bool = False,
    since: dt.date | None = None,
) -> list[FeedResult]:
    """Sync each feed in its own transaction. A failing feed is rolled back, logged and
    skipped; auth failures abort the run."""
    results = []
    for feed in feeds:
        try:
            with store.transaction():
                result = sync_feed(client, store, feed, config, full=full, since=since)
        except (AuthError, SessionExpired):
            raise
        except Exception as e:  # noqa: BLE001 — one bad feed must not stop the others
            log.exception("%s: sync failed", feed.key)
            result = FeedResult(feed.key, error=f"{type(e).__name__}: {e}")
        log.info("%s: %s", feed.key, asdict(result))
        results.append(result)
    return results
