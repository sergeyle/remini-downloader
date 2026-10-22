import json

import pytest
from fakes import digital_content, news_feed, post

from remini_dl import library
from remini_dl.config import Config
from remini_dl.feeds import Feed
from remini_dl.models import parse_feed
from remini_dl.store import Store

FRAME = Feed("frame", 5000, "Room", (100,))
CHILD = Feed("child", 100, "Ann Doe", (100,))
CHILD_ENTITY = {"id": "100", "type": "child", "fName": "Ann", "lName": "Doe", "dcId": ""}


@pytest.fixture
def cfg(tmp_path):
    for d in ("out", "lib"):
        (tmp_path / d).mkdir()
    return Config(
        out_dir=tmp_path / "out",
        state_dir=tmp_path / "state",
        library_dir=tmp_path / "lib",
        child_names={100: "Ann"},
    )


@pytest.fixture
def store(cfg):
    s = Store(cfg.db_path)
    yield s
    s.close()


@pytest.fixture
def tagged(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "remini_dl.metadata.write",
        lambda path, info, **kw: calls.append((path.parent.name, info.media_id, info.people)),
    )
    return calls


def downloaded(store, cfg, *posts, media):
    pg = parse_feed(news_feed(list(posts), list(media), [CHILD_ENTITY]))
    with store.transaction():
        store.upsert_feed(FRAME)
        store.upsert_feed(CHILD)
        for p in pg.posts:
            store.upsert_post(p, FRAME, pg.entities)
    for i, (mid,) in enumerate(store.db.execute("SELECT media_id FROM media ORDER BY media_id")):
        rel = f"room/{mid}.jpg"
        (cfg.out_dir / "room").mkdir(exist_ok=True)
        (cfg.out_dir / rel).write_bytes(mid.encode())
        store.db.execute(
            """UPDATE media SET status='downloaded', local_path=?,
                   resolved_datetime='2026-10-0' || ? || 'T12:00:00-07:00' WHERE media_id=?""",
            (rel, i + 1, mid),
        )


def test_exports_tagged_and_face_matched_with_canonical_names(cfg, store, tagged, monkeypatch):
    downloaded(
        store,
        cfg,
        post(1, "2026-10-01 10:00:00", media=["a"], entities=[5000, 100]),  # Remini-tagged
        post(2, "2026-10-02 10:00:00", media=["b"]),  # face-matched only
        post(3, "2026-10-03 10:00:00", media=["c", "doc"]),  # nobody
        media=[
            digital_content("a"),
            digital_content("b"),
            digital_content("c"),
            digital_content("doc", "datafile", "pdf"),
        ],
    )
    monkeypatch.setattr(library, "face_matches", lambda c: {"b": {"Ann", "Ben"}, "a": {"Ann"}})

    stats = library.export(cfg, store)
    assert stats["exported"] == 2 and stats["with Ann"] == 2 and stats["with Ben"] == 1
    assert (cfg.library_dir / "2026/2026-10-01/a.jpg").read_bytes() == b"a"
    assert (cfg.library_dir / "2026/2026-10-02/b.jpg").exists()
    assert sorted(tagged) == [("staging", "a", ["Ann"]), ("staging", "b", ["Ann", "Ben"])]
    assert not list(cfg.library_dir.rglob("*.part.*"))

    # second run: nothing to do
    assert library.export(cfg, store)["unchanged"] == 2


def test_deleted_copies_stay_deleted_and_new_people_retag(cfg, store, tagged, monkeypatch):
    downloaded(
        store,
        cfg,
        post(1, "2026-10-01 10:00:00", media=["a"]),
        post(2, "2026-10-02 10:00:00", media=["b"]),
        media=[digital_content("a"), digital_content("b")],
    )
    monkeypatch.setattr(library, "face_matches", lambda c: {"a": {"Ann"}, "b": {"Ann"}})
    library.export(cfg, store)
    (cfg.library_dir / "2026/2026-10-01/a.jpg").unlink()  # user removes it

    monkeypatch.setattr(
        library, "face_matches", lambda c: {"a": {"Ann", "Ben"}, "b": {"Ann", "Ben"}}
    )
    stats = library.export(cfg, store)
    assert stats["deleted_by_user"] == 1 and stats["retagged"] == 1
    assert not (cfg.library_dir / "2026/2026-10-01/a.jpg").exists()
    people = store.db.execute("SELECT people FROM exports WHERE media_id='b'").fetchone()[0]
    assert json.loads(people) == ["Ann", "Ben"]


def test_dry_run_and_missing_library(cfg, store, tagged, monkeypatch):
    downloaded(
        store, cfg, post(1, "2026-10-01 10:00:00", media=["a"]), media=[digital_content("a")]
    )
    monkeypatch.setattr(library, "face_matches", lambda c: {"a": {"Ann"}})
    assert library.export(cfg, store, dry_run=True)["exported"] == 1
    assert not list(cfg.library_dir.iterdir()) and not tagged
    cfg.library_dir.rmdir()
    with pytest.raises(FileNotFoundError):
        library.export(cfg, store)
