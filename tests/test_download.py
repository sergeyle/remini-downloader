import datetime as dt
import hashlib
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx
from fakes import CDN, digital_content, news_feed, post

from remini_dl.config import Config
from remini_dl.download import Downloader, PermanentError, run_downloads
from remini_dl.feeds import Feed
from remini_dl.layout import media_relpath, slugify
from remini_dl.models import parse_feed
from remini_dl.store import Store

LA = ZoneInfo("America/Los_Angeles")
LAYOUT = Config().layout
FRAME = Feed("frame", 5000, "Sunflower 2026/2027", (100,))


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr("remini_dl.download.time.sleep", lambda s: None)


@pytest.fixture
def cfg(tmp_path):
    (tmp_path / "out").mkdir()
    return Config(out_dir=tmp_path / "out", state_dir=tmp_path / "state", download_delay=0)


@pytest.fixture
def store(cfg):
    s = Store(cfg.db_path)
    yield s
    s.close()


def add_posts(store, *posts, media):
    pg = parse_feed(news_feed(list(posts), list(media)))
    with store.transaction():
        store.upsert_feed(FRAME)
        for p in pg.posts:
            store.upsert_post(p, FRAME, pg.entities)


def row(**kw):
    base = {
        "feed_key": "frame-5000",
        "group_id": 7000001,
        "post_id": 130000001,
        "position": 0,
        "media_id": "C1Z7x9o2H1_M8w6",
        "ext": "jpg",
        "first_event_date": "2026-10-14",
        "first_time_created": "2026-10-16T21:33:15+00:00",
    }
    return base | kw


def test_layout_default():
    path = media_relpath(row(), "Sunflower 2026/2027", LA, LAYOUT)
    assert (
        str(path) == "sunflower-2026-2027/2026/2026-10-14_7000001/2026-10-14_130000001_00_C1Z7x9.jpg"
    )


def test_layout_falls_back_to_local_creation_date_and_post_id():
    # 03:00 UTC on Aug 1 is still Jul 31 in LA
    r = row(first_event_date=None, first_time_created="2026-08-01T03:00:00+00:00", group_id=None)
    assert str(media_relpath(r, "x", LA, LAYOUT)).startswith("x/2026/2026-07-31_130000001/")


def test_layout_rejects_escaping_paths():
    with pytest.raises(ValueError):
        media_relpath(row(), "x", LA, "../{media_id}.{ext}")


def test_slugify():
    assert slugify("4's AFTERCARE 2026/2027") == "4-s-aftercare-2026-2027"
    assert slugify("Maxwell (Max) Doe") == "maxwell-max-doe"
    assert slugify("שלום") == "untitled"


def test_fetch_writes_atomically(tmp_path, cfg):
    respx.get(f"{CDN}/a.jpg").respond(
        200, content=b"jpegdata", headers={"content-type": "image/jpeg"}
    )
    dest = tmp_path / "x" / "a.jpg"
    got = Downloader(cfg).fetch(f"{CDN}/a.jpg", dest)
    assert dest.read_bytes() == b"jpegdata"
    assert got.sha256 == hashlib.sha256(b"jpegdata").hexdigest() and got.bytes == 8
    assert list(dest.parent.iterdir()) == [dest]  # no .part left behind


def test_fetch_retries_503_then_succeeds(tmp_path, cfg):
    route = respx.get(f"{CDN}/v.mp4").mock(
        side_effect=[httpx.Response(503), httpx.Response(503), httpx.Response(200, content=b"mp4")]
    )
    assert Downloader(cfg).fetch(f"{CDN}/v.mp4", tmp_path / "v.mp4").bytes == 3
    assert route.call_count == 3


def test_fetch_404_is_permanent(tmp_path, cfg):
    route = respx.get(f"{CDN}/gone.jpg").respond(404)
    with pytest.raises(PermanentError):
        Downloader(cfg).fetch(f"{CDN}/gone.jpg", tmp_path / "gone.jpg")
    assert route.call_count == 1
    assert not list(tmp_path.glob("gone*"))


def test_fetch_rejects_truncated_and_html(tmp_path, cfg):
    respx.get(f"{CDN}/t.jpg").respond(200, content=b"abc", headers={"content-length": "10"})
    with pytest.raises(Exception, match="truncated|incomplete|length"):
        Downloader(cfg).fetch(f"{CDN}/t.jpg", tmp_path / "t.jpg")
    respx.get(f"{CDN}/h.jpg").respond(200, html="<html>login</html>")
    with pytest.raises(ValueError, match="HTML"):
        Downloader(cfg).fetch(f"{CDN}/h.jpg", tmp_path / "h.jpg")
    assert [p.name for p in tmp_path.iterdir()] == ["out"]  # nothing written, no .part files


