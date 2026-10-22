import datetime as dt

from fakes import (
    ADULT_ENTITY,
    CHILD_ENTITY,
    FRAME_ENTITY,
    PROFILE,
    digital_content,
    news_feed,
    post,
)

from remini_dl.models import Media, html_to_text, parse_feed, parse_profile


def test_parse_feed_normalizes_quirks():
    feed = news_feed(
        [
            post(2, "2026-09-02 10:00:00", media=["m2", "missing"], draft="1", creator=700),
            post(1, "2026-09-01 10:00:00", media=[], draft=None, group=None, entities=[]),
            post(3, "2026-09-03 10:00:00", media=["m3"], event="2026-08-30"),
        ],
        [digital_content("m2"), digital_content("m3", "video", "mp4")],
        [FRAME_ENTITY, CHILD_ENTITY, ADULT_ENTITY],
    )
    page = parse_feed(feed)

    assert [p.id for p in page.posts] == [3, 2, 1]  # newest first, regardless of key order
    p3, p2, p1 = page.posts
    assert p3.time_created == dt.datetime(2026, 9, 3, 10, tzinfo=dt.UTC)
    assert p3.event_date == dt.date(2026, 8, 30)
    assert p3.media == [Media("m3", "video", digital_content("m3", "video", "mp4")["url"])]
    assert p3.media[0].ext == "mp4"
    assert p2.is_draft and not p1.is_draft and not p3.is_draft
    assert [m.id for m in p2.media] == ["m2"]  # unresolvable media ids are dropped
    assert p2.creator_id == 700 and p3.creator_id == 700  # int or str in the payload
    assert p1.group_id is None and p1.entity_ids == [] and p1.media == []
    assert page.entities[5000].name == "4's Room"
    assert page.entities[100].name == "Ann Doe"
    assert page.entities[700].name == "Teacher T"


def test_parse_empty_feed():
    assert parse_feed({"posts": [], "digitalContent": [], "entities": []}).posts == []
    assert parse_feed({}).posts == []


def test_html_to_text():
    assert html_to_text(
        "<body><p></p>Dear families,<br>We &amp; the kids&nbsp; played.</body>\n"
    ) == ("Dear families,\nWe & the kids played.")
    assert html_to_text("<p>One</p><p></p><p></p><p>Two</p>") == "One\n\nTwo"
    assert html_to_text("") == ""


def test_parse_profile():
    children = {c.id: c for c in parse_profile(PROFILE)}
    assert children[100].name == "Ann Doe"
    assert children[100].tz == "America/Los_Angeles"
    assert children[101].tz is None
    assert {f.name for f in children[100].frames} == {"4's Room", "Family Engagement"}
