"""SQLite tracking database: feeds, posts, media and runs.

A media row, once `downloaded`, is never fetched again, even if the file is later deleted.
Timestamps are stored as ISO-8601 UTC strings, so they compare correctly as text.
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from remini_dl.feeds import Feed
from remini_dl.models import Entity, Post

SCHEMA_VERSION = 3

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS feeds (
    key            TEXT PRIMARY KEY,          -- child-<id> | frame-<id>
    kind           TEXT NOT NULL,
    entity_id      INTEGER NOT NULL,
    name           TEXT NOT NULL,
    child_ids      TEXT NOT NULL,             -- JSON list
    high_watermark TEXT,                      -- newest time_created seen in a complete walk
    last_sync_at   TEXT
);

CREATE TABLE IF NOT EXISTS posts (
    post_id       INTEGER PRIMARY KEY,
    group_id      INTEGER,
    type          TEXT NOT NULL,
    is_draft      INTEGER NOT NULL,
    time_created  TEXT NOT NULL,             -- current value; changes on publish/edit
    event_date    TEXT,                      -- current value; publishing a draft overwrites it
    first_time_created TEXT NOT NULL,        -- as first seen; drives the draft clock and dating
    first_event_date   TEXT,
    creator_id    INTEGER,
    creator_name  TEXT,
    text_html     TEXT NOT NULL,
    text_plain    TEXT NOT NULL,
    raw_json      TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS posts_time ON posts (time_created);

CREATE TABLE IF NOT EXISTS post_feeds (
    post_id  INTEGER NOT NULL REFERENCES posts,
    feed_key TEXT NOT NULL REFERENCES feeds,
    PRIMARY KEY (post_id, feed_key)
);

CREATE TABLE IF NOT EXISTS post_entities (
    post_id     INTEGER NOT NULL REFERENCES posts,
    entity_id   INTEGER NOT NULL,
    entity_type TEXT,
    name        TEXT,
    PRIMARY KEY (post_id, entity_id)
);

CREATE TABLE IF NOT EXISTS media (
    media_id          TEXT PRIMARY KEY,
    post_id           INTEGER NOT NULL REFERENCES posts,
    feed_key          TEXT NOT NULL,          -- feed it was first found in (decides the folder)
    position          INTEGER NOT NULL,       -- order within the post
    type              TEXT NOT NULL,
    url               TEXT NOT NULL,
    ext               TEXT NOT NULL,
    status            TEXT NOT NULL DEFAULT 'pending',  -- pending | downloaded | failed
    attempts          INTEGER NOT NULL DEFAULT 0,
    last_error        TEXT,
    local_path        TEXT,
    sha256            TEXT,                   -- of the bytes as served by the CDN (before tagging)
    bytes             INTEGER,
    resolved_datetime TEXT,                   -- local ISO time written into the file
    date_source       TEXT,                   -- container | posted | event
    first_seen_at     TEXT NOT NULL,
    downloaded_at     TEXT,
    metadata_at       TEXT,                   -- when tags were last written successfully
    metadata_error    TEXT
);
CREATE INDEX IF NOT EXISTS media_status ON media (status);

CREATE TABLE IF NOT EXISTS exports (
    media_id    TEXT PRIMARY KEY REFERENCES media,
    path        TEXT NOT NULL,                -- relative to library_dir
    people      TEXT NOT NULL,                -- JSON list written into the copy
    exported_at TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    mode        TEXT NOT NULL,
    stats_json  TEXT,
    error       TEXT
);
"""


# version -> statements upgrading from version - 1
MIGRATIONS = {
    2: [
        "ALTER TABLE media ADD COLUMN metadata_at TEXT",
        "ALTER TABLE media ADD COLUMN metadata_error TEXT",
    ],
    3: [
        """CREATE TABLE IF NOT EXISTS exports (
            media_id TEXT PRIMARY KEY REFERENCES media, path TEXT NOT NULL,
            people TEXT NOT NULL, exported_at TEXT NOT NULL, updated_at TEXT NOT NULL)""",
    ],
}

# Media joined with everything layout/dating needs about its post.
MEDIA_SELECT = """
    SELECT m.*, p.group_id, p.is_draft, p.time_created, p.event_date,
           p.first_time_created, p.first_event_date,
           (SELECT min(q.first_time_created) FROM posts q WHERE q.group_id = p.group_id)
               AS album_first_time_created
    FROM media m JOIN posts p USING (post_id)"""


def utc_iso(ts: dt.datetime) -> str:
    return ts.astimezone(dt.UTC).isoformat(timespec="seconds")


def now_iso() -> str:
    return utc_iso(dt.datetime.now(dt.UTC))


