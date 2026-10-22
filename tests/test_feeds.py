import datetime as dt
from urllib.parse import parse_qs

import httpx
import respx
from fakes import PROFILE, news_feed, post

from remini_dl.client import API_URL, Client, Credentials
from remini_dl.config import Config
from remini_dl.feeds import Feed, select_feeds, walk_feed
from remini_dl.models import parse_profile

LOGIN_OK = {"success": True, "user": {"id": 1, "rsId": "r" * 64, "password": "a" * 40}}
CHILDREN = parse_profile(PROFILE)


def test_select_feeds_auto_dedupes_shared_frames():
    feeds = select_feeds(CHILDREN, Config())
    assert [f.key for f in feeds] == ["child-100", "child-101", "frame-5000", "frame-5001"]
    assert next(f for f in feeds if f.id == 5001).child_ids == (100, 101)


def test_select_feeds_explicit_and_excluded():
    cfg = Config(children=[101], frames="auto", exclude_frames=[5001])
    assert [f.key for f in select_feeds(CHILDREN, cfg)] == ["child-101"]
    cfg = Config(children="auto", frames=[5000])
    assert [f.key for f in select_feeds(CHILDREN, cfg)] == ["child-100", "child-101", "frame-5000"]


def mock_pages(pages: list[dict]) -> respx.Route:
    """Login, then serve `pages` by pageNum; anything past the end is empty."""

    def handler(request: httpx.Request) -> httpx.Response:
        form = parse_qs(request.content.decode())
        if form["functionName"] == ["reanalysis"]:
            return httpx.Response(200, json=LOGIN_OK)
        n = int(form["params[pageNum]"][0])
        feed = pages[n - 1] if n <= len(pages) else news_feed([])
        return httpx.Response(200, json={"success": True, "newsFeed": feed})

    return respx.post(API_URL).mock(side_effect=handler)


def page_nums(route: respx.Route) -> list[int]:
    nums = []
    for call in route.calls:
        form = parse_qs(call.request.content.decode())
        if "params[pageNum]" in form:
            nums.append(int(form["params[pageNum]"][0]))
    return nums


def client() -> Client:
    return Client(Credentials("e", "t"), api_delay=0, jitter=0)


FRAME = Feed("frame", 5000, "Room", (100,))
CFG = Config(since=dt.date(2026, 8, 1))


def test_walk_stops_at_empty_page():
    route = mock_pages(
        [news_feed([post(3, "2026-09-03 10:00:00")]), news_feed([post(2, "2026-09-02 10:00:00")])]
    )
    pages = list(walk_feed(client(), FRAME, CFG))
    assert [p.posts[0].id for p in pages] == [3, 2]
    assert page_nums(route) == [1, 2, 3]


def test_walk_stops_when_page_entirely_before_since():
    route = mock_pages(
        [
            news_feed([post(3, "2026-08-02 10:00:00"), post(2, "2026-07-30 10:00:00")]),
            news_feed([post(1, "2026-07-20 10:00:00")]),
            news_feed([post(0, "2026-07-01 10:00:00")]),
        ]
    )
    pages = list(walk_feed(client(), FRAME, CFG))
    assert len(pages) == 2  # page 2 is yielded (caller filters), then the walk stops
    assert page_nums(route) == [1, 2]


def test_since_uses_local_date():
    # 2026-08-01 03:00 UTC is still July 31 in Los Angeles
    mock_pages(
        [news_feed([post(1, "2026-08-01 03:00:00")]), news_feed([post(0, "2026-07-01 00:00:00")])]
    )
    assert len(list(walk_feed(client(), FRAME, CFG))) == 1


def test_walk_uses_page_size_per_feed_kind():
    route = mock_pages([news_feed([post(1, "2026-09-01 10:00:00")])])
    list(walk_feed(client(), FRAME, CFG))
    list(walk_feed(client(), Feed("child", 100, "Ann", (100,)), CFG))
    sizes = [
        parse_qs(c.request.content.decode()).get("params[numberOfPosts]", [None])[0]
        for c in route.calls
    ]
    assert [s for s in sizes if s] == ["3", "3", "60", "60"]


def test_walk_stop_callback_and_max_pages():
    pages = [news_feed([post(10 - i, f"2026-09-{20 - i:02d} 10:00:00")]) for i in range(6)]
    route = mock_pages(pages)
    assert len(list(walk_feed(client(), FRAME, CFG, stop=lambda p: p.posts[0].id == 8))) == 3
    assert page_nums(route) == [1, 2, 3]

    route = mock_pages(pages)
    assert len(list(walk_feed(client(), FRAME, CFG.model_copy(update={"max_pages": 2})))) == 2
