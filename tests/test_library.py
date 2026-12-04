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


def evidence(scanned=(), matched=None, here=None, absent=None):
    ev = library.FaceEvidence(scanned=set(scanned))
    for target, values in ((ev.matched, matched), (ev.here, here), (ev.absent, absent)):
        for mid, people in (values or {}).items():
            target[mid] |= set(people)
    return ev


def test_rules_tags_faces_videos_and_decisions(cfg, store, tagged, monkeypatch):
    downloaded(
        store,
        cfg,
        post(1, "2026-10-01 10:00:00", media=["a"], entities=[5000, 100]),  # tagged, face found
        post(2, "2026-10-02 10:00:00", media=["b"], entities=[5000, 100]),  # tagged, no face
        post(3, "2026-10-03 10:00:00", media=["c"]),  # face-matched only
        post(4, "2026-10-04 10:00:00", media=["d"], entities=[5000, 100]),  # tagged, never scanned
        post(5, "2026-10-05 10:00:00", media=["v"]),  # untagged video
        post(6, "2026-10-06 10:00:00", media=["e"], entities=[5000, 100]),  # tagged, "is here"
        post(7, "2026-10-07 10:00:00", media=["f"]),  # matched, then "not in this photo"
        media=[digital_content(x) for x in "abcdef"] + [digital_content("v", "video", "mp4")],
    )
    monkeypatch.setattr(
        library,
        "face_evidence",
        lambda c: evidence(
            scanned="abcef",
            matched={"a": ["Ann"], "c": ["Ann", "Ben"], "f": ["Ann"]},
            here={"e": ["Ann"]},
            absent={"f": ["Ann"]},
        ),
    )
    stats, stale = library.export(cfg, store)
    exported = dict(store.db.execute("SELECT media_id, people FROM exports").fetchall())
    assert {k: json.loads(v) for k, v in exported.items()} == {
        "a": ["Ann"],
        "c": ["Ann", "Ben"],
        "d": ["Ann"],
        "v": [],
        "e": ["Ann"],
    }
    assert "b" not in exported and "f" not in exported  # tag alone / overruled
    assert stale == [] and stats["exported"] == 5
    assert not list(cfg.library_dir.rglob("*.part.*"))


def test_canonical_names_and_idempotence(cfg, store, tagged, monkeypatch):
    downloaded(
        store,
        cfg,
        post(1, "2026-10-01 10:00:00", media=["a"], entities=[5000, 100]),
        media=[digital_content("a")],
    )
    monkeypatch.setattr(library, "face_evidence", lambda c: evidence())  # faces never used
    stats, _ = library.export(cfg, store)
    assert stats["with Ann"] == 1  # child_names {100: "Ann"}, not "Ann Doe"
    assert (cfg.library_dir / "2026/2026-10-01/a.jpg").read_bytes() == b"a"
    assert tagged == [("staging", "a", ["Ann"])]
    assert library.export(cfg, store)[0]["unchanged"] == 1


def test_deleted_copies_stay_deleted_retag_and_stale(cfg, store, tagged, monkeypatch):
    downloaded(
        store,
        cfg,
        post(1, "2026-10-01 10:00:00", media=["a"]),
        post(2, "2026-10-02 10:00:00", media=["b"]),
        post(3, "2026-10-03 10:00:00", media=["c"]),
        media=[digital_content(x) for x in "abc"],
    )
    monkeypatch.setattr(
        library,
        "face_evidence",
        lambda c: evidence(scanned="abc", matched={m: ["Ann"] for m in "abc"}),
    )
    library.export(cfg, store)
    (cfg.library_dir / "2026/2026-10-01/a.jpg").unlink()  # user removes it

    monkeypatch.setattr(
        library,
        "face_evidence",
        lambda c: evidence(
            scanned="abc", matched={"a": ["Ann", "Ben"], "b": ["Ann", "Ben"]}, absent={"c": ["Ann"]}
        ),
    )
    stats, stale = library.export(cfg, store)
    assert stats["deleted_by_user"] == 1 and stats["retagged"] == 1
    assert not (cfg.library_dir / "2026/2026-10-01/a.jpg").exists()
    people = store.db.execute("SELECT people FROM exports WHERE media_id='b'").fetchone()[0]
    assert json.loads(people) == ["Ann", "Ben"]
    assert stale == ["2026/2026-10-03/c.jpg"]  # reported, not deleted
    assert (cfg.library_dir / "2026/2026-10-03/c.jpg").exists()


def test_dry_run_and_missing_library(cfg, store, tagged, monkeypatch):
    downloaded(
        store, cfg, post(1, "2026-10-01 10:00:00", media=["a"]), media=[digital_content("a")]
    )
    monkeypatch.setattr(
        library, "face_evidence", lambda c: evidence(scanned="a", matched={"a": ["Ann"]})
    )
    assert library.export(cfg, store, dry_run=True)[0]["exported"] == 1
    assert not list(cfg.library_dir.iterdir()) and not tagged
    cfg.library_dir.rmdir()
    with pytest.raises(FileNotFoundError):
        library.export(cfg, store)


def test_one_failing_file_does_not_stop_the_export(cfg, store, tagged, monkeypatch):
    downloaded(
        store,
        cfg,
        post(1, "2026-10-01 10:00:00", media=["a"], entities=[5000, 100]),
        post(2, "2026-10-02 10:00:00", media=["b"], entities=[5000, 100]),
        media=[digital_content("a"), digital_content("b")],
    )
    monkeypatch.setattr(library, "face_evidence", lambda c: evidence())
    real_publish = library.publish

    def publish(local, dest):
        if dest.name == "a.jpg":
            raise PermissionError(13, "Permission denied", str(dest))
        real_publish(local, dest)

    monkeypatch.setattr(library, "publish", publish)
    stats, _ = library.export(cfg, store)
    assert (stats["failed"], stats["exported"], stats["with Ann"]) == (1, 1, 1)
    assert [r[0] for r in store.db.execute("SELECT media_id FROM exports")] == ["b"]

    monkeypatch.setattr(library, "publish", real_publish)  # permissions fixed: retried next run
    stats, _ = library.export(cfg, store)
    assert (stats["failed"], stats["exported"], stats["unchanged"]) == (0, 1, 1)


def test_unreadable_library_copy_is_not_taken_as_deleted(cfg, store, tagged, monkeypatch):
    downloaded(
        store,
        cfg,
        post(1, "2026-10-01 10:00:00", media=["a"], entities=[5000, 100]),
        media=[digital_content("a")],
    )
    monkeypatch.setattr(library, "face_evidence", lambda c: evidence())
    library.export(cfg, store)
    monkeypatch.setattr(library, "face_evidence", lambda c: evidence(here={"a": ["Bob"]}))
    real_exists = library.Path.exists

    def exists(self, *a, **kw):
        if self.name == "a.jpg" and "lib" in self.parts:
            raise PermissionError(13, "Permission denied", str(self))
        return real_exists(self, *a, **kw)

    monkeypatch.setattr(library.Path, "exists", exists)
    stats, _ = library.export(cfg, store)
    assert stats["failed"] == 1 and stats["deleted_by_user"] == 0