@dataclass(frozen=True)
class UpsertResult:
    new_post: bool
    changed_post: bool
    new_media: int


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, isolation_level=None)  # explicit transactions only
        self._savepoints = 0
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)
        row = self.db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if row is None:
            self.db.execute("INSERT INTO meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
        else:
            self._migrate(int(row[0]))

    def _migrate(self, version: int) -> None:
        if version > SCHEMA_VERSION:
            raise RuntimeError(
                f"database schema {version} is newer than this code ({SCHEMA_VERSION})"
            )
        for target in range(version + 1, SCHEMA_VERSION + 1):
            with self.transaction():
                for statement in MIGRATIONS[target]:
                    self.db.execute(statement)
                self.db.execute(
                    "UPDATE meta SET value=? WHERE key='schema_version'", (str(target),)
                )

    def close(self) -> None:
        self.db.close()

    @contextmanager
    def transaction(self, *, rollback: bool = False) -> Iterator[None]:
        """A savepoint: commits on exit (or rolls back on error, or always with rollback=True).
        Nests, so a dry run can wrap per-feed transactions in one outer rollback."""
        self._savepoints += 1
        name = f"sp{self._savepoints}"
        self.db.execute(f"SAVEPOINT {name}")
        try:
            yield
        except BaseException:
            self.db.execute(f"ROLLBACK TO {name}")
            self.db.execute(f"RELEASE {name}")
            raise
        if rollback:
            self.db.execute(f"ROLLBACK TO {name}")
        self.db.execute(f"RELEASE {name}")

    # --- feeds ------------------------------------------------------------------------------

    def upsert_feed(self, feed: Feed) -> None:
        self.db.execute(
            """INSERT INTO feeds (key, kind, entity_id, name, child_ids) VALUES (?, ?, ?, ?, ?)
               ON CONFLICT (key) DO UPDATE SET name=excluded.name, child_ids=excluded.child_ids""",
            (feed.key, feed.kind, feed.id, feed.name, json.dumps(list(feed.child_ids))),
        )

    def feed_watermark(self, feed_key: str) -> dt.datetime | None:
        row = self.db.execute(
            "SELECT high_watermark FROM feeds WHERE key=?", (feed_key,)
        ).fetchone()
        return dt.datetime.fromisoformat(row[0]) if row and row[0] else None

    def finish_feed(self, feed_key: str, newest: dt.datetime | None) -> None:
        """Called after a complete walk: advance the watermark (never backwards)."""
        current = self.feed_watermark(feed_key)
        if newest is not None and (current is None or newest > current):
            current = newest
        self.db.execute(
            "UPDATE feeds SET high_watermark=?, last_sync_at=? WHERE key=?",
            (utc_iso(current) if current else None, now_iso(), feed_key),
        )

    # --- posts and media --------------------------------------------------------------------

    def known_post_ids(self, post_ids: Iterable[int]) -> set[int]:
        ids = list(post_ids)
        if not ids:
            return set()
        marks = ",".join("?" * len(ids))
        rows = self.db.execute(f"SELECT post_id FROM posts WHERE post_id IN ({marks})", ids)
        return {r[0] for r in rows}

    def upsert_post(self, post: Post, feed: Feed, entities: dict[int, Entity]) -> UpsertResult:
        now = now_iso()
        creator = entities.get(post.creator_id) if post.creator_id is not None else None
        row = self.db.execute(
            "SELECT is_draft, text_html, event_date FROM posts WHERE post_id=?", (post.id,)
        ).fetchone()
        values = (
            post.group_id,
            post.type,
            int(post.is_draft),
            utc_iso(post.time_created),
            post.event_date.isoformat() if post.event_date else None,
            post.creator_id,
            creator.name if creator else None,
            post.text_html,
            post.text_plain,
            json.dumps(post.raw, ensure_ascii=False),
        )
        if row is None:
            self.db.execute(
                """INSERT INTO posts (group_id, type, is_draft, time_created, event_date,
                       creator_id, creator_name, text_html, text_plain, raw_json,
                       post_id, first_time_created, first_event_date, first_seen_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (*values, post.id, values[3], values[4], now, now),
            )
            changed = False
        else:
            changed = (row["is_draft"], row["text_html"], row["event_date"]) != (
                int(post.is_draft),
                post.text_html,
                values[4],
            )
            self.db.execute(
                """UPDATE posts SET group_id=?, type=?, is_draft=?, time_created=?, event_date=?,
                       creator_id=?, creator_name=?, text_html=?, text_plain=?, raw_json=?,
                       updated_at=CASE WHEN ? THEN ? ELSE updated_at END
                   WHERE post_id=?""",
                (*values, changed, now, post.id),
            )

        self.db.execute("INSERT OR IGNORE INTO post_feeds VALUES (?, ?)", (post.id, feed.key))
        # Tags reflect the latest version of the post (teachers do untag).
        self.db.execute("DELETE FROM post_entities WHERE post_id=?", (post.id,))
        for eid in post.entity_ids:
            e = entities.get(eid)
            self.db.execute(
                "INSERT OR IGNORE INTO post_entities VALUES (?, ?, ?, ?)",
                (post.id, eid, e.type if e else None, e.name if e else None),
            )

        new_media = 0
        for position, m in enumerate(post.media):
            cur = self.db.execute(
                """INSERT OR IGNORE INTO media
                       (media_id, post_id, feed_key, position, type, url, ext, first_seen_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (m.id, post.id, feed.key, position, m.type, m.url, m.ext, now),
            )
            new_media += cur.rowcount
        return UpsertResult(new_post=row is None, changed_post=changed, new_media=new_media)

    def download_queue(
        self,
        *,
        draft_cutoff: dt.datetime,
        include_datafiles: bool,
        max_attempts: int,
        limit: int | None = None,
    ) -> list[sqlite3.Row]:
        """Media to fetch, oldest post first. Drafts wait until first seen as created before
        draft_cutoff (timeCreation moves when teachers edit, so the first value is used)."""
        sql = (
            MEDIA_SELECT
            + """
            WHERE m.status = 'pending' AND m.attempts < ?
              AND (p.is_draft = 0 OR p.first_time_created <= ?)
              AND (? OR m.type != 'datafile')
            ORDER BY p.first_time_created, p.post_id, m.position"""
        )
        params: list = [max_attempts, utc_iso(draft_cutoff), int(include_datafiles)]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        return self.db.execute(sql, params).fetchall()

    def downloaded_media(self, *, only_untagged: bool) -> list[sqlite3.Row]:
        sql = MEDIA_SELECT + " WHERE m.status = 'downloaded'"
        if only_untagged:
            sql += " AND m.metadata_at IS NULL"
        return self.db.execute(sql + " ORDER BY p.first_time_created, m.position").fetchall()

    def post_context(self, post_id: int, my_children: set[int]) -> dict:
        """Caption, author, classrooms and which of my children are tagged."""
        post = self.db.execute(
            "SELECT text_plain, creator_name, is_draft, group_id FROM posts WHERE post_id=?",
            (post_id,),
        ).fetchone()
        caption = post["text_plain"]
        if not caption and post["group_id"] is not None:
            # Class albums are one post per photo with the caption on just one of them.
            row = self.db.execute(
                """SELECT text_plain FROM posts WHERE group_id=? AND text_plain != ''
                   ORDER BY first_time_created, post_id LIMIT 1""",
                (post["group_id"],),
            ).fetchone()
            caption = row[0] if row else ""
        entities = self.db.execute(
            "SELECT entity_id, entity_type, name FROM post_entities WHERE post_id=? ORDER BY name",
            (post_id,),
        ).fetchall()
        return {
            "caption": caption,
            "creator": post["creator_name"],
            "is_draft": bool(post["is_draft"]),
            "frames": [e["name"] for e in entities if e["entity_type"] == "frame" and e["name"]],
            "children": [
                (e["entity_id"], e["name"])
                for e in entities
                if e["entity_type"] == "child" and e["entity_id"] in my_children and e["name"]
            ],
        }

    def my_children(self) -> set[int]:
        return {r[0] for r in self.db.execute("SELECT entity_id FROM feeds WHERE kind='child'")}

    def feed_names(self) -> dict[str, str]:
        return {r["key"]: r["name"] for r in self.db.execute("SELECT key, name FROM feeds")}

    def record_metadata(
        self, media_id: str, *, when: str | None, source: str | None, error: str | None
    ) -> None:
        self.db.execute(
            """UPDATE media SET resolved_datetime=?, date_source=?,
                   metadata_at=CASE WHEN ? IS NULL THEN ? ELSE metadata_at END, metadata_error=?
               WHERE media_id=?""",
            (when, source, error, now_iso(), error, media_id),
        )

    def held_drafts(self, *, draft_cutoff: dt.datetime) -> int:
        return self.db.execute(
            """SELECT count(*) FROM media m JOIN posts p USING (post_id)
               WHERE m.status = 'pending' AND p.is_draft = 1 AND p.first_time_created > ?""",
            (utc_iso(draft_cutoff),),
        ).fetchone()[0]

    def media_counts(self) -> dict[str, int]:
        rows = self.db.execute("SELECT status, count(*) FROM media GROUP BY status")
        return {r[0]: r[1] for r in rows}

    # --- runs -------------------------------------------------------------------------------

    def start_run(self, mode: str) -> int:
        cur = self.db.execute(
            "INSERT INTO runs (started_at, mode) VALUES (?, ?)", (now_iso(), mode)
        )
        return cur.lastrowid

    def finish_run(self, run_id: int, stats: dict, error: str | None = None) -> None:
        self.db.execute(
            "UPDATE runs SET finished_at=?, stats_json=?, error=? WHERE id=?",
            (now_iso(), json.dumps(stats), error, run_id),
        )
