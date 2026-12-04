"""Face detection, embedding and clustering over downloaded images (optional extra `faces`).

Detection + embedding: InsightFace `buffalo_l` (SCRFD-10G detector, ArcFace ResNet-50 trained on
WebFace600K; 512-d L2-normalized embeddings). Clustering: HDBSCAN on the normalized embeddings
(euclidean distance there is monotonic in cosine distance), using only this photo set.

Everything lives in state/faces.sqlite and state/faces/ (crops), separate from the download DB:
it is derived data and can be rebuilt at any time. It includes other children's faces, so it
stays local.
"""

from __future__ import annotations

import base64
import contextlib
import datetime as dt
import html
import json
import logging
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from remini_dl.config import Config

log = logging.getLogger(__name__)

MODEL = "buffalo_l"
DET_SIZE = 640  # 1024 found the same faces on 1920px class photos, at no benefit
CROP_SIZE = 160
CROP_MARGIN = 0.35

SCHEMA = """
CREATE TABLE IF NOT EXISTS scans (
    media_id   TEXT PRIMARY KEY,
    model      TEXT NOT NULL,
    n_faces    INTEGER,
    width      INTEGER,
    height     INTEGER,
    error      TEXT,
    scanned_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS faces (
    id        INTEGER PRIMARY KEY,
    media_id  TEXT NOT NULL,
    model     TEXT NOT NULL,
    x1 REAL, y1 REAL, x2 REAL, y2 REAL,
    det_score REAL NOT NULL,
    embedding BLOB NOT NULL,            -- float32[512], L2-normalized
    crop_path TEXT
);
CREATE INDEX IF NOT EXISTS faces_media ON faces (media_id);
CREATE TABLE IF NOT EXISTS labels (
    face_id    INTEGER PRIMARY KEY,
    person     TEXT NOT NULL,           -- a child's name, or '-' for "none of my children"
    source     TEXT NOT NULL,           -- manual | cluster:<run>:<n>
    labeled_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (       -- every labeling decision, for undo/history
    id       INTEGER PRIMARY KEY,
    at       TEXT NOT NULL,
    kind     TEXT NOT NULL,             -- faces | photo | cluster
    summary  TEXT NOT NULL,
    before   TEXT NOT NULL,             -- JSON: state to restore on revert
    reverted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS photo_labels (
    media_id   TEXT NOT NULL,
    person     TEXT NOT NULL,           -- a child, decided for the whole photo
    present    INTEGER NOT NULL DEFAULT 1, -- 1: is here (no face needed); 0: not in this photo
    labeled_at TEXT NOT NULL,
    PRIMARY KEY (media_id, person)
);
CREATE TABLE IF NOT EXISTS matches (
    run     TEXT NOT NULL,
    face_id INTEGER NOT NULL,
    person  TEXT,                       -- NULL = no confident match
    best    TEXT NOT NULL,              -- closest candidate, even if below threshold
    score   REAL NOT NULL,
    second  REAL NOT NULL,
    PRIMARY KEY (run, face_id)
);
CREATE TABLE IF NOT EXISTS match_flags (   -- unlabeled clusters that look like a child
    run         TEXT NOT NULL,          -- match run
    cluster_run TEXT NOT NULL,
    cluster     INTEGER NOT NULL,
    person      TEXT NOT NULL,
    median      REAL NOT NULL,
    faces       INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS clusters (
    run      TEXT NOT NULL,
    face_id  INTEGER NOT NULL,
    cluster  INTEGER NOT NULL,          -- -1 = noise
    prob     REAL,
    PRIMARY KEY (run, face_id)
);
"""


def faces_dir(config: Config) -> Path:
    return config.state_dir / "faces"


def _load_model(config: Config):
    from insightface.app import FaceAnalysis

    app = FaceAnalysis(
        name=MODEL,
        root=str(config.state_dir / "models"),
        providers=["CPUExecutionProvider"],
        allowed_modules=["detection", "recognition"],
    )
    app.prepare(ctx_id=-1, det_size=(DET_SIZE, DET_SIZE))
    return app