def test_run_downloads_records_success_and_failures(store, cfg):
    add_posts(
        store,
        post(1, "2026-10-01 10:00:00", media=["ok1", "gone", "flaky"], group=77),
        media=[digital_content("ok1"), digital_content("gone"), digital_content("flaky")],
    )
    respx.get(f"{CDN}/ok1.jpg").respond(200, content=b"one")
    respx.get(f"{CDN}/gone.jpg").respond(404)
    respx.get(f"{CDN}/flaky.jpg").respond(503)

    stats = run_downloads(store, cfg, {"frame-5000": FRAME.name})
    assert (stats.downloaded, stats.failed) == (1, 2)

    rows = {r["media_id"]: r for r in store.db.execute("SELECT * FROM media")}
    assert rows["ok1"]["status"] == "downloaded"
    assert (
        rows["ok1"]["local_path"] == "sunflower-2026-2027/2026/2026-10-01_77/2026-10-01_1_00_ok1.jpg"
    )
    assert (cfg.out_dir / rows["ok1"]["local_path"]).read_bytes() == b"one"
    assert rows["ok1"]["sha256"] == hashlib.sha256(b"one").hexdigest()
    assert (rows["gone"]["status"], rows["gone"]["attempts"]) == ("failed", 1)
    assert (rows["flaky"]["status"], rows["flaky"]["attempts"]) == ("pending", 1)

    # next run only retries the flaky one
    respx.get(f"{CDN}/flaky.jpg").respond(200, content=b"three")
    stats = run_downloads(store, cfg, {"frame-5000": FRAME.name})
    assert (stats.downloaded, stats.failed) == (1, 0)


def test_run_downloads_never_refetches_deleted_files(store, cfg):
    add_posts(store, post(1, "2026-10-01 10:00:00", media=["a"]), media=[digital_content("a")])
    route = respx.get(f"{CDN}/a.jpg").respond(200, content=b"a")
    run_downloads(store, cfg, {})
    local = store.db.execute("SELECT local_path FROM media").fetchone()[0]
    (cfg.out_dir / local).unlink()  # user cleans up
    assert run_downloads(store, cfg, {}).downloaded == 0
    assert route.call_count == 1


def test_existing_file_reused_if_identical_else_kept_aside(store, cfg):
    add_posts(
        store,
        post(1, "2026-10-01 10:00:00", media=["same", "diff"], group=None),
        media=[digital_content("same"), digital_content("diff")],
    )
    folder = cfg.out_dir / "frame-5000/2026/2026-10-01_1"
    folder.mkdir(parents=True)
    (folder / "2026-10-01_1_00_same.jpg").write_bytes(b"S")  # leftover from a crashed run
    (folder / "2026-10-01_1_01_diff.jpg").write_bytes(b"something else")
    respx.get(f"{CDN}/same.jpg").respond(200, content=b"S")
    respx.get(f"{CDN}/diff.jpg").respond(200, content=b"D")

    run_downloads(store, cfg, {})  # feed name unknown → falls back to the feed key
    paths = dict(store.db.execute("SELECT media_id, local_path FROM media").fetchall())
    assert paths["same"].endswith("2026-10-01_1_00_same.jpg")
    assert paths["diff"].endswith("2026-10-01_1_01_diff_diff.jpg")
    assert (folder / "2026-10-01_1_01_diff.jpg").read_bytes() == b"something else"
    assert sorted(p.name for p in folder.iterdir()) == [
        "2026-10-01_1_00_same.jpg",
        "2026-10-01_1_01_diff.jpg",
        "2026-10-01_1_01_diff_diff.jpg",
    ]


def test_limit_and_draft_hold(store, cfg):
    recent = (dt.datetime.now(dt.UTC) - dt.timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
    add_posts(
        store,
        post(1, "2026-10-01 10:00:00", media=["a", "b", "c"]),
        post(2, recent, media=["d"], draft="1"),
        media=[digital_content(x) for x in "abcd"],
    )
    for x in "abcd":
        respx.get(f"{CDN}/{x}.jpg").respond(200, content=x.encode())
    assert run_downloads(store, cfg, {}, limit=2).downloaded == 2
    assert run_downloads(store, cfg, {}).downloaded == 1  # c; d is a young draft
    assert store.media_counts() == {"downloaded": 3, "pending": 1}
