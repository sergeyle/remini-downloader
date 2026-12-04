"""Labeling and matching logic on synthetic embeddings (no model needed)."""

import datetime as dt

import pytest

np = pytest.importorskip("numpy")

from remini_dl import faces  # noqa: E402
from remini_dl.config import Config  # noqa: E402
from remini_dl.store import Store  # noqa: E402


@pytest.fixture
def cfg(tmp_path):
    c = Config(out_dir=tmp_path / "out", state_dir=tmp_path / "state")
    Store(c.db_path).close()  # faces attaches the download DB read-only
    return c


def unit(v):
    v = np.asarray(v, dtype=np.float32)
    return v / np.linalg.norm(v)


def person(rng, center, n, noise=0.25):
    return [unit(center + rng.normal(0, noise, size=center.shape)) for _ in range(n)]


def seed_faces(cfg, embeddings, clusters, photos=None):
    """One face per photo unless `photos` (media ids, one per face) says otherwise."""
    db = faces._connect_uri(cfg)
    for i, e in enumerate(embeddings):
        db.execute(
            """INSERT INTO faces (media_id, model, x1, y1, x2, y2, det_score, embedding)
               VALUES (?, ?, 0, 0, 100, 100, 0.9, ?)""",
            (photos[i] if photos else f"m{i + 1}", faces.MODEL, e.tobytes()),
        )
    db.executemany(
        "INSERT INTO clusters VALUES ('r1', ?, ?, 1.0)",
        [(i + 1, c) for i, c in enumerate(clusters)],
    )
    db.commit()
    db.close()


def matches(cfg, run):
    db = faces._connect_uri(cfg)
    out = {
        r["face_id"]: r["person"] for r in db.execute("SELECT * FROM matches WHERE run=?", (run,))
    }
    db.close()
    return out


def test_knn_never_counts_a_face_against_itself():
    X = np.stack([unit([1, 0]), unit([1, 0.1]), unit([0, 1])])
    scores = faces._knn_loo(X, np.array([0, 1]), k=1)
    assert scores[0] == pytest.approx(float(X[0] @ X[1]))  # not 1.0 (itself)
    assert scores[2] == pytest.approx(float(X[2] @ X[1]))


def test_label_cluster_then_manual_override_wins(cfg):
    rng = np.random.default_rng(0)
    a = person(rng, rng.normal(size=16), 6)
    seed_faces(cfg, a, [0] * 6)
    assert faces.label(cfg, "-", faces=[1]) == 1
    assert faces.label(cfg, "Ann", cluster=0) == 5  # face 1 keeps its manual label
    db = faces._connect_uri(cfg)
    got = dict(db.execute("SELECT face_id, person FROM labels").fetchall())
    db.close()
    assert got[1] == "-" and got[2] == "Ann"


def test_match_assigns_clear_matches_and_honours_labels(cfg):
    rng = np.random.default_rng(1)
    ann_c, ben_c, other_c = (rng.normal(size=32) for _ in range(3))
    ann = person(rng, ann_c, 8)  # faces 1-8, labeled via cluster 0
    ben = person(rng, ben_c, 8)  # faces 9-16, cluster 1
    other = person(rng, other_c, 8)  # faces 17-24, a classmate, cluster 2
    new_ann = person(rng, ann_c, 3)  # faces 25-27, unclustered
    seed_faces(cfg, ann + ben + other + new_ann, [0] * 8 + [1] * 8 + [2] * 8 + [-1] * 3)
    faces.label(cfg, "Ann", cluster=0)
    faces.label(cfg, "Ben", cluster=1)
    faces.label(cfg, "Ben", faces=[17])  # a human says this classmate face is Ben

    run, summary = faces.match(cfg, faces.MatchParams(margin=0.0))
    got = matches(cfg, run)
    assert all(got[i] == "Ann" for i in (25, 26, 27))
    assert all(got[i] is None for i in range(18, 25))  # classmate cluster competes and wins
    assert got[17] == "Ben"  # label beats score
    assert summary["faces_matched"] == {"Ann": 11, "Ben": 9}


