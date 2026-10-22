"""Resolve a media file's date and write its tags: the glue between store, dating and metadata."""

from __future__ import annotations

import datetime as dt
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from remini_dl import metadata
from remini_dl.config import Config
from remini_dl.dating import Resolved, resolve
from remini_dl.store import Store

log = logging.getLogger(__name__)

DRAFT_KEYWORD = "remini-draft"


@dataclass
class Annotation:
    resolved: Resolved
    error: str | None = None


class Annotator:
    def __init__(self, store: Store, config: Config) -> None:
        self.store = store
        self.config = config
        self.my_children = store.my_children()
        self.feed_names = store.feed_names()  # as in Remini: folder paths depend on these
        # Tag headlines: personal feeds are named after the child, so use the canonical name.
        self.headlines = {
            key: config.child_names.get(int(key.split("-", 1)[1]), name)
            if key.startswith("child-")
            else name
            for key, name in self.feed_names.items()
        }

    def context(self, row: Mapping[str, Any]) -> dict:
        """Everything read from the DB; call on the DB thread. `children` holds canonical names
        (config child_names, falling back to the Remini name)."""
        ctx = self.store.post_context(row["post_id"], self.my_children)
        names = self.config.child_names
        ctx["children"] = sorted({names.get(cid, name) for cid, name in ctx["children"]})
        return ctx

    def annotate(self, path: Path, row: Mapping[str, Any], ctx: dict) -> Annotation:
        """Date + tag one file in place. Never raises: tagging problems must not lose a download."""
        container = None
        if row["type"] == "video":
            container = metadata.read_container_time(path)
        resolved = resolve(
            first_time_created=_ts(row["first_time_created"]),
            first_event_date=_date(row["first_event_date"]),
            tz=self.config.tz,
            position=row["position"],
            album_first_time_created=_ts(row["album_first_time_created"]),
            container_time=container,
        )
        headline = self.headlines.get(row["feed_key"], "")
        keywords = ["Remini", *ctx["frames"]]
        if headline and headline not in keywords:
            keywords.append(headline)
        if ctx["is_draft"]:
            keywords.append(DRAFT_KEYWORD)
        info = metadata.MediaInfo(
            media_id=row["media_id"],
            post_id=row["post_id"],
            group_id=row["group_id"],
            when=resolved.when,
            date_source=resolved.source,
            caption=ctx["caption"] or "",
            headline=headline,
            people=ctx["children"],
            keywords=keywords,
            creator=ctx["creator"],
        )
        try:
            metadata.write(path, info, keep_container_dates=resolved.source == "container")
            return Annotation(resolved)
        except Exception as e:  # noqa: BLE001
            log.warning("%s: tagging failed: %s", row["media_id"], e)
            return Annotation(resolved, f"{type(e).__name__}: {e}")

    def record(self, media_id: str, ann: Annotation) -> None:
        self.store.record_metadata(
            media_id,
            when=ann.resolved.when.isoformat(timespec="seconds"),
            source=ann.resolved.source,
            error=ann.error,
        )


def _ts(value: str | None) -> dt.datetime | None:
    return dt.datetime.fromisoformat(value) if value else None


def _date(value: str | None) -> dt.date | None:
    return dt.date.fromisoformat(value) if value else None
