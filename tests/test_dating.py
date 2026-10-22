import datetime as dt
from zoneinfo import ZoneInfo

from remini_dl.dating import resolve

LA = ZoneInfo("America/Los_Angeles")
UTC = dt.UTC


def utc(*args):
    return dt.datetime(*args, tzinfo=UTC)


def test_posted_same_day_uses_post_time():
    # 2026-10-08 00:23 UTC = Oct 7 17:23 PDT, event Oct 7
    r = resolve(
        first_time_created=utc(2026, 10, 8, 0, 23), first_event_date=dt.date(2026, 10, 7), tz=LA
    )
    assert (r.source, r.when.isoformat()) == ("posted", "2026-10-07T17:23:00-07:00")


def test_posted_later_uses_event_noon_plus_album_offset():
    # Oct 14 PE album first seen as created Oct 16, photos uploaded a few seconds apart
    album_start = utc(2026, 10, 16, 21, 33, 15)
    r = resolve(
        first_time_created=utc(2026, 10, 16, 21, 33, 27),
        first_event_date=dt.date(2026, 10, 14),
        tz=LA,
        album_first_time_created=album_start,
    )
    assert (r.source, r.when.isoformat()) == ("event", "2026-10-14T12:00:12-07:00")


def test_album_offset_capped_and_position_added():
    r = resolve(
        first_time_created=utc(2026, 10, 20, 0, 0),
        first_event_date=dt.date(2026, 10, 1),
        tz=LA,
        position=2,
        album_first_time_created=utc(2026, 10, 16, 0, 0),  # days earlier: capped at 1 h
    )
    assert r.when.isoformat() == "2026-10-01T13:00:02-07:00"


def test_video_container_time_wins_when_plausible():
    r = resolve(
        first_time_created=utc(2026, 9, 24, 18, 0),
        first_event_date=dt.date(2026, 9, 9),
        tz=LA,
        container_time=utc(2026, 9, 9, 22, 41, 43),
    )
    assert (r.source, r.when.isoformat()) == ("container", "2026-09-09T15:41:43-07:00")


def test_implausible_container_time_ignored():
    r = resolve(
        first_time_created=utc(2026, 9, 24, 18, 0),
        first_event_date=dt.date(2026, 9, 9),
        tz=LA,
        container_time=utc(2024, 1, 1),  # e.g. a camera with a wrong clock
    )
    assert r.source == "event"


def test_no_event_date_falls_back_to_post_time():
    r = resolve(first_time_created=utc(2026, 9, 1, 19, 0), first_event_date=None, tz=LA)
    assert (r.source, r.when.isoformat()) == ("posted", "2026-09-01T12:00:00-07:00")


def test_winter_offset():
    r = resolve(
        first_time_created=utc(2026, 12, 1, 20, 0), first_event_date=dt.date(2026, 12, 1), tz=LA
    )
    assert r.when.isoformat() == "2026-12-01T12:00:00-08:00"