def test_not_mine_label_blocks_that_classmate(cfg):
    rng = np.random.default_rng(2)
    ann_c, mate_c = rng.normal(size=32), rng.normal(size=32)
    ann = person(rng, ann_c, 6)  # faces 1-6
    mate = person(rng, mate_c, 3)  # faces 7-9
    seed_faces(cfg, ann + mate + person(rng, ann_c, 1), [0] * 6 + [-1] * 4)  # face 10: Ann
    faces.label(cfg, "Ann", cluster=0)
    faces.label(cfg, "-", faces=[7, 8])
    run, _ = faces.match(cfg, faces.MatchParams(floor=-1.0, margin=0.0))
    got = matches(cfg, run)
    assert got[7] is None and got[8] is None  # labeled "not mine"
    assert got[9] is None  # closest to the "not mine" faces, so not Ann even with no floor
    assert got[10] == "Ann"


def test_one_face_per_child_per_photo(cfg):
    rng = np.random.default_rng(3)
    c = rng.normal(size=32)
    refs = person(rng, c, 6)
    twins = person(rng, c, 2)  # two Ann-like faces in the same photo
    seed_faces(
        cfg, refs + twins, [0] * 6 + [-1] * 2, photos=[f"r{i}" for i in range(6)] + ["p", "p"]
    )
    faces.label(cfg, "Ann", cluster=0)
    run, summary = faces.match(cfg, faces.MatchParams(margin=-1.0))
    got = matches(cfg, run)
    assert [got[7], got[8]].count("Ann") == 1
    assert summary["photos_matched"] == {"Ann": 7}


def test_label_unknown_cluster(cfg):
    seed_faces(cfg, [unit([1, 0])], [0])
    with pytest.raises(ValueError):
        faces.label(cfg, "Ann", cluster=5, run="r1")


def test_run_ids_sort_chronologically():
    assert dt.datetime.now().strftime("%Y%m%d-%H%M%S") > "20261022-000000"


def test_outside_own_feeds_needs_the_higher_margin(tmp_path):
    from fakes import digital_content, news_feed, post

    from remini_dl.feeds import Feed
    from remini_dl.models import parse_feed

    cfg = Config(out_dir=tmp_path / "out", state_dir=tmp_path / "state", child_names={100: "Ann"})
    store = Store(cfg.db_path)
    own, other = Feed("frame", 1, "Ann's class", (100,)), Feed("frame", 2, "Other class", (200,))
    with store.transaction():
        for feed, pid, mid in ((own, 1, "inside"), (other, 2, "outside")):
            store.upsert_feed(feed)
            pg = parse_feed(
                news_feed([post(pid, "2026-10-01 10:00:00", media=[mid])], [digital_content(mid)])
            )
            store.upsert_post(pg.posts[0], feed, pg.entities)
    store.close()

    rng = np.random.default_rng(4)
    c = rng.normal(size=32)
    seed_faces(
        cfg,
        person(rng, c, 6) + person(rng, c, 2),
        [0] * 6 + [-1] * 2,
        photos=[f"r{i}" for i in range(6)] + ["inside", "outside"],
    )
    faces.label(cfg, "Ann", cluster=0)
    run, _ = faces.match(cfg, faces.MatchParams(margin=-1.0, margin_outside=5.0))
    got = matches(cfg, run)
    assert (got[7], got[8]) == ("Ann", None)
    db = faces._connect_uri(cfg)
    flags = dict(
        db.execute(
            "SELECT face_id, in_class FROM matches WHERE run=? AND face_id IN (7, 8)", (run,)
        ).fetchall()
    )
    db.close()
    assert flags == {7: 1, 8: 0}


