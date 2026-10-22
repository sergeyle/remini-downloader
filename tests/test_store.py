import datetime as dt

import pytest
from fakes import ADULT_ENTITY, CHILD_ENTITY, digital_content, news_feed, post

from remini_dl.feeds import Feed
from remini_dl.models import parse_feed
from remini_dl.store import Store

FRAME = Feed("frame", 5000, "Room", (100,))
CHILD = Feed("child", 100, "Ann", (100,))
NOW = dt.datetime(2026, 10, 21, 12, tzinfo=dt.UTC)


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "db.sqlite")
    yield s
    s.close()


def page(*posts, media=(), entities=(ADULT_ENTITY, CHILD_ENTITY)):
    return parse_feed(news_feed(list(posts), list(media), list(entities)))


def upsert_all(store, feed, pg):
    return [store.upsert_post(p, feed, pg.entities) for p in pg.posts]


def queue(store, *, include_datafiles=True, grace_days=14):
    return store.download_queue(
        draft_cutoff=NOW - dt.timedelta(days=grace_days),
        include_datafiles=include_datafiles,
        max_attempts=5,
    )


def test_upsert_new_unchanged_changed(store):
    media = [digital_content("a"), digital_content("b")]
    pg = page(post(1, "2026-10-01 10:00:00", media=["a", "b"], entities=[100]), media=media)
    with store.transaction():
        store.upsert_feed(FRAME)
        (r,) = upsert_all(store, FRAME, pg)
    assert (r.new_post, r.changed_post, r.new_media) == (True, False, 2)

    with store.transaction():
        (r,) = upsert_all(store, FRAME, pg)
    assert (r.new_post, r.changed_post, r.new_media) == (False, False, 0)

    # teacher edits the text and adds a photo
    pg2 = page(
        post(1, "2026-10-01 10:00:00", media=["a", "b", "c"], text="<p>edited</p>", entities=[100]),
        media=[*media, digital_content("c")],
    )
    with store.transaction():
        (r,) = upsert_all(store, FRAME, pg2)
    assert (r.new_post, r.changed_post, r.new_media) == (False, True, 1)

    row = store.db.execute("SELECT text_plain, creator_name FROM posts").fetchone()
    assert tuple(row) == ("edited", "Teacher T")
    tagged = store.db.execute("SELECT entity_id, entity_type, name FROM post_entities").fetchall()
    assert [tuple(t) for t in tagged] == [(100, "child", "Ann Doe")]


def test_media_keeps_first_feed_and_post_links_both(store):
    pg = page(post(1, "2026-10-01 10:00:00", media=["a"]), media=[digital_content("a")])
    with store.transaction():
        store.upsert_feed(FRAME)
        store.upsert_feed(CHILD)
        upsert_all(store, FRAME, pg)
        upsert_all(store, CHILD, pg)
    assert store.db.execute("SELECT feed_key FROM media").fetchone()[0] == "frame-5000"
    feeds = store.db.execute("SELECT feed_key FROM post_feeds ORDER BY feed_key").fetchall()
    assert [f[0] for f in feeds] == ["child-100", "frame-5000"]


def test_queue_holds_young_drafts_and_respects_datafiles(store):
    pg = page(
        post(1, "2026-10-01 10:00:00", media=["old-draft"], draft="1"),
        post(2, "2026-10-15 10:00:00", media=["young-draft"], draft="1"),
        post(3, "2026-10-16 10:00:00", media=["published", "doc"]),
        media=[
            digital_content("old-draft"),
            digital_content("young-draft"),
            digital_content("published"),
            digital_content("doc", "datafile", "pdf"),
        ],
    )
    with store.transaction():
        store.upsert_feed(FRAME)
        upsert_all(store, FRAME, pg)

    assert [r["media_id"] for r in queue(store)] == ["old-draft", "published", "doc"]
    assert [r["media_id"] for r in queue(store, include_datafiles=False)] == [
        "old-draft",
        "published",
    ]
    assert store.held_drafts(draft_cutoff=NOW - dt.timedelta(days=14)) == 1

    # once published, the young draft is released immediately
    with store.transaction():
        upsert_all(
            store,
            FRAME,
            page(
                post(2, "2026-10-15 10:00:00", media=["young-draft"], draft="0"),
                media=[digital_content("young-draft")],
            ),
        )
    assert "young-draft" in [r["media_id"] for r in queue(store)]


