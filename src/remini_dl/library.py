"""Export photos/videos showing my children into a curated, dated library folder.

A media file is exported when one of my children is face-matched in it (latest `faces match`
run, if the faces extra has been used) or tagged in the Remini post. Copies are tagged with
everyone found, so the library needs no per-child folders. Like downloads, an export is never
repeated: a copy deleted from the library stays deleted; if more children are found later, the
existing copy is re-tagged in place.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import logging
import shutil
import sqlite3
from collections import Counter, defaultdict
from pathlib import Path, PurePosixPath

from remini_dl.annotate import Annotator
from remini_dl.config import Config
from remini_dl.staging import edit_in_place, new_staging_file, publish
from remini_dl.store import Store, now_iso

log = logging.getLogger(__name__)

EXPORT_TYPES = ("image", "video")


def face_matches(config: Config) -> dict[str, set[str]]:
    """media_id -> children matched by face in the latest match run, plus photo-level labels
    (empty if faces were never run)."""
    path = config.state_dir / "faces.sqlite"
    if not path.exists():
        return {}
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        run = db.execute("SELECT max(run) FROM matches").fetchone()[0]
        rows = db.execute(
            """SELECT f.media_id, m.person FROM matches m JOIN faces f ON f.id = m.face_id
               WHERE m.run = ? AND m.person IS NOT NULL""",
            (run,),
        ).fetchall()
        # children marked present in a photo even though no face matched them
        with contextlib.suppress(sqlite3.OperationalError):
            rows += db.execute("SELECT media_id, person FROM photo_labels").fetchall()
    except sqlite3.OperationalError:  # faces DB without match tables yet
        return {}
    finally:
        db.close()
    out: dict[str, set[str]] = defaultdict(set)
    for media_id, person in rows:
        out[media_id].add(person)
    return out


def library_relpath(row, name: str, template: str) -> PurePosixPath:
    when = dt.datetime.fromisoformat(row["resolved_datetime"]) if row["resolved_datetime"] else None
    day = when.date() if when else dt.date.fromisoformat(row["first_event_date"])
    path = PurePosixPath(
        template.format(yyyy=f"{day:%Y}", mm=f"{day:%m}", date=day.isoformat(), name=name)
    )
    if path.is_absolute() or ".." in path.parts:
        raise ValueError(f"library_layout produced an unsafe path: {path}")
    return path


def export(config: Config, store: Store, *, dry_run: bool = False) -> Counter:
    if config.library_dir is None:
        raise ValueError("library_dir is not configured")
    if not dry_run and not config.library_dir.is_dir():
        raise FileNotFoundError(f"library_dir {config.library_dir} does not exist (mounted?)")

    matched = face_matches(config)
    annotator = Annotator(store, config)
    done = {r["media_id"]: r for r in store.db.execute("SELECT * FROM exports").fetchall()}
    stats = Counter()
    for row in store.downloaded_media(only_untagged=False):
        if row["type"] not in EXPORT_TYPES:
            continue
        ctx = annotator.context(row)
        people = sorted(set(ctx["children"]) | matched.get(row["media_id"], set()))
        if not people:
            continue
        stats["eligible"] += 1
        previous = done.get(row["media_id"])
        if previous is not None:
            dest = config.library_dir / previous["path"]
            if json.loads(previous["people"]) == people:
                stats["unchanged"] += 1
                continue
            if not dest.exists():
                stats["deleted_by_user"] += 1  # never re-export
                continue
            stats["retagged"] += 1
            if not dry_run:
                with edit_in_place(dest, config.state_dir) as local:
                    _tag(annotator, local, row, ctx, people)
                store.db.execute(
                    "UPDATE exports SET people=?, updated_at=? WHERE media_id=?",
                    (json.dumps(people), now_iso(), row["media_id"]),
                )
            continue

        src = config.out_dir / row["local_path"]
        if not src.exists():
            stats["missing_source"] += 1
            continue
        rel = library_relpath(row, src.name, config.library_layout)
        stats["exported"] += 1
        stats.update(f"with {p}" for p in people)
        if dry_run:
            continue
        dest = config.library_dir / rel
        local = new_staging_file(config.state_dir, src.suffix)
        try:
            shutil.copyfile(src, local)
            _tag(annotator, local, row, ctx, people)
            publish(local, dest)
        finally:
            local.unlink(missing_ok=True)
        now = now_iso()
        store.db.execute(
            "INSERT INTO exports VALUES (?, ?, ?, ?, ?)",
            (row["media_id"], rel.as_posix(), json.dumps(people), now, now),
        )
    return stats


def _tag(annotator: Annotator, path: Path, row, ctx: dict, people: list[str]) -> None:
    ann = annotator.annotate(path, row, {**ctx, "children": people})
    if ann.error:
        raise RuntimeError(f"{row['media_id']}: tagging the library copy failed: {ann.error}")
