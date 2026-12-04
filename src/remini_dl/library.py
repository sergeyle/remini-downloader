"""Export photos/videos showing my children into a curated, dated library folder.

Who is in a file:
- videos: always exported (not face-scanned), with the children the teacher tagged;
- face-scanned photos: children whose face matched or who were marked "is here". A teacher's
  tag alone does not count: Remini tags every photo of a multi-photo post with the child,
  including the photos the child isn't in;
- photos never face-scanned (faces extra unused): the teacher's tags, as the best evidence.
"Not in this photo" always wins. Copies are tagged with everyone found, so the library needs
no per-child folders. An export is never repeated: a copy deleted from the library stays
deleted; if more children are found later, the copy is re-tagged in place. Copies that no
longer qualify are reported (`stale`), never deleted automatically.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import shutil
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from remini_dl.annotate import Annotator
from remini_dl.config import Config
from remini_dl.staging import edit_in_place, new_staging_file, publish
from remini_dl.store import Store, now_iso

log = logging.getLogger(__name__)

EXPORT_TYPES = ("image", "video")


@dataclass
class FaceEvidence:
    matched: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    here: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    absent: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    scanned: set[str] = field(default_factory=set)


def face_evidence(config: Config) -> FaceEvidence:
    """Face matches (latest run), photo-level decisions and which photos were face-scanned.
    Empty when the faces extra was never used."""
    ev = FaceEvidence()
    path = config.state_dir / "faces.sqlite"
    if not path.exists():
        return ev
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        ev.scanned = {m for (m,) in db.execute("SELECT media_id FROM scans")}
        run = db.execute("SELECT max(run) FROM matches").fetchone()[0]
        for media_id, person in db.execute(
            """SELECT f.media_id, m.person FROM matches m JOIN faces f ON f.id = m.face_id
               WHERE m.run = ? AND m.person IS NOT NULL""",
            (run,),
        ):
            ev.matched[media_id].add(person)
        cols = {r[1] for r in db.execute("PRAGMA table_info(photo_labels)")}
        present = "present" if "present" in cols else "1"
        for media_id, person, here in db.execute(
            f"SELECT media_id, person, {present} FROM photo_labels"
        ):
            (ev.here if here else ev.absent)[media_id].add(person)
    except sqlite3.OperationalError:  # faces DB without these tables yet
        pass
    finally:
        db.close()
    return ev


def people_in(row, tagged: set[str], ev: FaceEvidence) -> list[str] | None:
    """Children shown in a file, or None when the file shouldn't be exported at all."""
    mid = row["media_id"]
    if row["type"] == "video":
        return sorted((tagged | ev.here[mid]) - ev.absent[mid])
    evidence = ev.matched[mid] if mid in ev.scanned else tagged
    people = sorted((evidence | ev.here[mid]) - ev.absent[mid])
    return people or None


def library_relpath(row, name: str, template: str) -> PurePosixPath:
    when = dt.datetime.fromisoformat(row["resolved_datetime"]) if row["resolved_datetime"] else None
    day = when.date() if when else dt.date.fromisoformat(row["first_event_date"])
    path = PurePosixPath(
        template.format(yyyy=f"{day:%Y}", mm=f"{day:%m}", date=day.isoformat(), name=name)
    )
    if path.is_absolute() or ".." in path.parts:
        raise ValueError(f"library_layout produced an unsafe path: {path}")
    return path


def export(config: Config, store: Store, *, dry_run: bool = False) -> tuple[Counter, list[str]]:
    """Returns (stats, stale): stale = library paths of copies that no longer show my children
    (e.g. decided "not in this photo" after export). They are left for the user to remove."""
    if config.library_dir is None:
        raise ValueError("library_dir is not configured")
    if not dry_run and not config.library_dir.is_dir():
        raise FileNotFoundError(f"library_dir {config.library_dir} does not exist (mounted?)")

    ev = face_evidence(config)
    annotator = Annotator(store, config)
    done = {r["media_id"]: r for r in store.db.execute("SELECT * FROM exports").fetchall()}
    stats, stale = Counter(), []
    for row in store.downloaded_media(only_untagged=False):
        if row["type"] not in EXPORT_TYPES:
            continue
        try:
            previous = done.get(row["media_id"])
            _export_one(config, store, annotator, ev, row, previous, stats, stale, dry_run)
        except (OSError, RuntimeError) as e:
            # One unreadable or unwritable file (e.g. a folder the container's user can't
            # enter) shouldn't stop the rest. A permission error is never taken to mean
            # "the user deleted this copy": exists() raises it rather than returning False.
            stats["failed"] += 1
            if stats["failed"] <= 5:
                log.warning("export %s failed: %s", row["media_id"], e)
    if stats["failed"] > 5:
        log.warning("export: %d more failures not shown", stats["failed"] - 5)
    if stale:
        stats["stale"] = len(stale)
    return stats, stale


def _export_one(config, store, annotator, ev, row, previous, stats, stale, dry_run) -> None:
    ctx = annotator.context(row)
    people = people_in(row, set(ctx["children"]), ev)
    if people is None:
        if previous is not None and (config.library_dir / previous["path"]).exists():
            stale.append(previous["path"])
        return
    stats["eligible"] += 1
    if previous is not None:
        dest = config.library_dir / previous["path"]
        if json.loads(previous["people"]) == people:
            stats["unchanged"] += 1
            return
        if not dest.exists():
            stats["deleted_by_user"] += 1  # never re-export
            return
        if not dry_run:
            with edit_in_place(dest, config.state_dir) as local:
                _tag(annotator, local, row, ctx, people)
            store.db.execute(
                "UPDATE exports SET people=?, updated_at=? WHERE media_id=?",
                (json.dumps(people), now_iso(), row["media_id"]),
            )
        stats["retagged"] += 1
        return

    src = config.out_dir / row["local_path"]
    if not src.exists():
        stats["missing_source"] += 1
        return
    rel = library_relpath(row, src.name, config.library_layout)
    if dry_run:
        stats["exported"] += 1
        stats.update(f"with {p}" for p in people)
        return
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
    stats["exported"] += 1
    stats.update(f"with {p}" for p in people)


def _tag(annotator: Annotator, path: Path, row, ctx: dict, people: list[str]) -> None:
    ann = annotator.annotate(path, row, {**ctx, "children": people})
    if ann.error:
        raise RuntimeError(f"{row['media_id']}: tagging the library copy failed: {ann.error}")