def scan(config: Config, *, limit: int | None = None, progress=None) -> dict[str, int]:
    """Detect and embed faces in downloaded images not scanned yet."""
    import cv2

    db = _connect_uri(config)
    rows = db.execute(
        """SELECT m.media_id, m.local_path FROM dl.media m
           WHERE m.status = 'downloaded' AND m.type = 'image'
             AND m.media_id NOT IN (SELECT media_id FROM scans WHERE model = ?)
           ORDER BY m.downloaded_at""",
        (MODEL,),
    ).fetchall()
    if limit:
        rows = rows[:limit]
    stats = Counter()
    if not rows:
        return dict(stats)
    app = _load_model(config)
    crops = faces_dir(config) / "crops"
    crops.mkdir(parents=True, exist_ok=True)

    for i, row in enumerate(rows, start=1):
        path = config.out_dir / row["local_path"]
        now = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
        if not path.exists():
            stats["missing"] += 1
            continue
        img = cv2.imread(str(path))  # applies EXIF orientation
        if img is None:
            db.execute(
                "INSERT OR REPLACE INTO scans VALUES (?, ?, NULL, NULL, NULL, ?, ?)",
                (row["media_id"], MODEL, "unreadable", now),
            )
            stats["errors"] += 1
            continue
        found = app.get(img)
        h, w = img.shape[:2]
        for face in found:
            x1, y1, x2, y2 = (float(v) for v in face.bbox)
            cur = db.execute(
                """INSERT INTO faces (media_id, model, x1, y1, x2, y2, det_score, embedding)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    row["media_id"],
                    MODEL,
                    x1,
                    y1,
                    x2,
                    y2,
                    float(face.det_score),
                    face.normed_embedding.astype(np.float32).tobytes(),
                ),
            )
            crop_path = crops / f"{cur.lastrowid}.jpg"
            cv2.imwrite(
                str(crop_path), _crop(img, (x1, y1, x2, y2)), [cv2.IMWRITE_JPEG_QUALITY, 88]
            )
            db.execute(
                "UPDATE faces SET crop_path=? WHERE id=?",
                (str(crop_path.relative_to(faces_dir(config))), cur.lastrowid),
            )
        db.execute(
            "INSERT OR REPLACE INTO scans VALUES (?, ?, ?, ?, ?, NULL, ?)",
            (row["media_id"], MODEL, len(found), w, h, now),
        )
        stats["images"] += 1
        stats["faces"] += len(found)
        if i % 25 == 0:
            db.commit()
        if progress:
            progress(i, len(rows))
    db.commit()
    db.close()
    return dict(stats)


def bench(config: Config, n: int = 20) -> dict:
    """Run detection + embedding on n already-scanned photos without writing anything, and
    compare with the stored results: proves the model runs on this CPU and agrees with the
    machine that did the original scan (cosine of embeddings for the same face)."""
    import platform
    import time

    import cv2
    import onnxruntime

    db = _connect_uri(config)
    rows = db.execute(
        """SELECT s.media_id, m.local_path FROM scans s JOIN dl.media m USING (media_id)
           WHERE s.model = ? AND s.n_faces > 0 ORDER BY s.media_id LIMIT ?""",
        (MODEL, n * 3),
    ).fetchall()
    stored = defaultdict(list)
    for r in (
        db.execute(
            f"SELECT media_id, x1, y1, x2, y2, embedding FROM faces WHERE model=? AND media_id IN "
            f"({','.join('?' * len(rows))})",
            (MODEL, *[r["media_id"] for r in rows]),
        )
        if rows
        else ()
    ):
        stored[r["media_id"]].append(r)
    db.close()

    flags = ""
    with contextlib.suppress(OSError):
        flags = Path("/proc/cpuinfo").read_text()
    t0 = time.perf_counter()
    app = _load_model(config)
    load_s = time.perf_counter() - t0
    times, cosines, found, expected, images = [], [], 0, 0, 0
    for r in rows:
        path = config.out_dir / r["local_path"]
        if images >= n or not path.exists():
            continue
        img = cv2.imread(str(path))
        t = time.perf_counter()
        got = app.get(img)
        times.append(time.perf_counter() - t)
        images += 1
        expected += len(stored[r["media_id"]])
        found += len(got)
        for ref in stored[r["media_id"]]:
            box = (ref["x1"], ref["y1"], ref["x2"], ref["y2"])
            best = max(got, key=lambda f: _iou(box, f.bbox), default=None)
            if best is not None and _iou(box, best.bbox) > 0.5:
                e = np.frombuffer(ref["embedding"], dtype=np.float32)
                cosines.append(float(e @ best.normed_embedding))
    if not images:
        raise ValueError(f"no scanned photos found under {config.out_dir} (is the share mounted?)")
    cos = np.array(cosines) if cosines else np.array([np.nan])
    return {
        "machine": platform.machine(),
        "cpu_avx": " avx " in flags or flags.endswith(" avx"),
        "cpu_avx2": " avx2 " in flags,
        "onnxruntime": onnxruntime.__version__,
        "model_load_s": round(load_s, 1),
        "images": images,
        "s_per_image": round(float(np.mean(times)), 2) if times else None,
        "faces_found_vs_stored": [found, expected],
        "embedding_cosine_min": round(float(np.nanmin(cos)), 4),
        "embedding_cosine_median": round(float(np.nanmedian(cos)), 4),
        "agrees": bool(cosines) and float(np.nanmin(cos)) > 0.99,
    }


def _iou(a, b) -> float:
    x1, y1 = max(a[0], b[0]), max(a[1], b[1])
    x2, y2 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, x2 - x1) * max(0.0, y2 - y1)
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def _crop(img, bbox):
    import cv2

    x1, y1, x2, y2 = bbox
    side = max(x2 - x1, y2 - y1) * (1 + 2 * CROP_MARGIN)
    cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
    h, w = img.shape[:2]
    left, top = int(max(0, cx - side / 2)), int(max(0, cy - side / 2))
    right, bottom = int(min(w, cx + side / 2)), int(min(h, cy + side / 2))
    return cv2.resize(img[top:bottom, left:right], (CROP_SIZE, CROP_SIZE))


@dataclass
class ClusterParams:
    min_score: float = 0.6  # detector confidence
    min_face: int = 40  # px, shorter bbox side; tiny faces embed poorly
    min_cluster_size: int = 5
    min_samples: int = 3


def cluster(config: Config, params: ClusterParams) -> tuple[str, dict]:
    """HDBSCAN over all good-quality faces; returns the run id and a summary."""
    from sklearn.cluster import HDBSCAN

    db = _connect_uri(config)
    rows = db.execute(
        """SELECT id, embedding FROM faces
           WHERE model = ? AND det_score >= ? AND min(x2 - x1, y2 - y1) >= ?""",
        (MODEL, params.min_score, params.min_face),
    ).fetchall()
    total = db.execute("SELECT count(*) FROM faces WHERE model = ?", (MODEL,)).fetchone()[0]
    if len(rows) < params.min_cluster_size:
        raise ValueError(f"only {len(rows)} usable faces; run `faces scan` first")
    ids = [r["id"] for r in rows]
    X = np.stack([np.frombuffer(r["embedding"], dtype=np.float32) for r in rows])

    model = HDBSCAN(
        min_cluster_size=params.min_cluster_size,
        min_samples=params.min_samples,
        metric="euclidean",
    ).fit(X)
    run = dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    db.executemany(
        "INSERT INTO clusters VALUES (?, ?, ?, ?)",
        [
            (run, fid, int(c), float(p))
            for fid, c, p in zip(ids, model.labels_, model.probabilities_, strict=True)
        ],
    )
    db.commit()
    labels = Counter(int(c) for c in model.labels_)
    summary = {
        "faces_total": total,
        "faces_used": len(rows),
        "clusters": len([c for c in labels if c >= 0]),
        "noise": labels.get(-1, 0),
        "largest": [n for c, n in labels.most_common() if c >= 0][:10],
    }
    db.close()
    return run, summary


def report(config: Config, run: str, out_path: Path, *, per_cluster: int = 24) -> Path:
    """Self-contained HTML contact sheet: clusters by size, best faces first, feed mix."""
    db = _connect_uri(config)
    rows = db.execute(
        """SELECT c.cluster, c.prob, f.id, f.crop_path, f.media_id, m.feed_key, m.local_path,
                  fd.name AS feed_name, fd.kind AS feed_kind
           FROM clusters c JOIN faces f ON f.id = c.face_id
           JOIN dl.media m ON m.media_id = f.media_id
           LEFT JOIN dl.feeds fd ON fd.key = m.feed_key
           WHERE c.run = ?""",
        (run,),
    ).fetchall()
    groups: dict[int, list] = defaultdict(list)
    for r in rows:
        groups[r["cluster"]].append(r)
    order = sorted((c for c in groups if c >= 0), key=lambda c: -len(groups[c]))

    def thumb(r) -> str:
        data = (faces_dir(config) / r["crop_path"]).read_bytes()
        src = "data:image/jpeg;base64," + base64.b64encode(data).decode()
        title = html.escape(f"face {r['id']} · {r['local_path']} · p={r['prob']:.2f}")
        return f'<img src="{src}" title="{title}" loading="lazy">'

    def section(c: int, members: list, title: str) -> str:
        members = sorted(members, key=lambda r: -r["prob"])
        photos = len({r["media_id"] for r in members})
        feeds = Counter(r["feed_name"] or r["feed_key"] for r in members)
        personal = sum(r["feed_kind"] == "child" for r in members)
        mix = " · ".join(f"{html.escape(k)} {v}" for k, v in feeds.most_common(4))
        extra = len(members) - per_cluster
        more = f"<p class=meta>+{extra} more</p>" if extra > 0 else ""
        return f"""<section><h2>{title}</h2>
<p class=meta>{len(members)} faces in {photos} photos · from personal feeds: {personal} · {mix}</p>
<div class=grid>{"".join(thumb(r) for r in members[:per_cluster])}</div>
{more}</section>"""

    body = "".join(section(c, groups[c], f"Cluster {c}") for c in order)
    if -1 in groups:
        body += section(-1, groups[-1], "Unclustered (noise) — sample")
    page = f"""<!doctype html><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>Face clusters</title><style>{REPORT_CSS}</style><h1>Face clusters — run {run}</h1>
<p>{len(order)} clusters, {len(groups.get(-1, []))} unclustered faces, {len(rows)} faces total.
Hover a face for its file. Clusters are sorted by size; best-matching faces first.</p>{body}"""
    out_path.write_text(page)
    db.close()
    return out_path


NOT_MINE = "-"
NOT_SURE = "?"  # reviewed but undecided: hidden from review lists, not used as a reference


def _now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


def _face_state(db: sqlite3.Connection, face_ids: list[int]) -> dict[int, list | None]:
    """face id -> [person, source], or None if unlabeled."""
    state: dict[int, list | None] = {f: None for f in face_ids}
    ids = list(state)
    for start in range(0, len(ids), 500):  # stay under SQLite's variable limit
        chunk = ids[start : start + 500]
        marks = ",".join("?" * len(chunk))
        sql = f"SELECT face_id, person, source FROM labels WHERE face_id IN ({marks})"
        for fid, person, source in db.execute(sql, chunk):
            state[fid] = [person, source]
    return state


def _log(db: sqlite3.Connection, kind: str, summary: str, before) -> None:
    db.execute(
        "INSERT INTO events (at, kind, summary, before) VALUES (?, ?, ?, ?)",
        (_now(), kind, summary, json.dumps(before)),
    )


def _set_labels(db, rows: list[tuple[int, str]], person: str | None) -> list[int]:
    """Apply (face, source) labels, or remove them when person is None. Cluster-sourced writes
    never overwrite manual labels. Returns the faces that changed."""
    current = _face_state(db, [f for f, _ in rows])
    changed = []
    for face_id, source in rows:
        cur = current.get(face_id)
        if source != "manual" and cur and cur[1] == "manual":
            continue
        if person is None:
            if cur is None:
                continue
            db.execute("DELETE FROM labels WHERE face_id=?", (face_id,))
        else:
            if cur == [person, source]:
                continue
            db.execute(
                "INSERT OR REPLACE INTO labels VALUES (?, ?, ?, ?)",
                (face_id, person, source, _now()),
            )
        changed.append(face_id)
    return changed


def label(
    config: Config,
    person: str,
    *,
    faces: list[int] = (),
    run: str | None = None,
    cluster: int | None = None,
) -> int:
    """Label faces (by id, or a whole cluster of a run). Manual labels beat cluster labels.
    Every call is logged and can be reverted."""
    db = _connect_uri(config)
    rows: list[tuple[int, str]] = [(f, "manual") for f in faces]
    if cluster is not None:
        run = run or latest_run(db)
        members = db.execute(
            "SELECT face_id FROM clusters WHERE run=? AND cluster=?", (run, cluster)
        ).fetchall()
        if not members:
            raise ValueError(f"run {run} has no cluster {cluster}")
        rows += [(m[0], f"cluster:{run}:{cluster}") for m in members]
    before = _face_state(db, [f for f, _ in rows])
    changed = _set_labels(db, rows, person)
    if changed:
        what = f"cluster {cluster}" if cluster is not None else f"{len(changed)} face(s)"
        _log(
            db,
            "cluster" if cluster is not None else "faces",
            f"{what} → {_display(person)}",
            {str(f): before[f] for f in changed},
        )
    db.commit()
    db.close()
    return len(changed)


def unlabel(config: Config, faces: list[int]) -> int:
    db = _connect_uri(config)
    before = _face_state(db, faces)
    changed = _set_labels(db, [(f, "manual") for f in faces], None)
    if changed:
        _log(
            db,
            "faces",
            f"cleared {len(changed)} face label(s)",
            {str(f): before[f] for f in changed},
        )
    db.commit()
    db.close()
    return len(changed)


def unassign_cluster(config: Config, cluster: int, run: str | None = None) -> int:
    """Undo a cluster assignment: remove the cluster-sourced labels of its faces (any run).
    Faces labeled by hand keep their labels."""
    db = _connect_uri(config)
    run = run or latest_run(db)
    faces_ = [
        r[0]
        for r in db.execute(
            "SELECT face_id FROM clusters WHERE run=? AND cluster=?", (run, cluster)
        )
    ]
    before = _face_state(db, faces_)
    targets = [f for f in faces_ if before[f] and before[f][1].startswith("cluster:")]
    for f in targets:
        db.execute("DELETE FROM labels WHERE face_id=?", (f,))
    if targets:
        _log(db, "cluster", f"cluster {cluster} unassigned", {str(f): before[f] for f in targets})
    db.commit()
    db.close()
    return len(targets)


def _display(person: str | None) -> str:
    return {NOT_MINE: "not mine", NOT_SURE: "not sure", None: "cleared"}.get(person, person)


def history(config: Config, limit: int = 200) -> list[dict]:
    db = _connect_uri(config)
    rows = db.execute(
        "SELECT id, at, kind, summary, reverted FROM events ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    db.close()
    return [dict(r) | {"reverted": bool(r["reverted"])} for r in rows]


def revert(config: Config, event_id: int | None = None) -> dict | None:
    """Restore the state before an event (default: the latest one not reverted yet)."""
    db = _connect_uri(config)
    sql = "SELECT * FROM events WHERE reverted = 0"
    row = (
        db.execute(sql + " AND id = ?", (event_id,))
        if event_id is not None
        else db.execute(sql + " ORDER BY id DESC LIMIT 1")
    ).fetchone()
    if row is None:
        db.close()
        return None
    before = json.loads(row["before"])
    if row["kind"] == "photo":
        state = before["state"] if "state" in before else (True if before["present"] else None)
        _write_photo_label(db, before["media"], before["person"], state)
    else:
        for fid, state in before.items():
            if state is None:
                db.execute("DELETE FROM labels WHERE face_id=?", (int(fid),))
            else:
                db.execute(
                    "INSERT OR REPLACE INTO labels VALUES (?, ?, ?, ?)",
                    (int(fid), state[0], state[1], _now()),
                )
    db.execute("UPDATE events SET reverted = 1 WHERE id = ?", (row["id"],))
    db.commit()
    db.close()
    return {"id": row["id"], "summary": row["summary"]}


def photo_faces(config: Config, media_id: str) -> dict:
    """Every detected face in one photo with its label and latest match, for the viewer."""
    db = _connect_uri(config)
    run = latest_match_run(db)
    faces_ = [
        {
            "id": r["id"],
            "bbox": [round(v) for v in (r["x1"], r["y1"], r["x2"], r["y2"])],
            "label": r["label"],
            "matched": r["person"],
            "best": r["best"],
            "margin": None if r["score"] is None else round(r["score"] - r["second"], 3),
        }
        for r in db.execute(
            """SELECT f.id, f.x1, f.y1, f.x2, f.y2, l.person AS label, m.person, m.best, m.score,
                      m.second
               FROM faces f LEFT JOIN labels l ON l.face_id = f.id
               LEFT JOIN matches m ON m.face_id = f.id AND m.run = ?
               WHERE f.media_id = ? AND f.model = ? ORDER BY f.x1""",
            (run, media_id, MODEL),
        )
    ]
    rows = db.execute(
        "SELECT person, present FROM photo_labels WHERE media_id = ? ORDER BY person", (media_id,)
    ).fetchall()
    db.close()
    return {
        "media": media_id,
        "faces": faces_,
        "photo_labels": [p for p, present in rows if present],
        "photo_absent": [p for p, present in rows if not present],
    }


def set_photo_label(config: Config, media_id: str, person: str, state: bool | None) -> None:
    """Decide for a whole photo: True = the child is here (even without a matched face),
    False = not in this photo (a teacher tag or face match is overruled), None = undecided."""
    db = _connect_uri(config)
    row = db.execute(
        "SELECT present FROM photo_labels WHERE media_id=? AND person=?", (media_id, person)
    ).fetchone()
    was = None if row is None else bool(row[0])
    if was != state:
        what = {True: "is here", False: "not in this photo", None: "undecided"}[state]
        _log(
            db,
            "photo",
            f"photo: {person} {what}",
            {"media": media_id, "person": person, "state": was},
        )
        _write_photo_label(db, media_id, person, state)
    db.commit()
    db.close()


def _write_photo_label(db: sqlite3.Connection, media_id: str, person: str, state) -> None:
    if state is None:
        db.execute("DELETE FROM photo_labels WHERE media_id=? AND person=?", (media_id, person))
    else:
        db.execute(
            "INSERT OR REPLACE INTO photo_labels (media_id, person, labeled_at, present) "
            "VALUES (?, ?, ?, ?)",
            (media_id, person, _now(), int(state)),
        )


def children(config: Config, db: sqlite3.Connection) -> list[dict]:
    """The parent's children (from the synced personal feeds), with their canonical names."""
    photos = dict(
        db.execute(
            """SELECT fd.entity_id, count(DISTINCT m.media_id) FROM dl.feeds fd
           LEFT JOIN dl.post_feeds pf ON pf.feed_key = fd.key
           LEFT JOIN dl.media m ON m.post_id = pf.post_id AND m.status = 'downloaded'
           WHERE fd.kind = 'child' GROUP BY 1"""
        ).fetchall()
    )
    return [
        {
            "id": cid,
            "name": config.child_names.get(cid, name),
            "personal_photos": photos.get(cid, 0),
        }
        for cid, name in db.execute(
            "SELECT entity_id, name FROM dl.feeds WHERE kind='child' ORDER BY entity_id"
        )
    ]


def status(config: Config) -> dict:
    db = _connect_uri(config)
    images = db.execute(
        "SELECT count(*) FROM dl.media WHERE status='downloaded' AND type='image'"
    ).fetchone()[0]
    out = {
        "images": images,
        "scanned": db.execute("SELECT count(*) FROM scans WHERE model=?", (MODEL,)).fetchone()[0],
        "faces": db.execute("SELECT count(*) FROM faces").fetchone()[0],
        "cluster_run": db.execute("SELECT max(run) FROM clusters").fetchone()[0],
        "match_run": latest_match_run(db),
        "labels": dict(db.execute("SELECT person, count(*) FROM labels GROUP BY 1").fetchall()),
        "children": children(config, db),
    }
    db.close()
    return out


SUGGEST_MIN = 3  # faces in a child's own photos needed to suggest a cluster
SUGGEST_RATIO = 2.0  # ...and this many times the runner-up


def cluster_overview(config: Config, samples: int = 12) -> dict:
    """Clusters for step 1, with per-child evidence and suggestions.

    Evidence for child C = faces of the cluster that appear in C's personal feed or in posts
    where a teacher tagged C. Personal photos also show friends, so a cluster is suggested only
    if it clearly beats the runner-up.
    """
    db = _connect_uri(config)
    run = db.execute("SELECT max(run) FROM clusters").fetchone()[0]
    kids = children(config, db)
    if run is None:
        db.close()
        return {"run": None, "children": kids, "clusters": [], "suggested": {}}
    own: dict[int, set[str]] = defaultdict(set)  # child id -> media in personal feed / tagged
    for media_id, child_ids in db.execute(
        """SELECT m.media_id, fd.child_ids FROM dl.media m
           JOIN dl.post_feeds pf ON pf.post_id = m.post_id JOIN dl.feeds fd ON fd.key = pf.feed_key
           WHERE fd.kind = 'child'"""
    ):
        for cid in json.loads(child_ids):
            own[cid].add(media_id)
    for media_id, cid in db.execute(
        """SELECT m.media_id, pe.entity_id FROM dl.media m
           JOIN dl.post_entities pe ON pe.post_id = m.post_id WHERE pe.entity_type = 'child'"""
    ):
        own[cid].add(media_id)

    members: dict[int, list] = defaultdict(list)
    for r in db.execute(
        """SELECT c.cluster, c.prob, f.id, f.media_id, l.person, l.source
           FROM clusters c JOIN faces f ON f.id = c.face_id
           LEFT JOIN labels l ON l.face_id = f.id
           WHERE c.run = ? AND c.cluster >= 0""",
        (run,),
    ):
        members[r["cluster"]].append(r)

    clusters = []
    for c, rows in members.items():
        rows.sort(key=lambda r: -r["prob"])
        labels = Counter(r["person"] for r in rows if r["person"])
        clusters.append(
            {
                "id": c,
                "size": len(rows),
                "photos": len({r["media_id"] for r in rows}),
                "samples": [r["id"] for r in rows[:samples]],
                "evidence": {
                    k["name"]: sum(r["media_id"] in own[k["id"]] for r in rows) for k in kids
                },
                "labels": dict(labels),
                "unlabeled": sum(r["person"] is None for r in rows),
                "manual": sum(r["source"] == "manual" for r in rows),
            }
        )
    flags = {
        r["cluster"]: {"person": r["person"], "median": r["median"]}
        for r in db.execute(
            """SELECT cluster, person, median FROM match_flags
               WHERE run = (SELECT max(run) FROM matches) AND cluster_run = ?""",
            (run,),
        )
    }
    db.close()
    for cl in clusters:
        cl["looks_like"] = flags.get(cl["id"])
    suggested = {}
    for k in kids:
        name = k["name"]
        if any(cl["labels"].get(name) for cl in clusters):
            continue  # the parent has already chosen for this child
        ranked = sorted(clusters, key=lambda cl: -cl["evidence"][name])
        if not ranked:
            continue
        top = ranked[0]["evidence"][name]
        runner = ranked[1]["evidence"][name] if len(ranked) > 1 else 0
        free = not any(v > ranked[0]["size"] / 2 for v in ranked[0]["labels"].values())
        if top >= SUGGEST_MIN and top >= SUGGEST_RATIO * runner and free:
            suggested[name] = ranked[0]["id"]
    return {"run": run, "children": kids, "clusters": clusters, "suggested": suggested}


def latest_match_run(db: sqlite3.Connection) -> str | None:
    return db.execute("SELECT max(run) FROM matches").fetchone()[0]


def review_data(config: Config, params: MatchParams, near_band: float = 0.08) -> dict:
    """Everything the review UI shows, for the latest match run."""
    db = _connect_uri(config)
    run = latest_match_run(db)
    if run is None:
        db.close()
        raise ValueError("no match run yet; run `faces match`")
    rows = db.execute(
        """SELECT mt.face_id, mt.person, mt.best, mt.score, mt.second, mt.in_class,
                  l.person AS label, f.media_id, f.x1, f.y1, f.x2, f.y2, md.local_path
           FROM matches mt JOIN faces f ON f.id = mt.face_id
           LEFT JOIN labels l ON l.face_id = mt.face_id
           LEFT JOIN dl.media md ON md.media_id = f.media_id
           WHERE mt.run = ?""",
        (run,),
    ).fetchall()
    kids = sorted({r["best"] for r in rows if r["best"] != NOT_MINE})
    out = {
        k: {"new": [], "near": [], "unsure": [], "tagged": [], "photos": set(), "settled": 0}
        for k in kids
    }
    # Who is already accounted for in each photo, and by which face (None = photo-level mark).
    # A child counts once per photo, so other faces there can't change the outcome for them.
    present: dict[tuple[str, str], int | None] = {}
    for r in rows:
        who = r["label"] if r["label"] not in (None, NOT_MINE, NOT_SURE) else r["person"]
        if who:
            present.setdefault((r["media_id"], who), r["face_id"])
    for media_id, person in db.execute("SELECT media_id, person FROM photo_labels WHERE present=1"):
        present[(media_id, person)] = None
    for r in rows:
        if r["person"] in out:
            out[r["person"]]["photos"].add(r["media_id"])
        if r["best"] not in out or (r["label"] is not None and r["label"] != NOT_SURE):
            continue
        holder = present.get((r["media_id"], r["best"]), r["face_id"])
        if holder != r["face_id"]:
            out[r["best"]]["settled"] += 1
            continue
        margin = r["score"] - r["second"]
        needed = params.margin if r["in_class"] else params.margin_outside
        item = {
            "id": r["face_id"],
            "kid": r["best"],
            "margin": round(margin, 3),
            "score": round(r["score"], 3),
            "inside": bool(r["in_class"]),
            "slack": round(margin - needed, 3),
            "media": r["media_id"],
            "path": r["local_path"],
            "bbox": [round(v) for v in (r["x1"], r["y1"], r["x2"], r["y2"])],
        }
        if r["label"] == NOT_SURE:
            out[r["best"]]["unsure"].append(item)
        elif r["person"] == r["best"]:
            out[r["best"]]["new"].append(item)
        elif r["score"] >= params.floor and margin >= needed - near_band:
            out[r["best"]]["near"].append(item)
    # Photos a teacher tagged with a child but with no face of theirs found: Remini tags every
    # photo of a multi-photo post, so the parent decides per photo ("is here" / "not in it").
    name_of = {k["id"]: k["name"] for k in children(config, db)}
    decided = {(m, p) for m, p in db.execute("SELECT media_id, person FROM photo_labels")}
    seen = set()
    for r in db.execute(
        """SELECT m.media_id, m.local_path, pe.entity_id, s.n_faces, p.first_time_created
           FROM dl.media m JOIN dl.posts p ON p.post_id = m.post_id
           JOIN dl.post_entities pe ON pe.post_id = m.post_id AND pe.entity_type = 'child'
           JOIN scans s ON s.media_id = m.media_id
           WHERE m.type = 'image' AND m.status = 'downloaded'
           ORDER BY p.first_time_created, m.media_id"""
    ):
        kid = name_of.get(r["entity_id"])
        key = (r["media_id"], kid)
        if kid not in out or key in present or key in decided or key in seen:
            continue
        seen.add(key)
        out[kid]["tagged"].append(
            {
                "kind": "photo",
                "id": f"p:{r['media_id']}",
                "kid": kid,
                "media": r["media_id"],
                "path": r["local_path"],
                "faces": r["n_faces"],
                "bbox": None,
                "margin": 0.0,
                "inside": True,
                "slack": 0.0,
            }
        )
    labeled = Counter(p for (p,) in db.execute("SELECT person FROM labels"))
    flags_now = [
        dict(r)
        for r in db.execute(
            "SELECT cluster, person, median, faces FROM match_flags WHERE run = ?", (run,)
        )
    ]
    for (media_id, person), _face in present.items():
        if person in out:
            out[person]["photos"].add(media_id)
    db.close()
    for k in kids:
        out[k]["new"].sort(key=lambda i: i["slack"])
        out[k]["near"].sort(key=lambda i: -i["slack"])
        out[k]["unsure"].sort(key=lambda i: -i["slack"])
        out[k]["photos"] = len(out[k]["photos"])
    return {
        "run": run,
        "kids": kids,
        "lists": out,
        "flags": flags_now,
        "labeled": dict(labeled),
        "params": {
            "floor": params.floor,
            "margin": params.margin,
            "margin_outside": params.margin_outside,
        },
    }


def latest_run(db: sqlite3.Connection) -> str:
    row = db.execute("SELECT max(run) FROM clusters").fetchone()
    if not row or not row[0]:
        raise ValueError("no clustering run yet; run `faces cluster`")
    return row[0]


@dataclass
class MatchParams:
    k: int = 5  # neighbours averaged per reference group
    floor: float = 0.30  # minimum similarity to the child at all
    margin: float = -0.02  # in the child's own feeds: must beat the best competitor by this
    margin_outside: float = 0.10  # in other feeds (other classrooms) the bar is higher
    suspicious: float = 0.45  # unlabeled cluster this close to a child: flag it, don't use it
    cross_child: float = 0.15  # two children in one photo: drop the weaker if this far behind
    # Faces sharing a photo with a labeled child are not that child (one face per photo), and
    # are taken as "not mine" unless they look a lot like another of the children.
    implicit_negatives: bool = True
    implicit_guard: float = 0.45
    min_score: float = 0.6
    min_face: int = 32  # matching is more forgiving than clustering


def _knn_loo(X: np.ndarray, ref_rows: np.ndarray, k: int) -> np.ndarray:
    """Mean of the top-k cosine similarities of every row of X to the rows `ref_rows`,
    never counting a face's similarity to itself (leave-one-out for reference faces)."""
    sims = X @ X[ref_rows].T
    sims[ref_rows, np.arange(len(ref_rows))] = -1.0
    kk = max(1, min(k, len(ref_rows) - 1))
    return np.partition(sims, -kk, axis=1)[:, -kk:].mean(axis=1)


def match(config: Config, params: MatchParams) -> tuple[str, dict]:
    """Score every face for each labeled child against everyone it could be confused with.

    score  = kNN similarity to the child's labeled faces
    second = best competitor: another child, faces labeled "not mine", or any classmate
             cluster from the latest clustering run (clusters without labeled faces)
    A face is the child if score >= floor and score - second >= margin, where the margin is
    higher outside the child's own feeds (personal feed + the classrooms Remini lists for
    the child, refreshed by every sync). Human labels always win; a child is matched at most
    once per photo.
    """
    db = _connect_uri(config)
    _ensure_match_columns(db)
    faces = db.execute(
        """SELECT id, media_id, embedding FROM faces
           WHERE model = ? AND det_score >= ? AND min(x2 - x1, y2 - y1) >= ?""",
        (MODEL, params.min_score, params.min_face),
    ).fetchall()
    ids = np.array([f["id"] for f in faces])
    media = [f["media_id"] for f in faces]
    X = np.stack([np.frombuffer(f["embedding"], dtype=np.float32) for f in faces])
    index = {int(fid): i for i, fid in enumerate(ids)}

    labels = {
        r["face_id"]: r["person"]
        for r in db.execute("SELECT face_id, person FROM labels WHERE person != ?", (NOT_SURE,))
    }
    groups: dict[str, list[int]] = defaultdict(list)
    for fid, person in labels.items():
        if fid in index:
            groups[person].append(index[fid])
    kids = sorted(p for p in groups if p != NOT_MINE)
    if not kids:
        raise ValueError("no labeled faces; use `faces label` first")
    kid_rows = {k: np.array(groups[k]) for k in kids}
    S = np.stack([_knn_loo(X, kid_rows[k], params.k) for k in kids], axis=1)  # (faces, kids)

    # Competitors: "not mine" faces and classmate clusters. A cluster that looks like one of
    # the children is flagged instead (it may be an unlabeled part of that child).
    run = latest_run(db)
    members: dict[int, list[int]] = defaultdict(list)
    for fid, c in db.execute(
        "SELECT face_id, cluster FROM clusters WHERE run=? AND cluster>=0", (run,)
    ):
        if fid in index:
            members[c].append(index[fid])
    competitors, flagged = [], []
    # A cluster competes with its faces minus those labeled as one of the children ("not mine"
    # labels inside it only confirm it's a classmate). Too little left: it was the child's own.
    child_labeled = {index[f] for f, p in labels.items() if p in kids and f in index}
    not_mine = {index[f] for f, p in labels.items() if p == NOT_MINE and f in index}
    for c, rows in members.items():
        if len(child_labeled & set(rows)) * 2 >= len(rows):
            continue  # mostly a child's own labeled faces: that child's group, not a classmate
        rows = [r for r in rows if r not in child_labeled]
        if len(rows) < max(3, params.k):
            continue
        confirmed_other = len(not_mine & set(rows)) >= 2  # a human said these aren't mine
        rows = np.array(rows)
        closeness = {k: float(np.median(S[rows, j])) for j, k in enumerate(kids)}
        kid, value = max(closeness.items(), key=lambda kv: kv[1])
        if value >= params.suspicious and not confirmed_other:
            flagged.append(
                {"cluster": c, "looks_like": kid, "median": round(value, 3), "faces": len(rows)}
            )
        else:
            competitors.append(rows)
    if groups.get(NOT_MINE):
        competitors.append(np.array(groups[NOT_MINE]))
    implicit = (
        _implicit_negatives(labels, index, media, kids, S, params)
        if params.implicit_negatives
        else []
    )
    if implicit:
        competitors.append(np.array(implicit))
    impostor = (
        np.max(np.stack([_knn_loo(X, rows, params.k) for rows in competitors], axis=1), axis=1)
        if competitors
        else np.full(len(X), -1.0)
    )

    # Which children belong to the feeds each photo appears in.
    child_id = {name: cid for cid, name in config.child_names.items()}
    feeds_of: dict[str, set[int]] = defaultdict(set)
    for media_id, child_ids in db.execute(
        """SELECT m.media_id, fd.child_ids FROM dl.media m
           JOIN dl.post_feeds pf ON pf.post_id = m.post_id
           JOIN dl.feeds fd ON fd.key = pf.feed_key"""
    ):
        feeds_of[media_id].update(json.loads(child_ids))

    run_id = dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    decisions = []  # (face_idx, person, best_kid, score, second, in_class)
    for i in range(len(X)):
        best = None
        for j, kid in enumerate(kids):
            others = [S[i, o] for o in range(len(kids)) if o != j]
            second = max([impostor[i], *others])
            cid = child_id.get(kid)
            inside = cid is None or cid in feeds_of.get(media[i], set())
            needed = params.margin if inside else params.margin_outside
            cand = (S[i, j] - second, kid, float(S[i, j]), float(second), inside, needed)
            if best is None or cand[0] > best[0]:
                best = cand
        margin, kid, score, second, inside, needed = best
        ok = score >= params.floor and margin >= needed
        decisions.append([i, kid if ok else None, kid, score, second, inside])

    # Human labels are ground truth; then at most one face per child per photo.
    for d in decisions:
        fid = int(ids[d[0]])
        if fid in labels:
            d[1] = None if labels[fid] == NOT_MINE else labels[fid]
    best_in_photo: dict[tuple[str, str], list] = {}
    for d in decisions:
        if d[1] is None:
            continue
        key = (media[d[0]], d[1])
        cur = best_in_photo.get(key)
        rank = (int(ids[d[0]]) in labels, d[3] - d[4])
        if cur is None or rank > (int(ids[cur[0]]) in labels, cur[3] - cur[4]):
            if cur is not None:
                cur[1] = None
            best_in_photo[key] = d
        else:
            d[1] = None

    # Two different children in one photo is rare (different classrooms): if both are matched
    # by face and one is far weaker, keep only the stronger. Human labels are never dropped.
    by_photo: dict[str, list] = defaultdict(list)
    for (m, _kid), d in best_in_photo.items():
        if d[1] is not None:
            by_photo[m].append(d)
    for ds in by_photo.values():
        if len(ds) < 2:
            continue
        top = max(d[3] - d[4] for d in ds)
        for d in ds:
            if int(ids[d[0]]) not in labels and (d[3] - d[4]) < top - params.cross_child:
                d[1] = None

    db.executemany(
        "INSERT INTO match_flags VALUES (?, ?, ?, ?, ?, ?)",
        [(run_id, run, f["cluster"], f["looks_like"], f["median"], f["faces"]) for f in flagged],
    )
    db.executemany(
        "INSERT INTO matches (run, face_id, person, best, score, second, in_class) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        [(run_id, int(ids[i]), p, b, sc, se, int(ins)) for i, p, b, sc, se, ins in decisions],
    )
    db.commit()
    counts = Counter(d[1] for d in decisions if d[1])
    photos = {k: len({media[d[0]] for d in decisions if d[1] == k}) for k in kids}
    own = {}
    for j, kid in enumerate(kids):
        rows = kid_rows[kid]
        others = np.max(np.delete(S[rows], j, axis=1), axis=1) if len(kids) > 1 else -1.0
        m = S[rows, j] - np.maximum(impostor[rows], others)
        own[kid] = {
            "labeled_margin_p05": round(float(np.percentile(m, 5)), 3),
            "labeled_margin_median": round(float(np.median(m)), 3),
        }
    db.close()
    return run_id, {
        "params": {
            "floor": params.floor,
            "margin": params.margin,
            "margin_outside": params.margin_outside,
        },
        "competitor_groups": len(competitors),
        "implicit_negatives": len(implicit),
        "flagged_clusters": flagged,
        "labeled": {p: len(v) for p, v in groups.items()},
        "labeled_faces": own,
        "faces_matched": dict(counts),
        "photos_matched": photos,
    }


def _implicit_negatives(labels, index, media, kids, S, params) -> list[int]:
    """Rows of unlabeled faces in photos where a child's face is labeled: not that child, and
    "not mine" unless their score for any other child reaches implicit_guard."""
    in_photo: dict[str, set[str]] = defaultdict(set)
    for fid, person in labels.items():
        if person in kids and fid in index:
            in_photo[media[index[fid]]].add(person)
    labeled_rows = {index[f] for f in labels if f in index}
    out = []
    for i, m in enumerate(media):
        present = in_photo.get(m)
        if not present or i in labeled_rows:
            continue
        others = [j for j, k in enumerate(kids) if k not in present]
        if all(S[i, j] < params.implicit_guard for j in others):
            out.append(i)
    return out


def _ensure_match_columns(db: sqlite3.Connection) -> None:
    cols = {r[1] for r in db.execute("PRAGMA table_info(matches)")}
    if "in_class" not in cols:
        db.execute("ALTER TABLE matches ADD COLUMN in_class INTEGER")


def match_report(
    config: Config, run: str, out_path: Path, params: MatchParams, flagged: list[dict] = ()
) -> Path:
    """Per child: new matches (weakest first), near misses, and clusters that look like them."""
    db = _connect_uri(config)
    rows = db.execute(
        """SELECT mt.*, mt.score - mt.second AS margin, f.crop_path, f.media_id,
                  l.person AS labeled, md.local_path
           FROM matches mt JOIN faces f ON f.id = mt.face_id
           LEFT JOIN labels l ON l.face_id = mt.face_id
           JOIN dl.media md ON md.media_id = f.media_id
           WHERE mt.run = ?""",
        (run,),
    ).fetchall()

    def thumb(r) -> str:
        data = (faces_dir(config) / r["crop_path"]).read_bytes()
        src = "data:image/jpeg;base64," + base64.b64encode(data).decode()
        where = "" if r["in_class"] else " · out"
        return (
            f'<figure><img src="{src}" title="{html.escape(r["local_path"])}" loading="lazy">'
            f"<figcaption>#{r['face_id']} · {r['margin']:+.2f}{where}</figcaption></figure>"
        )

    def needed(r) -> float:
        return params.margin if r["in_class"] else params.margin_outside

    body = ""
    for person in sorted({r["best"] for r in rows}):
        new = sorted(
            (r for r in rows if r["person"] == person and r["labeled"] is None),
            key=lambda r: r["margin"] - needed(r),
        )
        near = sorted(
            (
                r
                for r in rows
                if r["person"] is None
                and r["best"] == person
                and r["labeled"] is None
                and r["score"] >= params.floor
                and r["margin"] >= needed(r) - 0.08
            ),
            key=lambda r: needed(r) - r["margin"],
        )
        labeled = sum(r["labeled"] == person for r in rows)
        photos = len({r["media_id"] for r in rows if r["person"] == person})
        look = [f for f in flagged if f["looks_like"] == person]
        look_html = ""
        if look:
            look_html = "<h3>Unlabeled clusters that look like " + html.escape(person) + "</h3>"
            for f in look:
                faces_in = db.execute(
                    """SELECT f.id AS face_id, f.crop_path, md.local_path, 1 AS in_class,
                              c.prob AS margin
                       FROM clusters c JOIN faces f ON f.id = c.face_id
                       JOIN dl.media md ON md.media_id = f.media_id
                       WHERE c.run = (SELECT max(run) FROM clusters) AND c.cluster = ?
                       ORDER BY c.prob DESC LIMIT 16""",
                    (f["cluster"],),
                ).fetchall()
                look_html += (
                    f"<p class=meta>cluster {f['cluster']}: {f['faces']} faces, "
                    f"median similarity {f['median']:.2f} — label it with "
                    f"<code>faces label --cluster {f['cluster']} --name …</code></p>"
                    f"<div class=grid>{''.join(map(thumb, faces_in))}</div>"
                )
        body += f"""<section><h2>{html.escape(person)}</h2>
<p class=meta>{labeled} labeled faces · {len(new)} new matches · {photos} photos in total</p>
<h3>New matches, weakest first ({len(new)})</h3><div class=grid>{"".join(map(thumb, new))}</div>
<h3>Near misses ({len(near)})</h3><div class=grid>{"".join(map(thumb, near))}</div>
{look_html}</section>"""
    page = f"""<!doctype html><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>Face matches</title><style>{REPORT_CSS}
figure {{ margin: 0 }} figcaption {{ font-size: 11px; color: var(--mute); text-align: center }}
h3 {{ font-size: 13px; margin: 12px 0 6px }}</style>
<h1>Face matches — run {run}</h1>
<p>Under each face: face id and its margin over the closest competitor (another child, a
classmate cluster, or faces marked "not mine"). Needed: {params.margin:+.2f} in the child's own
feeds, {params.margin_outside:+.2f} elsewhere (marked "out"). Correct mistakes with
<code>remini-dl faces label --face ID --name NAME</code> (or <code>--name -</code>).</p>
{body}"""
    out_path.write_text(page)
    db.close()
    return out_path


REPORT_CSS = """
:root { color-scheme: light dark; --bg: #fafafa; --fg: #222; --card: #fff; --mute: #777;
        --line: #ddd }
@media (prefers-color-scheme: dark) {
  :root { --bg: #161616; --fg: #eee; --card: #222; --mute: #999; --line: #333 } }
body { font: 14px/1.4 system-ui; background: var(--bg); color: var(--fg); max-width: 1100px;
       margin: 0 auto; padding: 16px }
section { background: var(--card); border: 1px solid var(--line); border-radius: 10px;
          padding: 12px 14px; margin: 12px 0 }
h2 { font-size: 16px; margin: 0 0 2px }
.meta { color: var(--mute); font-size: 12px; margin: 2px 0 8px }
.grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(80px, 1fr)); gap: 4px }
img { width: 100%; aspect-ratio: 1; border-radius: 6px; display: block }
"""


def _connect_uri(config: Config) -> sqlite3.Connection:
    # ATTACH with a file: URI needs URI filenames enabled on the main connection.
    faces_dir(config).mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(f"file:{config.state_dir / 'faces.sqlite'}", uri=True)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA)
    cols = {r[1] for r in db.execute("PRAGMA table_info(photo_labels)")}
    if "present" not in cols:  # databases from before "not in this photo" existed
        db.execute("ALTER TABLE photo_labels ADD COLUMN present INTEGER NOT NULL DEFAULT 1")
    db.execute("ATTACH DATABASE ? AS dl", (f"file:{config.db_path.resolve()}?mode=ro",))
    return db
