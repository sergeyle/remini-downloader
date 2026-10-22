import datetime as dt

import httpx
import pytest
import respx
from fakes import client, digital_content, mock_pages, news_feed, page_nums, post

from remini_dl.client import API_URL
from remini_dl.config import Config
from remini_dl.feeds import Feed
from remini_dl.store import Store
from remini_dl.sync import sync_all, sync_feed

FRAME = Feed("frame", 5000, "Room", (100,))
CFG = Config(since=dt.date(2026, 8, 1), lookback_days=14)


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "db.sqlite")
    yield s
    s.close()


def daily_pages(newest: dt.date, days: int) -> list[dict]:
    """One post per page, one page per day, newest first, each with one photo."""
    pages = []
    for i in range(days):
        day = newest - dt.timedelta(days=i)
        pid = day.toordinal() - 739000  # stable per day
        pages.append(
            news_feed(
                [post(pid, f"{day} 18:00:00", media=[f"m{pid}"])], [digital_content(f"m{pid}")]
            )
        )
    return pages


def run(store, feed=FRAME, cfg=CFG, **kw):
    with store.transaction():
        return sync_feed(client(), store, feed, cfg, **kw)


def test_first_run_walks_to_since_and_skips_older_posts(store):
    # Sep 30 back to Jul 23: pages before Aug 1 are not recorded; walk stops after the first one
    route = mock_pages(daily_pages(dt.date(2026, 9, 30), 70))
    r = run(store)
    assert r.posts_seen == r.new_posts == r.new_media == 61  # Aug 1 … Sep 30
    assert page_nums(route)[-1] == 62  # Jul 31 page seen, then stop
    assert store.feed_watermark(FRAME.key) == dt.datetime(2026, 9, 30, 18, tzinfo=dt.UTC)


def test_incremental_run_stops_after_lookback(store):
    mock_pages(daily_pages(dt.date(2026, 9, 30), 70))
    run(store)

    # two new days arrive on top
    route = mock_pages(daily_pages(dt.date(2026, 10, 2), 72))
    r = run(store)
    assert r.new_posts == 2
    # watermark Sep 30 18:00 → cutoff Sep 16 18:00 (not strictly before it); Sep 15 is the first
    # page entirely before the cutoff (pages: Oct 2, Oct 1, Sep 30 … Sep 15 = 18 pages)
    assert page_nums(route) == list(range(1, 19))
    assert store.feed_watermark(FRAME.key) == dt.datetime(2026, 10, 2, 18, tzinfo=dt.UTC)


def test_incremental_continues_when_boundary_page_has_unknown_post(store):
    mock_pages(daily_pages(dt.date(2026, 9, 30), 70))
    run(store)
    # The run would stop on the Sep 15 page (first page entirely before the Sep 16 cutoff).
    # Make that post unknown, as if it had just been published with its old timestamp.
    pid = dt.date(2026, 9, 15).toordinal() - 739000
    for table in ("media", "post_feeds", "post_entities", "posts"):
        store.db.execute(f"DELETE FROM {table} WHERE post_id=?", (pid,))

    route = mock_pages(daily_pages(dt.date(2026, 9, 30), 70))
    r = run(store)
    assert r.new_posts == 1
    assert page_nums(route) == list(range(1, 18))  # one page further: Sep 14 is known + old


def test_full_ignores_watermark(store):
    mock_pages(daily_pages(dt.date(2026, 9, 30), 70))
    run(store)
    route = mock_pages(daily_pages(dt.date(2026, 9, 30), 70))
    r = run(store, full=True)
    assert r.new_posts == 0 and r.posts_seen == 61
    assert page_nums(route)[-1] == 62


def test_sync_all_isolates_failing_feed(store):
    good = daily_pages(dt.date(2026, 9, 30), 3)

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.content.decode()
        if "reanalysis" in body:
            return httpx.Response(200, json={"success": True, "user": {"id": 1, "rsId": "r"}})
        if "entityIdCollection%5D%5B%5D=6000" in body:
            return httpx.Response(200, json={"success": False, "QerrorMessage": "boom"})
        n = int(body.split("pageNum%5D=")[1].split("&")[0])
        feed = good[n - 1] if n <= len(good) else news_feed([])
        return httpx.Response(200, json={"success": True, "newsFeed": feed})

    respx.post(API_URL).mock(side_effect=handler)
    feeds = [Feed("frame", 6000, "Broken", (100,)), FRAME]
    results = sync_all(client(), store, feeds, CFG)
    assert results[0].error and "boom" in results[0].error
    assert results[1].error is None and results[1].new_posts == 3
    assert store.feed_watermark("frame-6000") is None  # rolled back
