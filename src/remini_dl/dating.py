"""Best-available capture time for a media file.

Photos carry no dates of their own (re-encoded server-side), so the post decides. Only first-seen
post values are used: publishing a draft overwrites timeCreation and eventDate with the publish
time. Rules, in order:

1. container: a video's own QuickTime creation time, if set and within a day of the event date.
2. posted:    the post's creation time, if it falls on the event date (posted the same day).
3. event:     the event date at noon local, offset by the post's position in its album upload
              (seconds after the album's first post), so photos keep their album order.
4. posted:    no event date at all → the post's creation time.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from zoneinfo import ZoneInfo

NOON = dt.time(12, 0)
MAX_ALBUM_OFFSET = dt.timedelta(hours=1)


@dataclass(frozen=True)
class Resolved:
    when: dt.datetime  # tz-aware, in the configured local zone
    source: str  # container | posted | event


def resolve(
    *,
    first_time_created: dt.datetime,
    first_event_date: dt.date | None,
    tz: ZoneInfo,
    position: int = 0,
    album_first_time_created: dt.datetime | None = None,
    container_time: dt.datetime | None = None,
) -> Resolved:
    posted = first_time_created.astimezone(tz)
    if first_event_date is None:
        return Resolved(posted, "posted")

    if container_time is not None:
        local = container_time.astimezone(tz)
        if abs((local.date() - first_event_date).days) <= 1:
            return Resolved(local, "container")

    if posted.date() == first_event_date:
        return Resolved(posted, "posted")

    offset = dt.timedelta(seconds=position)
    if album_first_time_created is not None:
        offset += min(
            MAX_ALBUM_OFFSET, max(dt.timedelta(0), first_time_created - album_first_time_created)
        )
    noon = dt.datetime.combine(first_event_date, NOON, tzinfo=tz)
    return Resolved(noon + offset, "event")