def test_not_sure_is_neither_reference_nor_override(cfg):
    rng = np.random.default_rng(6)
    c = rng.normal(size=32)
    seed_faces(cfg, person(rng, c, 6) + person(rng, c, 1), [0] * 6 + [-1])
    faces.label(cfg, "Ann", cluster=0)
    faces.label(cfg, "?", faces=[7])
    run, summary = faces.match(cfg, faces.MatchParams())
    assert matches(cfg, run)[7] == "Ann"  # the model still decides
    assert "?" not in summary["labeled"]
    data = faces.review_data(cfg, faces.MatchParams())
    assert [i["id"] for i in data["lists"]["Ann"]["unsure"]] == [7]
    assert 7 not in {i["id"] for i in data["lists"]["Ann"]["new"]}


def test_far_weaker_second_child_in_a_photo_is_dropped(cfg):
    rng = np.random.default_rng(7)
    a, b = rng.normal(size=32), rng.normal(size=32)
    faces_ = person(rng, a, 6, 0.1) + person(rng, b, 6, 0.1)
    strong_a = person(rng, a, 1, 0.1)
    weak_b = [unit(0.45 * b + 0.55 * rng.normal(size=32))]  # barely Ben-like
    seed_faces(
        cfg,
        faces_ + strong_a + weak_b,
        [0] * 6 + [1] * 6 + [-1, -1],
        photos=[f"r{i}" for i in range(12)] + ["p", "p"],
    )
    faces.label(cfg, "Ann", cluster=0)
    faces.label(cfg, "Ben", cluster=1)
    loose = faces.MatchParams(floor=-1, margin=-1, cross_child=9)
    run, _ = faces.match(cfg, loose)
    assert (matches(cfg, run)[13], matches(cfg, run)[14]) == ("Ann", "Ben")
    run, _ = faces.match(cfg, faces.MatchParams(floor=-1, margin=-1, cross_child=0.15))
    assert (matches(cfg, run)[13], matches(cfg, run)[14]) == ("Ann", None)


def test_photo_labels(cfg):
    seed_faces(cfg, [unit([1, 0])], [0])
    faces.set_photo_label(cfg, "m1", "Ann", True)
    assert faces.photo_faces(cfg, "m1")["photo_labels"] == ["Ann"]
    from remini_dl import library

    assert library.face_evidence(cfg).here == {"m1": {"Ann"}}
    faces.set_photo_label(cfg, "m1", "Ann", False)  # not in this photo
    info = faces.photo_faces(cfg, "m1")
    assert (info["photo_labels"], info["photo_absent"]) == ([], ["Ann"])
    assert library.face_evidence(cfg).absent == {"m1": {"Ann"}}
    faces.revert(cfg)  # back to "is here"
    assert faces.photo_faces(cfg, "m1")["photo_labels"] == ["Ann"]
    faces.set_photo_label(cfg, "m1", "Ann", None)
    info = faces.photo_faces(cfg, "m1")
    assert (info["photo_labels"], info["photo_absent"]) == ([], [])


def test_history_and_revert_restore_previous_labels(cfg):
    rng = np.random.default_rng(8)
    seed_faces(cfg, person(rng, rng.normal(size=32), 4), [0] * 4)
    faces.label(cfg, "Ann", faces=[1])
    faces.label(cfg, "-", faces=[1, 2])  # 1 changes Ann -> -, 2 new
    faces.set_photo_label(cfg, "m3", "Ann", True)
    assert [e["summary"] for e in faces.history(cfg)] == [
        "photo: Ann is here",
        "2 face(s) → not mine",
        "1 face(s) → Ann",
    ]

    assert faces.revert(cfg)["summary"] == "photo: Ann is here"  # latest first
    assert faces.photo_faces(cfg, "m3")["photo_labels"] == []
    faces.revert(cfg)
    db = faces._connect_uri(cfg)
    assert dict(db.execute("SELECT face_id, person FROM labels").fetchall()) == {1: "Ann"}
    db.close()
    first = faces.history(cfg)[-1]["id"]
    faces.revert(cfg, first)  # revert a specific older event
    assert faces.revert(cfg) is None  # nothing left
    assert all(e["reverted"] for e in faces.history(cfg))


