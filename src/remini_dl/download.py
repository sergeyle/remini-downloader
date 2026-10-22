"""Fetch queued media from the CDN into out_dir, one file at a time by default.

Each file streams to a `.part` file next to its destination, is checked (status, type, length)
and hashed, then renamed into place, so out_dir never contains half-written files.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import logging
import random
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from remini_dl import metadata
from remini_dl.annotate import Annotation, Annotator
from remini_dl.client import USER_AGENT
from remini_dl.config import Config
from remini_dl.layout import media_relpath
from remini_dl.staging import new_staging_file, publish
from remini_dl.store import Store, now_iso

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 5  # across runs; then the media is marked failed
RETRIES_PER_RUN = 4  # CDN 503s on videos are common and transient
CHUNK = 1 << 20


class PermanentError(Exception):
    """Retrying won't help (e.g. 404); mark the media failed right away."""


@dataclass
class Fetched:
    path: Path
    sha256: str  # of the bytes as served, before tagging
    bytes: int


@dataclass
class DownloadStats:
    downloaded: int = 0
    bytes: int = 0
    failed: int = 0
    tag_errors: int = 0
    errors: list[str] = field(default_factory=list)


class Downloader:
    def __init__(self, config: Config, http: httpx.Client | None = None) -> None:
        self.config = config
        self.http = http or httpx.Client(
            headers={"User-Agent": USER_AGENT}, timeout=httpx.Timeout(60, read=120)
        )

    def close(self) -> None:
        self.http.close()

    def fetch(self, url: str, dest: Path, prepare: Callable[[Path], None] | None = None) -> Fetched:
        """Download `url` to `dest` atomically, retrying transient failures. The file is fetched
        and `prepare`d (tagged) in local staging, then published to `dest` in one copy."""
        for attempt in range(RETRIES_PER_RUN + 1):
            try:
                return self._fetch_once(url, dest, prepare)
            except PermanentError:
                raise
            except (httpx.TransportError, httpx.HTTPStatusError, OSError, ValueError) as e:
                if attempt == RETRIES_PER_RUN:
                    raise
                wait = min(60.0, 3.0 * 2**attempt) + random.uniform(0, 1)
                log.warning("%s: %s; retrying in %.0fs", url, e, wait)
                time.sleep(wait)
        raise AssertionError("unreachable")

    def _fetch_once(self, url: str, dest: Path, prepare: Callable[[Path], None] | None) -> Fetched:
        local = new_staging_file(
            self.config.state_dir, dest.suffix
        )  # suffix tells exiftool the type
        digest = hashlib.sha256()
        size = 0
        try:
            with self.http.stream("GET", url) as resp:
                if resp.status_code in (403, 404, 410):
                    raise PermanentError(f"HTTP {resp.status_code}")
                resp.raise_for_status()
                if "text/html" in resp.headers.get("content-type", ""):
                    raise ValueError("got an HTML page instead of media")
                expected = resp.headers.get("content-length")
                with open(local, "wb") as f:
                    for chunk in resp.iter_bytes(CHUNK):
                        f.write(chunk)
                        digest.update(chunk)
                        size += len(chunk)
            if expected is not None and int(expected) != size:
                raise ValueError(f"truncated: got {size} of {expected} bytes")
            if size == 0:
                raise ValueError("empty response")
            if prepare is not None:
                prepare(local)
            publish(local, dest)
        finally:
            local.unlink(missing_ok=True)
        return Fetched(dest, digest.hexdigest(), size)


def run_downloads(
    store: Store,
    config: Config,
    *,
    limit: int | None = None,
    downloader: Downloader | None = None,
    on_progress: Callable[[int, int, str], None] | None = None,
) -> DownloadStats:
    """Download the queue (oldest posts first). Each file is committed as it completes."""
    draft_cutoff = dt.datetime.now(dt.UTC) - dt.timedelta(days=config.draft_grace_days)
    queue = store.download_queue(
        draft_cutoff=draft_cutoff,
        include_datafiles=config.include_datafiles,
        max_attempts=MAX_ATTEMPTS,
        limit=limit,
    )
    stats = DownloadStats()
    if not queue:
        return stats

    out_dir = config.out_dir
    own = downloader is None
    dl = downloader or Downloader(config)
    annotator = Annotator(store, config)
    contexts = {row["media_id"]: annotator.context(row) for row in queue}  # DB reads stay here

    def job(row) -> tuple:
        mid = row["media_id"]
        feed_name = annotator.feed_names.get(row["feed_key"], row["feed_key"])
        dest = out_dir / media_relpath(row, feed_name, config.tz, config.layout)
        taggable = metadata.is_taggable(dest.suffix.lstrip("."))
        annotation: list[Annotation] = []

        def prepare(part: Path) -> None:
            # Untaggable types (pdf, docx) still get the resolved date as their mtime.
            annotation.append(annotator.annotate(part, row, contexts[mid]))

        try:
            if dest.exists() and taggable and metadata.read_identifier(dest) == mid:
                # Our own file from a run that died between rename and DB update: replace it.
                result = dl.fetch(row["url"], dest, prepare)
            elif dest.exists():
                result = dl.fetch(row["url"], _alt_path(dest, mid), prepare)
                if not taggable and _sha256(dest) == result.sha256:
                    result.path.unlink()  # identical untagged leftover
                    result.path = dest
            else:
                result = dl.fetch(row["url"], dest, prepare)
            outcome = ("ok", (result, annotation[-1] if annotation else None))
        except PermanentError as e:
            outcome = ("permanent", str(e))
        except Exception as e:  # noqa: BLE001 — recorded per media, retried next run
            outcome = ("error", f"{type(e).__name__}: {e}")
        time.sleep(config.download_delay + random.uniform(0, config.download_delay / 2))
        return row, outcome

    workers = max(1, config.download_concurrency)
    pool = ThreadPoolExecutor(max_workers=workers) if workers > 1 else None
    results = pool.map(job, queue) if pool else (job(row) for row in queue)
    try:
        # DB writes stay on this thread; each UPDATE autocommits, so progress survives a crash.
        for i, (row, (kind, value)) in enumerate(results, start=1):
            mid = row["media_id"]
            if kind == "ok":
                value, ann = value
                if ann is not None:
                    annotator.record(mid, ann)
                    if ann.error:
                        stats.tag_errors += 1
                rel = value.path.relative_to(out_dir).as_posix()
                store.db.execute(
                    """UPDATE media SET status='downloaded', local_path=?, sha256=?,
                           bytes=?, downloaded_at=?, last_error=NULL WHERE media_id=?""",
                    (rel, value.sha256, value.bytes, now_iso(), mid),
                )
                stats.downloaded += 1
                stats.bytes += value.bytes
            else:
                attempts = row["attempts"] + 1
                failed = kind == "permanent" or attempts >= MAX_ATTEMPTS
                store.db.execute(
                    "UPDATE media SET attempts=?, last_error=?, status=? WHERE media_id=?",
                    (attempts, value, "failed" if failed else "pending", mid),
                )
                stats.failed += 1
                stats.errors.append(f"{mid}: {value}")
                log.warning("%s: %s (attempt %d)", mid, value, attempts)
            if on_progress:
                on_progress(i, len(queue), mid)
    finally:
        if pool:
            pool.shutdown(cancel_futures=True)
        if own:
            dl.close()
    return stats


def _alt_path(dest: Path, media_id: str) -> Path:
    return dest.with_name(f"{dest.stem}_{media_id}{dest.suffix}")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(CHUNK):
            digest.update(chunk)
    return digest.hexdigest()
