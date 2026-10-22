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
import datetime as dt
import html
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
CREATE TABLE IF NOT EXISTS matches (
    run     TEXT NOT NULL,
    face_id INTEGER NOT NULL,
    person  TEXT,                       -- NULL = no confident match
    best    TEXT NOT NULL,              -- closest candidate, even if below threshold
    score   REAL NOT NULL,
    second  REAL NOT NULL,
    PRIMARY KEY (run, face_id)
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
    run = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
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


def label(
    config: Config,
    person: str,
    *,
    faces: list[int] = (),
    run: str | None = None,
    cluster: int | None = None,
) -> int:
    """Label faces (by id, or a whole cluster of a run). Manual labels beat cluster labels."""
    db = _connect_uri(config)
    now = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    rows: list[tuple[int, str]] = [(f, "manual") for f in faces]
    if cluster is not None:
        run = run or latest_run(db)
        members = db.execute(
            "SELECT face_id FROM clusters WHERE run=? AND cluster=?", (run, cluster)
        ).fetchall()
        if not members:
            raise ValueError(f"run {run} has no cluster {cluster}")
        rows += [(m[0], f"cluster:{run}:{cluster}") for m in members]
    n = 0
    for face_id, source in rows:
        if source != "manual":
            existing = db.execute(
                "SELECT source FROM labels WHERE face_id=?", (face_id,)
            ).fetchone()
            if existing and existing[0] == "manual":
                continue
        db.execute(
            "INSERT OR REPLACE INTO labels VALUES (?, ?, ?, ?)", (face_id, person, source, now)
        )
        n += 1
    db.commit()
    db.close()
    return n


def latest_run(db: sqlite3.Connection) -> str:
    row = db.execute("SELECT max(run) FROM clusters").fetchone()
    if not row or not row[0]:
        raise ValueError("no clustering run yet; run `faces cluster`")
    return row[0]


@dataclass
class MatchParams:
    k: int = 5  # neighbours averaged per person
    threshold: float | None = None  # None = use the calibrated suggestion
    margin: float = 0.05  # best must beat the runner-up by this much
    min_score: float = 0.6
    min_face: int = 32  # matching is more forgiving than clustering


def _knn_scores(X: np.ndarray, ref: np.ndarray, k: int, exclude_self: np.ndarray | None):
    """Mean of the top-k cosine similarities of each row of X to `ref`."""
    sims = X @ ref.T
    if exclude_self is not None:  # leave-one-out for faces that are themselves references
        sims[exclude_self[:, 0], exclude_self[:, 1]] = -1.0
    k = min(k, ref.shape[0] - (1 if exclude_self is not None else 0))
    top = np.sort(sims, axis=1)[:, -k:]
    return top.mean(axis=1)


def match(config: Config, params: MatchParams) -> tuple[str, dict]:
    db = _connect_uri(config)
    faces = db.execute(
        """SELECT id, embedding FROM faces
           WHERE model = ? AND det_score >= ? AND min(x2 - x1, y2 - y1) >= ?""",
        (MODEL, params.min_score, params.min_face),
    ).fetchall()
    ids = np.array([f["id"] for f in faces])
    X = np.stack([np.frombuffer(f["embedding"], dtype=np.float32) for f in faces])
    index = {fid: i for i, fid in enumerate(ids)}
    labels = db.execute("SELECT face_id, person FROM labels").fetchall()
    people: dict[str, list[int]] = defaultdict(list)
    for lab in labels:
        if lab["face_id"] in index:
            people[lab["person"]].append(index[lab["face_id"]])
    kids = sorted(p for p in people if p != NOT_MINE)
    if not kids:
        raise ValueError("no labeled faces; use `faces label` first")

    names = kids + ([NOT_MINE] if people.get(NOT_MINE) else [])
    scores = np.zeros((len(X), len(names)), dtype=np.float32)
    for j, name in enumerate(names):
        ref_rows = np.array(people[name])
        # positions (i, column-in-ref) where face i *is* reference r: excluded from its own score
        self_pos = np.array([(i, r) for r, i in enumerate(ref_rows)])
        scores[:, j] = _knn_scores(X, X[ref_rows], params.k, self_pos)

    # Calibration: labeled faces vs everything clustered but unlabeled (mostly classmates).
    run = latest_run(db)
    clustered = {
        r[0]
        for r in db.execute("SELECT face_id FROM clusters WHERE run=? AND cluster >= 0", (run,))
    }
    labeled = {lab["face_id"] for lab in labels}
    others = np.array([index[f] for f in clustered - labeled if f in index])
    calib = {}
    for j, name in enumerate(kids):
        own = scores[np.array(people[name]), j]
        foreign = scores[others, j] if len(others) else np.array([0.0])
        calib[name] = {
            "own_p05": float(np.percentile(own, 5)),
            "own_median": float(np.median(own)),
            "others_p99": float(np.percentile(foreign, 99)),
            "others_max": float(foreign.max()),
        }
    # Just above what unlabeled classmates reach, but never above most of the kid's own faces.
    # Reviewed: this came out ~0.04 too permissive (0.37 vs 0.41), hence the configured default.
    suggested = max(c["others_p99"] for c in calib.values()) + 0.02
    suggested = min(suggested, min(c["own_p05"] for c in calib.values()))
    threshold = suggested if params.threshold is None else params.threshold

    order = np.argsort(-scores, axis=1)
    best_j, second_j = order[:, 0], order[:, 1] if len(names) > 1 else order[:, 0]
    best = scores[np.arange(len(X)), best_j]
    second = scores[np.arange(len(X)), second_j] if len(names) > 1 else np.zeros(len(X))
    run_id = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    out, counts = [], Counter()
    label_of = {lab["face_id"]: lab["person"] for lab in labels}
    for i, fid in enumerate(ids):
        name = names[best_j[i]]
        if int(fid) in label_of:  # a human label is ground truth, whatever the score
            person = label_of[int(fid)]
            person = None if person == NOT_MINE else person
        else:
            ok = name != NOT_MINE and best[i] >= threshold and best[i] - second[i] >= params.margin
            person = name if ok else None
        out.append((run_id, int(fid), person, name, float(best[i]), float(second[i])))
        if person:
            counts[person] += 1
    db.executemany("INSERT INTO matches VALUES (?, ?, ?, ?, ?, ?)", out)
    db.commit()
    photos = {
        r[0]: r[1]
        for r in db.execute(
            """SELECT m.person, count(DISTINCT f.media_id) FROM matches m
               JOIN faces f ON f.id = m.face_id WHERE m.run=? AND m.person IS NOT NULL
               GROUP BY 1""",
            (run_id,),
        )
    }
    db.close()
    return run_id, {
        "threshold": round(threshold, 3),
        "calibrated_suggestion": round(suggested, 3),
        "calibration": {k: {m: round(v, 3) for m, v in c.items()} for k, c in calib.items()},
        "faces_matched": dict(counts),
        "photos_matched": photos,
        "labeled": {p: len(v) for p, v in people.items()},
    }


def match_report(config: Config, run: str, out_path: Path, threshold: float) -> Path:
    """Per child: new matches (weakest first) and near misses, with face ids for corrections."""
    db = _connect_uri(config)
    rows = db.execute(
        """SELECT mt.*, f.crop_path, f.media_id, l.person AS labeled, md.local_path
           FROM matches mt JOIN faces f ON f.id = mt.face_id
           LEFT JOIN labels l ON l.face_id = mt.face_id
           JOIN dl.media md ON md.media_id = f.media_id
           WHERE mt.run = ?""",
        (run,),
    ).fetchall()

    def thumb(r) -> str:
        data = (faces_dir(config) / r["crop_path"]).read_bytes()
        src = "data:image/jpeg;base64," + base64.b64encode(data).decode()
        title = html.escape(f"{r['local_path']}")
        return (
            f'<figure><img src="{src}" title="{title}" loading="lazy">'
            f"<figcaption>#{r['face_id']} · {r['score']:.2f}</figcaption></figure>"
        )

    body = ""
    for person in sorted({r["best"] for r in rows} - {NOT_MINE}):
        new = sorted(
            (r for r in rows if r["person"] == person and r["labeled"] is None),
            key=lambda r: r["score"],
        )
        near = sorted(
            (
                r
                for r in rows
                if r["person"] is None
                and r["best"] == person
                and r["score"] >= threshold - 0.08
                and r["labeled"] is None
            ),
            key=lambda r: -r["score"],
        )
        labeled = sum(r["labeled"] == person for r in rows)
        photos = len({r["media_id"] for r in rows if r["person"] == person})
        body += f"""<section><h2>{html.escape(person)}</h2>
<p class=meta>{labeled} labeled faces · {len(new)} new matches · {photos} photos in total</p>
<h3>New matches, weakest first ({len(new)})</h3><div class=grid>{"".join(map(thumb, new))}</div>
<h3>Near misses, just below {threshold:.2f} ({len(near)})</h3>
<div class=grid>{"".join(map(thumb, near))}</div></section>"""
    page = f"""<!doctype html><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>Face matches</title><style>{REPORT_CSS}
figure {{ margin: 0 }} figcaption {{ font-size: 11px; color: var(--mute); text-align: center }}
h3 {{ font-size: 13px; margin: 12px 0 6px }}</style>
<h1>Face matches — run {run}</h1>
<p>Threshold {threshold:.2f}. Numbers under faces are face ids and scores; correct mistakes with
<code>remini-dl faces label --face ID --name NAME</code>
(or <code>--name -</code> for "not my child").</p>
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
    db.execute("ATTACH DATABASE ? AS dl", (f"file:{config.db_path.resolve()}?mode=ro",))
    return db