def test_unassign_cluster_keeps_manual_labels(cfg):
    rng = np.random.default_rng(9)
    seed_faces(cfg, person(rng, rng.normal(size=32), 5), [0] * 5)
    faces.label(cfg, "-", faces=[2])  # a human decision inside the cluster
    assert faces.label(cfg, "Ann", cluster=0, run="r1") == 4
    assert faces.unassign_cluster(cfg, 0, run="r1") == 4
    db = faces._connect_uri(cfg)
    assert dict(db.execute("SELECT face_id, person FROM labels").fetchall()) == {2: "-"}
    db.close()
    faces.revert(cfg)  # undo the unassignment
    db = faces._connect_uri(cfg)
    assert db.execute("SELECT count(*) FROM labels WHERE person='Ann'").fetchone()[0] == 4
    db.close()


def test_cluster_overview_suggests_clear_winner_only(tmp_path):
    from fakes import digital_content, news_feed, post

    from remini_dl.feeds import Feed
    from remini_dl.models import parse_feed

    cfg = Config(out_dir=tmp_path / "out", state_dir=tmp_path / "state", child_names={100: "Ann"})
    store = Store(cfg.db_path)
    ann, cls = Feed("child", 100, "Ann Doe", (100,)), Feed("frame", 1, "Class", (100,))
    media_personal = [f"p{i}" for i in range(5)]
    media_class = [f"c{i}" for i in range(10)]
    with store.transaction():
        for feed, mids, base in ((ann, media_personal, 1), (cls, media_class, 100)):
            store.upsert_feed(feed)
            for i, mid in enumerate(mids):
                pg = parse_feed(
                    news_feed(
                        [post(base + i, "2026-10-01 10:00:00", media=[mid])], [digital_content(mid)]
                    )
                )
                store.upsert_post(pg.posts[0], feed, pg.entities)
        store.db.execute("UPDATE media SET status='downloaded'")
    store.close()
    rng = np.random.default_rng(10)
    a, b = rng.normal(size=32), rng.normal(size=32)
    # cluster 0: Ann, in 4 personal photos; cluster 1: a friend, in 1 personal photo
    seed_faces(
        cfg,
        person(rng, a, 6) + person(rng, b, 6),
        [0] * 6 + [1] * 6,
        photos=media_personal[:4] + media_class[:2] + media_personal[4:] + media_class[2:7],
    )
    o = faces.cluster_overview(cfg)
    assert o["suggested"] == {"Ann": 0}
    assert {c["id"]: c["evidence"]["Ann"] for c in o["clusters"]} == {0: 4, 1: 1}
    assert o["children"][0]["personal_photos"] == 5
    faces.label(cfg, "Ann", cluster=0, run="r1")
    assert faces.cluster_overview(cfg)["suggested"] == {}  # chosen already: no more suggestions


def test_review_hides_faces_where_the_child_is_already_in_the_photo(cfg):
    rng = np.random.default_rng(11)
    c = rng.normal(size=32)
    refs = person(rng, c, 6)
    seed_faces(
        cfg,
        refs + person(rng, c, 3),
        [0] * 6 + [-1] * 3,
        photos=[f"r{i}" for i in range(6)] + ["p", "p", "q"],
    )
    faces.label(cfg, "Ann", cluster=0)
    faces.label(cfg, "Ann", faces=[7])  # Ann is face 7 in photo p
    faces.set_photo_label(cfg, "q", "Ann", True)  # and marked present in photo q
    faces.match(cfg, faces.MatchParams(margin=-1.0))
    data = faces.review_data(cfg, faces.MatchParams(margin=-1.0))
    listed = {i["id"] for key in ("new", "near", "unsure") for i in data["lists"]["Ann"][key]}
    assert 8 not in listed and 9 not in listed  # nothing left to decide for Ann there
    assert data["lists"]["Ann"]["settled"] == 2
    assert data["lists"]["Ann"]["photos"] == 8  # 6 refs + p + q


