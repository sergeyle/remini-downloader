"""Write dates, captions and Remini context into media files with exiftool.

Images get EXIF + IPTC + XMP; videos get QuickTime dates, Keys and XMP. The tags were chosen for
Synology Photos, Google Photos and later face-recognition tooling: dates in EXIF/QuickTime,
the post text as the description/caption, tagged children as PersonInImage + keywords.
"""

from __future__ import annotations

import datetime as dt
import html
import json
import logging
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

IMAGE_EXTS = {"jpg", "jpeg", "png", "heic", "gif", "webp", "tif", "tiff"}
VIDEO_EXTS = {"mp4", "mov", "m4v"}
IPTC_EXTS = {"jpg", "jpeg", "tif", "tiff"}  # formats where exiftool can write IPTC-IIM
IPTC_CAPTION_MAX = 2000  # bytes, IPTC-IIM limit; XMP carries the full text


class ExifToolError(Exception):
    pass


@dataclass
class MediaInfo:
    media_id: str
    post_id: int
    group_id: int | None
    when: dt.datetime  # tz-aware local
    date_source: str
    caption: str
    headline: str  # feed / classroom name
    people: list[str] = field(default_factory=list)  # my tagged children
    keywords: list[str] = field(default_factory=list)
    creator: str | None = None


def exiftool_path() -> str:
    path = shutil.which("exiftool")
    if not path:
        raise ExifToolError("exiftool not found on PATH")
    return path


def build_args(info: MediaInfo, ext: str, *, keep_container_dates: bool = False) -> list[str]:
    ext = ext.lower()
    when = info.when
    local = when.strftime("%Y:%m:%d %H:%M:%S")
    offset = when.strftime("%z")
    offset = f"{offset[:3]}:{offset[3:]}"
    with_tz = f"{local}{offset}"

    keywords = list(dict.fromkeys([*info.keywords, *info.people]))
    # -E: values below are HTML-escaped (see _escape) so they survive the one-arg-per-line file.
    args = ["-m", "-E", "-overwrite_original", "-charset", "iptc=UTF8", "-api", "QuickTimeUTC=1"]

    # XMP (all formats). The first assignment of a list tag replaces existing values.
    args += [
        f"-XMP-dc:Description={info.caption}",
        f"-XMP-photoshop:Headline={info.headline}",
        f"-XMP-photoshop:DateCreated={with_tz}",
        f"-XMP-xmp:CreateDate={with_tz}",
        f"-XMP-dc:Identifier={info.media_id}",
        f"-XMP-dc:Source=remini:post/{info.post_id}",
        f"-XMP-dc:Relation={f'remini:album/{info.group_id}' if info.group_id else ''}",
        f"-XMP-dc:Creator={info.creator or ''}",
        "-XMP-dc:Subject=",
        "-XMP-iptcExt:PersonInImage=",
    ]
    args += [f"-XMP-dc:Subject={k}" for k in keywords]
    args += [f"-XMP-iptcExt:PersonInImage={p}" for p in info.people]

    if ext in VIDEO_EXTS:
        args += [f"-Keys:CreationDate={with_tz}", f"-Keys:Description={info.caption}"]
        if not keep_container_dates:
            # QuickTime stores UTC; QuickTimeUTC=1 makes exiftool convert from the offset.
            args += [
                f"-QuickTime:CreateDate={with_tz}",
                f"-QuickTime:ModifyDate={with_tz}",
                f"-QuickTime:TrackCreateDate={with_tz}",
                f"-QuickTime:TrackModifyDate={with_tz}",
                f"-QuickTime:MediaCreateDate={with_tz}",
                f"-QuickTime:MediaModifyDate={with_tz}",
            ]
    else:
        args += [
            f"-EXIF:DateTimeOriginal={local}",
            f"-EXIF:CreateDate={local}",
            f"-EXIF:OffsetTimeOriginal={offset}",
            f"-EXIF:OffsetTimeDigitized={offset}",
            f"-EXIF:ImageDescription={info.caption}",
        ]
        if ext in IPTC_EXTS:
            caption = info.caption.encode()[:IPTC_CAPTION_MAX].decode(errors="ignore")
            args += [
                "-IPTC:CodedCharacterSet=UTF8",
                f"-IPTC:Caption-Abstract={caption}",
                f"-IPTC:Headline={info.headline[:256]}",
                f"-IPTC:DateCreated={when:%Y:%m:%d}",
                f"-IPTC:TimeCreated={when:%H:%M:%S}{offset}",
                f"-IPTC:Source=remini:post/{info.post_id}",
                "-IPTC:Keywords=",
            ]
            args += [f"-IPTC:Keywords={k[:64]}" for k in keywords]
    return args


def write(path: Path, info: MediaInfo, *, keep_container_dates: bool = False) -> None:
    """Write tags in place and set the file's mtime to the resolved time."""
    ext = path.suffix.lstrip(".").lower()
    if not is_taggable(ext):
        _set_mtime(path, info.when)
        return
    # Args go through a file, not argv, so long captions and any characters are safe.
    args = build_args(info, ext, keep_container_dates=keep_container_dates)
    proc = subprocess.run(
        [exiftool_path(), "-@", "-", str(path)],
        input="\n".join(_escape(a) for a in args) + "\n",
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or "1 image files updated" not in proc.stdout:
        raise ExifToolError((proc.stderr or proc.stdout).strip()[:500])
    _set_mtime(path, info.when)


def read_container_time(path: Path) -> dt.datetime | None:
    """A video's QuickTime CreateDate as aware UTC, or None if unset/zeroed."""
    proc = subprocess.run(
        [
            exiftool_path(),
            "-j",
            "-api",
            "QuickTimeUTC=1",
            "-d",
            "%Y-%m-%dT%H:%M:%S%z",
            "-QuickTime:CreateDate",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    try:
        value = json.loads(proc.stdout)[0].get("CreateDate")
        return dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%S%z").astimezone(dt.UTC)
    except (ValueError, IndexError, TypeError, KeyError):
        return None


def _escape(arg: str) -> str:
    """`-TAG=value` → value HTML-escaped with newlines as &#10; (decoded again by -E)."""
    if "=" not in arg or not arg.startswith("-"):
        return arg
    tag, value = arg.split("=", 1)
    value = html.escape(value, quote=False).replace("\r\n", "\n").replace("\n", "&#10;")
    return f"{tag}={value}"


def read_identifier(path: Path) -> str | None:
    """The media id we wrote into XMP-dc:Identifier, if any (recognizes our own files)."""
    proc = subprocess.run(
        [exiftool_path(), "-s3", "-XMP-dc:Identifier", str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.stdout.strip() or None


def is_taggable(ext: str) -> bool:
    return ext.lower() in IMAGE_EXTS | VIDEO_EXTS


def _set_mtime(path: Path, when: dt.datetime) -> None:
    ts = when.timestamp()
    os.utime(path, (ts, ts))
