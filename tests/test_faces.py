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


def seed_faces(cfg, embeddings, clusters):
    db = faces._connect_uri(cfg)
    for e in embeddings:
        db.execute(
            """INSERT INTO faces (media_id, model, x1, y1, x2, y2, det_score, embedding)
               VALUES ('m', ?, 0, 0, 100, 100, 0.9, ?)""",
            (faces.MODEL, e.tobytes()),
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


def test_knn_scores_exclude_self():
    X = np.stack([unit([1, 0]), unit([1, 0.1]), unit([0, 1])])
    ref = X[:2]
    with_self = faces._knn_scores(X, ref, 1, None)
    loo = faces._knn_scores(X, ref, 1, np.array([(0, 0), (1, 1)]))
    assert with_self[0] == pytest.approx(1.0)
    assert loo[0] == pytest.approx(float(X[0] @ X[1]))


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

    run, summary = faces.match(cfg, faces.MatchParams(threshold=0.5))
    got = matches(cfg, run)
    assert all(got[i] == "Ann" for i in (25, 26, 27))
    assert all(got[i] is None for i in range(18, 25))  # classmate never matched
    assert got[17] == "Ben"  # label beats score
    assert summary["faces_matched"] == {"Ann": 11, "Ben": 9}
    assert summary["calibrated_suggestion"] < summary["calibration"]["Ann"]["own_median"]


def test_not_mine_label_blocks_that_classmate(cfg):
    rng = np.random.default_rng(2)
    ann_c, mate_c = rng.normal(size=32), rng.normal(size=32)
    ann = person(rng, ann_c, 6)  # faces 1-6
    mate = person(rng, mate_c, 3)  # faces 7-9
    seed_faces(cfg, ann + mate + person(rng, ann_c, 1), [0] * 6 + [-1] * 4)  # face 10: Ann
    faces.label(cfg, "Ann", cluster=0)
    faces.label(cfg, "-", faces=[7, 8])
    run, _ = faces.match(cfg, faces.MatchParams(threshold=-1.0, margin=0.0))  # match anything
    got = matches(cfg, run)
    assert got[7] is None and got[8] is None  # labeled "not mine"
    assert got[9] is None  # closest to the "not mine" faces, so not Ann even at threshold -1
    assert got[10] == "Ann"


def test_label_unknown_cluster(cfg):
    seed_faces(cfg, [unit([1, 0])], [0])
    with pytest.raises(ValueError):
        faces.label(cfg, "Ann", cluster=5, run="r1")


def test_run_ids_sort_chronologically():
    assert dt.datetime.now().strftime("%Y%m%d-%H%M%S") > "20261022-000000"
