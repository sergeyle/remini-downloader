"""Typed views of showAdultProfile / showNewsFeed responses.

Normalizes the API's quirks: PHP's `[]` for empty objects, IDs as either strings or ints,
HTML-escaped names, HTML post text, and naive UTC timestamps.
"""

from __future__ import annotations

import datetime as dt
import html
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlparse

from remini_dl.client import as_dict


@dataclass(frozen=True)
class Media:
    id: str
    type: str  # image | video | datafile
    url: str

    @property
    def ext(self) -> str:
        path = urlparse(self.url).path
        return path.rsplit(".", 1)[-1].lower() if "." in path.rsplit("/", 1)[-1] else ""


@dataclass(frozen=True)
class Entity:
    id: int
    type: str  # child | adult | frame
    name: str


@dataclass
class Post:
    id: int
    group_id: int | None
    type: str  # "frame" in class feeds, "adult" in personal feeds
    is_draft: bool
    text_html: str
    text_plain: str
    time_created: dt.datetime  # tz-aware UTC
    event_date: dt.date | None
    creator_id: int | None
    entity_ids: list[int]
    media: list[Media]
    raw: dict[str, Any] = field(repr=False)


@dataclass
class FeedPage:
    posts: list[Post]  # newest first
    entities: dict[int, Entity]


@dataclass(frozen=True)
class Frame:
    id: int
    name: str


@dataclass(frozen=True)
class Child:
    id: int
    first_name: str
    last_name: str
    tz: str | None
    frames: tuple[Frame, ...]

    @property
    def name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()


def parse_profile(profile: dict[str, Any]) -> list[Child]:
    children = []
    for c in as_dict(profile.get("myChildren")).values():
        frames = tuple(
            Frame(id=int(f["frameId"]), name=_text(f.get("frameName")))
            for f in as_dict(c.get("frames")).values()
        )
        children.append(
            Child(
                id=int(c["id"]),
                first_name=_text(c.get("firstName")),
                last_name=_text(c.get("lastName")),
                tz=c.get("tz") or None,
                frames=frames,
            )
        )
    return children


def parse_feed(news_feed: dict[str, Any]) -> FeedPage:
    dc = as_dict(news_feed.get("digitalContent"))
    entities = {}
    for e in as_dict(news_feed.get("entities")).values():
        entity = _parse_entity(e)
        entities[entity.id] = entity

    posts = []
    for p in as_dict(news_feed.get("posts")).values():
        media = []
        for media_id in as_dict(p.get("digitalContents")):
            m = dc.get(media_id)
            if m and m.get("url"):
                media.append(Media(id=media_id, type=m.get("type") or "", url=m["url"]))
        text_html = p.get("text") or ""
        posts.append(
            Post(
                id=int(p["postID"]),
                group_id=_int(p.get("groupId")),
                type=p.get("type") or "",
                is_draft=str(p.get("isDraft")) == "1",
                text_html=text_html,
                text_plain=html_to_text(text_html),
                time_created=parse_utc(p["timeCreation"]),
                event_date=_date(p.get("eventDate")),
                creator_id=_int(p.get("creatorAdult")),
                entity_ids=[int(e) for e in as_dict(p.get("entities"))],
                media=media,
                raw=p,
            )
        )
    # Response key order is meaningless (integer keys sort ascending); order by creation time.
    posts.sort(key=lambda post: (post.time_created, post.id), reverse=True)
    return FeedPage(posts=posts, entities=entities)


def parse_utc(value: str) -> dt.datetime:
    return dt.datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=dt.UTC)


class _TextExtractor(HTMLParser):
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def html_to_text(value: str) -> str:
    parser = _TextExtractor()
    parser.feed(value)
    parser.close()
    lines = [re.sub(r"[ \t ]+", " ", line).strip() for line in "".join(parser.parts).split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _parse_entity(e: dict[str, Any]) -> Entity:
    etype = e.get("type") or ""
    person = f"{_text(e.get('fName'))} {_text(e.get('lName'))}".strip()
    name = _text(e.get("name")) if etype == "frame" else person or _text(e.get("name"))
    return Entity(id=int(e["id"]), type=etype, name=name)


def _text(value: Any) -> str:
    return html.unescape(str(value)).strip() if value else ""


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _date(value: Any) -> dt.date | None:
    try:
        return dt.date.fromisoformat(value)
    except (TypeError, ValueError):
        return None
