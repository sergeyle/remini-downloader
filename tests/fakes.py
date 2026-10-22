"""Synthetic API payloads that mirror the observed response shapes and quirks."""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs

import httpx
import respx

from remini_dl.client import API_URL, Client, Credentials

CDN = "https://d13veqp8zx2vtq.cloudfront.net/AllUsers"


def post(
    post_id: int,
    created: str,
    *,
    media: list[str] = (),
    event: str | None = None,
    draft: str | None = "0",
    group: int | str | None = 900,
    creator: int | str = "700",
    entities: list[int] = (5000,),
    text: str = "<body><p></p>Hello</body>\n",
    kind: str = "frame",
) -> dict[str, Any]:
    return {
        "postID": str(post_id),
        "isDraft": draft,
        "text": text,
        "timeCreation": created,
        "eventDate": event or created[:10],
        "type": kind,
        "duplicatedPost": "regular",
        "creatorAdult": creator,
        "privacy": "public",
        "groupId": None if group is None else str(group),
        "comments": [],
        # PHP serializes empty maps as []
        "entities": {str(e): str(e) for e in entities} or [],
        "digitalContents": {
            m: {"dcId": m, "dcWidthHeightProportion": "1.33", "previewDigitalContent": [None]}
            for m in media
        }
        or [],
        "publishDate": None,
    }


def digital_content(media_id: str, kind: str = "image", ext: str = "jpg") -> dict[str, Any]:
    return {"id": media_id, "type": kind, "url": f"{CDN}/{media_id}.{ext}"}


def news_feed(posts: list[dict], media: list[dict] = (), entities: list[dict] = ()) -> dict:
    return {
        "posts": {p["postID"]: p for p in posts} or [],
        "digitalContent": {m["id"]: m for m in media} or [],
        "entities": {str(e["id"]): e for e in entities} or [],
    }


FRAME_ENTITY = {
    "id": "5000",
    "type": "frame",
    "name": "4&#x27;s Room",
    "fName": "",
    "lName": "",
    "dcId": "",
}
CHILD_ENTITY = {
    "id": "100",
    "type": "child",
    "fName": "Ann",
    "lName": "Doe",
    "name": "",
    "dcId": "",
}
ADULT_ENTITY = {"id": "700", "type": "adult", "fName": "Teacher", "lName": "T", "dcId": ""}

PROFILE = {
    "success": True,
    "myChildren": {
        "100": {
            "id": "100",
            "firstName": "Ann",
            "lastName": "Doe",
            "tz": "America/Los_Angeles",
            "frames": {
                "5000": {"frameId": "5000", "frameName": "4&#x27;s Room"},
                "5001": {"frameId": "5001", "frameName": "Family Engagement"},
            },
        },
        "101": {
            "id": "101",
            "firstName": "Ben",
            "lastName": "Doe",
            "tz": "",
            "frames": {"5001": {"frameId": "5001", "frameName": "Family Engagement"}},
        },
    },
}


LOGIN_OK = {"success": True, "user": {"id": 1, "rsId": "r" * 64, "password": "a" * 40}}


def client() -> Client:
    return Client(Credentials("e", "t"), api_delay=0, jitter=0)


def mock_pages(pages: list[dict]) -> respx.Route:
    """Login, then serve `pages` by pageNum; anything past the end is empty.
    Replaces any previous mock (respx would otherwise merge routes with the same pattern)."""
    respx.clear()

    def handler(request: httpx.Request) -> httpx.Response:
        form = parse_qs(request.content.decode())
        if form["functionName"] == ["reanalysis"]:
            return httpx.Response(200, json=LOGIN_OK)
        n = int(form["params[pageNum]"][0])
        feed = pages[n - 1] if n <= len(pages) else news_feed([])
        return httpx.Response(200, json={"success": True, "newsFeed": feed})

    return respx.post(API_URL).mock(side_effect=handler)


def page_nums(route: respx.Route) -> list[int]:
    nums = []
    for call in route.calls:
        form = parse_qs(call.request.content.decode())
        if "params[pageNum]" in form:
            nums.append(int(form["params[pageNum]"][0]))
    return nums