def test_downloaded_or_exhausted_media_not_queued(store):
    pg = page(
        post(1, "2026-10-01 10:00:00", media=["a", "b", "c"]),
        media=[digital_content(x) for x in "abc"],
    )
    with store.transaction():
        store.upsert_feed(FRAME)
        upsert_all(store, FRAME, pg)
        store.db.execute("UPDATE media SET status='downloaded' WHERE media_id='a'")
        store.db.execute("UPDATE media SET attempts=5 WHERE media_id='b'")
    assert [r["media_id"] for r in queue(store)] == ["c"]


def test_watermark_never_moves_backwards(store):
    with store.transaction():
        store.upsert_feed(FRAME)
        store.finish_feed(FRAME.key, dt.datetime(2026, 10, 10, tzinfo=dt.UTC))
        store.finish_feed(FRAME.key, dt.datetime(2026, 10, 1, tzinfo=dt.UTC))
        store.finish_feed(FRAME.key, None)
    assert store.feed_watermark(FRAME.key) == dt.datetime(2026, 10, 10, tzinfo=dt.UTC)


def test_nested_rollback(store):
    with store.transaction(rollback=True):
        with store.transaction():
            store.upsert_feed(FRAME)
        assert store.db.execute("SELECT count(*) FROM feeds").fetchone()[0] == 1
    assert store.db.execute("SELECT count(*) FROM feeds").fetchone()[0] == 0


def test_inner_failure_rolls_back_only_inner(store):
    with store.transaction():
        store.upsert_feed(FRAME)
        with pytest.raises(RuntimeError), store.transaction():
            store.upsert_feed(CHILD)
            raise RuntimeError
    keys = [r[0] for r in store.db.execute("SELECT key FROM feeds")]
    assert keys == ["frame-5000"]


def test_first_seen_dates_survive_publish_and_drive_draft_clock(store):
    # Observed live: a draft's timeCreation moved; publishing rewrote timeCreation and eventDate.
    draft = page(
        post(1, "2026-10-01 10:00:00", media=["a"], draft="1", event="2026-09-30"),
        media=[digital_content("a")],
    )
    edited = page(
        post(1, "2026-10-20 10:00:00", media=["a"], draft="1", event="2026-09-30"),
        media=[digital_content("a")],
    )
    with store.transaction():
        store.upsert_feed(FRAME)
        upsert_all(store, FRAME, draft)
        upsert_all(store, FRAME, edited)
    # still due 14 days after it was first seen as created, despite the newer timestamp
    assert [r["media_id"] for r in queue(store)] == ["a"]

    published = page(
        post(1, "2026-10-21 09:00:00", media=["a"], draft="0", event="2026-10-21"),
        media=[digital_content("a")],
    )
    with store.transaction():
        (r,) = upsert_all(store, FRAME, published)
    assert r.changed_post
    row = store.db.execute(
        "SELECT time_created, event_date, first_time_created, first_event_date FROM posts"
    ).fetchone()
    assert tuple(row) == (
        "2026-10-21T09:00:00+00:00",
        "2026-10-21",
        "2026-10-01T10:00:00+00:00",
        "2026-09-30",
    )


def test_album_caption_shared_with_captionless_posts(store):
    pg = page(
        post(1, "2026-10-01 10:00:00", media=["a"], group=77, text="<p>Garden day</p>"),
        post(2, "2026-10-01 10:00:01", media=["b"], group=77, text=""),
        post(3, "2026-10-01 10:00:02", media=["c"], group=None, text=""),
        media=[digital_content(x) for x in "abc"],
    )
    with store.transaction():
        store.upsert_feed(FRAME)
        upsert_all(store, FRAME, pg)
    assert store.post_context(2, set())["caption"] == "Garden day"
    assert store.post_context(3, set())["caption"] == ""