def test_lookalike_cluster_competes_once_rejected_by_a_human(cfg):
    rng = np.random.default_rng(12)
    ann_c = rng.normal(size=32)
    mate_c = unit(ann_c + 0.6 * rng.normal(size=32))  # a lookalike classmate
    ann, mate = person(rng, ann_c, 6, 0.15), person(rng, mate_c, 8, 0.15)
    seed_faces(cfg, ann + mate, [0] * 6 + [1] * 8)
    faces.label(cfg, "Ann", cluster=0)
    params = faces.MatchParams(suspicious=-1.0)  # make every unlabeled cluster "look like" Ann
    _, summary = faces.match(cfg, params)
    assert summary["flagged_clusters"] and summary["competitor_groups"] == 0
    faces.label(cfg, "-", faces=[7, 8])
    _, summary = faces.match(cfg, params)
    assert not summary["flagged_clusters"] and summary["competitor_groups"] >= 1


def test_tagged_photos_without_a_matched_face_are_listed_until_decided(tmp_path):
    from fakes import digital_content, news_feed, post

    from remini_dl.feeds import Feed
    from remini_dl.models import parse_feed

    cfg = Config(out_dir=tmp_path / "out", state_dir=tmp_path / "state", child_names={100: "Ann"})
    store = Store(cfg.db_path)
    child = Feed("child", 100, "Ann Doe", (100,))
    entity = {"id": "100", "type": "child", "fName": "Ann", "lName": "Doe", "dcId": ""}
    with store.transaction():
        store.upsert_feed(child)
        for pid, mid in ((1, "t1"), (2, "t2"), (3, "t3")):  # one multi-photo post, split
            pg = parse_feed(
                news_feed(
                    [post(pid, "2026-12-02 10:00:00", media=[mid], entities=[100])],
                    [digital_content(mid)],
                    [entity],
                )
            )
            store.upsert_post(pg.posts[0], child, pg.entities)
        store.db.execute("UPDATE media SET status='downloaded', local_path=media_id || '.jpg'")
    store.close()
    rng = np.random.default_rng(13)
    c = rng.normal(size=32)
    # Ann's references in other photos; t1 shows Ann (labeled), t2/t3 only other children
    seed_faces(
        cfg,
        person(rng, c, 5) + [unit(rng.normal(size=32)) for _ in range(3)],
        [0] * 5 + [-1] * 3,
        photos=[f"r{i}" for i in range(5)] + ["t1", "t2", "t3"],
    )
    db = faces._connect_uri(cfg)
    db.executemany(
        "INSERT INTO scans VALUES (?, ?, 1, 10, 10, NULL, 'x')",
        [(m, faces.MODEL) for m in ("t1", "t2", "t3")],
    )
    db.commit()
    db.close()
    faces.label(cfg, "Ann", cluster=0)
    faces.label(cfg, "Ann", faces=[6])
    faces.match(cfg, faces.MatchParams())

    def tagged():
        lists = faces.review_data(cfg, faces.MatchParams())["lists"]["Ann"]
        return [i["media"] for i in lists["tagged"]]

    assert tagged() == ["t2", "t3"]  # t1 is settled by the labeled face
    faces.set_photo_label(cfg, "t2", "Ann", True)
    faces.set_photo_label(cfg, "t3", "Ann", False)
    assert tagged() == []


def test_childs_own_group_is_neither_competitor_nor_flagged(cfg):
    rng = np.random.default_rng(14)
    c = rng.normal(size=32)
    seed_faces(cfg, person(rng, c, 10, 0.15), [0] * 10)  # one group: Ann's
    faces.label(cfg, "Ann", faces=[1, 2, 3, 4, 5, 6])  # most of it labeled, 4 newer faces not
    run, summary = faces.match(cfg, faces.MatchParams(suspicious=-1.0))
    assert summary["flagged_clusters"] == [] and summary["competitor_groups"] == 0
    assert all(matches(cfg, run)[i] == "Ann" for i in (7, 8, 9, 10))
    ov = faces.cluster_overview(cfg)
    assert ov["clusters"][0]["unlabeled"] == 4
