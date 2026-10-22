"""Round-trips through the real exiftool (skipped when it isn't installed)."""

import datetime as dt
import json
import shutil
import subprocess
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from remini_dl.metadata import MediaInfo, build_args, read_identifier, write

DATA = Path(__file__).parent / "data"
LA = ZoneInfo("America/Los_Angeles")

pytestmark = pytest.mark.skipif(not shutil.which("exiftool"), reason="exiftool not installed")

INFO = MediaInfo(
    media_id="L1c7t8S6y6_p4g3",
    post_id=130000001,
    group_id=7000001,
    when=dt.datetime(2026, 10, 14, 12, 0, 7, tzinfo=LA),
    date_source="event",
    caption='Animals & "strength" <stamina>.\n\nAsk them 😊 — שלום',
    headline="4's AFTERCARE 2026/2027",
    people=["Ann Doe"],
    keywords=["Remini", "4's AFTERCARE 2026/2027"],
    creator="Teacher T",
)


def tags(path: Path) -> dict:
    out = subprocess.run(
        ["exiftool", "-j", "-G1", "-a", "-api", "QuickTimeUTC=1", str(path)],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(out.stdout)[0]


@pytest.fixture
def jpg(tmp_path):
    p = tmp_path / "x.part.jpg"
    shutil.copy(DATA / "tiny.jpg", p)
    return p


def test_jpeg_roundtrip(jpg):
    write(jpg, INFO)
    t = tags(jpg)
    assert t["ExifIFD:DateTimeOriginal"] == "2026:10:14 12:00:07"
    assert t["ExifIFD:OffsetTimeOriginal"] == "-07:00"
    assert t["XMP-photoshop:DateCreated"] == "2026:10:14 12:00:07-07:00"
    assert t["IPTC:TimeCreated"] == "12:00:07-07:00"
    assert t["XMP-dc:Description"] == INFO.caption  # newlines and specials intact
    assert t["IPTC:Caption-Abstract"] == INFO.caption
    assert t["XMP-iptcExt:PersonInImage"] == "Ann Doe"
    assert t["XMP-dc:Subject"] == ["Remini", "4's AFTERCARE 2026/2027", "Ann Doe"]
    assert t["IPTC:Keywords"] == t["XMP-dc:Subject"]
    assert t["XMP-dc:Source"] == "remini:post/130000001"
    assert t["XMP-dc:Relation"] == "remini:album/7000001"
    assert t["XMP-dc:Creator"] == "Teacher T"
    assert read_identifier(jpg) == INFO.media_id
    assert dt.datetime.fromtimestamp(jpg.stat().st_mtime, dt.UTC) == INFO.when


def test_rewrite_replaces_lists_instead_of_appending(jpg):
    write(jpg, INFO)
    write(jpg, MediaInfo(**{**INFO.__dict__, "people": [], "keywords": ["Remini"]}))
    t = tags(jpg)
    assert t["XMP-dc:Subject"] == "Remini"
    assert "XMP-iptcExt:PersonInImage" not in t


def test_png_skips_iptc(tmp_path):
    p = tmp_path / "x.png"
    shutil.copy(DATA / "tiny.png", p)
    write(p, INFO)
    t = tags(p)
    assert t["XMP-dc:Description"] == INFO.caption
    assert t["ExifIFD:DateTimeOriginal"] == "2026:10:14 12:00:07"
    assert not any(k.startswith("IPTC:") for k in t)


def test_untaggable_gets_mtime_only(tmp_path):
    p = tmp_path / "x.pdf"
    p.write_bytes(b"%PDF-1.4 fake")
    write(p, INFO)
    assert p.read_bytes() == b"%PDF-1.4 fake"
    assert dt.datetime.fromtimestamp(p.stat().st_mtime, dt.UTC) == INFO.when


def test_video_args_keep_container_dates():
    args = build_args(INFO, "mp4", keep_container_dates=True)
    assert not any(a.startswith("-QuickTime:CreateDate") for a in args)
    assert "-Keys:CreationDate=2026:10:14 12:00:07-07:00" in args
    assert any(a.startswith("-QuickTime:CreateDate") for a in build_args(INFO, "mp4"))
