"""Where a media file goes inside out_dir.

The path depends only on values that never change once a post is first seen (first-seen event
date, ids, position), so re-running never moves files around.
"""

from __future__ import annotations

import datetime as dt
import re
import unicodedata
from collections.abc import Mapping
from pathlib import PurePosixPath
from typing import Any
from zoneinfo import ZoneInfo


def slugify(value: str) -> str:
    value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-") or "untitled"


def media_relpath(
    row: Mapping[str, Any], feed_name: str, tz: ZoneInfo, template: str
) -> PurePosixPath:
    """`row` is a download_queue row (media joined with its post)."""
    day = _first_date(row, tz)
    fields = {
        "feed": slugify(feed_name),
        "feed_key": row["feed_key"],
        "yyyy": f"{day:%Y}",
        "mm": f"{day:%m}",
        "date": day.isoformat(),
        "album": row["group_id"] or row["post_id"],
        "post_id": row["post_id"],
        "pos": row["position"],
        "media_id": row["media_id"],
        "mid6": re.sub(r"[^A-Za-z0-9]", "", row["media_id"])[:6],
        "ext": row["ext"] or "bin",
    }
    path = PurePosixPath(template.format(**fields))
    if path.is_absolute() or ".." in path.parts:
        raise ValueError(f"layout produced an unsafe path: {path}")
    return path


def _first_date(row: Mapping[str, Any], tz: ZoneInfo) -> dt.date:
    if row["first_event_date"]:
        return dt.date.fromisoformat(row["first_event_date"])
    return dt.datetime.fromisoformat(row["first_time_created"]).astimezone(tz).date()
