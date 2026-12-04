"""Local web app for tagging your children: `remini-dl faces app`.

Setup (scan + cluster) → step 1, choose your children's clusters → step 2, review matches.
Serves on 127.0.0.1 only (faces of other children never leave the machine). Every decision is
written to state/faces.sqlite immediately, logged, and can be undone from the History panel.
Mutating requests must carry a per-process token embedded in the page, so other sites open
in the same browser can't post labels.
"""

from __future__ import annotations

import json
import logging
import secrets
import sqlite3
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from urllib.parse import unquote, urlparse

from remini_dl import faces
from remini_dl.config import Config

log = logging.getLogger(__name__)


class ReviewApp:
    def __init__(self, config: Config, params: faces.MatchParams) -> None:
        self.config = config
        self.params = params
        self.token = secrets.token_urlsafe(24)
        # All database access goes through this lock, reads included: SQLite's unix VFS can
        # deadlock when threads open and close connections to the same file concurrently
        # (the page fetches dozens of crops in parallel). One local user doesn't need more.
        self.lock = threading.RLock()
        self.scan_progress = {"running": False, "done": 0, "total": 0, "error": None}

    def page(self) -> bytes:
        html = resources.files("remini_dl").joinpath("review.html").read_text()
        return html.replace("__TOKEN__", self.token).encode()

    def state(self) -> dict:
        return faces.review_data(self.config, self.params)

    def status(self) -> dict:
        return faces.status(self.config) | {"scan": dict(self.scan_progress)}

    def start_scan(self) -> dict:
        if self.scan_progress["running"]:
            return self.status()

        def progress(done: int, total: int) -> None:
            self.scan_progress.update(done=done, total=total)

        def work() -> None:
            try:
                faces.scan(self.config, progress=progress)
            except Exception as e:  # noqa: BLE001
                log.exception("scan failed")
                self.scan_progress["error"] = str(e)
            finally:
                self.scan_progress["running"] = False

        self.scan_progress.update(running=True, done=0, total=0, error=None)
        threading.Thread(target=work, daemon=True).start()
        return self.status()

    def cluster(self) -> dict:
        with self.lock:
            run, summary = faces.cluster(self.config, faces.ClusterParams())
        return summary | {"run": run}

    def assign(self, body: dict) -> dict:
        cluster = int(body["cluster"])
        with self.lock:
            if body.get("name") is None:
                n = faces.unassign_cluster(self.config, cluster)
            else:
                n = faces.label(self.config, str(body["name"]), cluster=cluster)
        return {"changed": n}

    def undo(self, body: dict) -> dict:
        with self.lock:
            event = faces.revert(self.config, body.get("event"))
        return {"reverted": event}

    def label(self, body: dict) -> dict:
        ids = [int(i) for i in body.get("faces", [])]
        name = body.get("name")
        with self.lock:
            if name is None:
                n = faces.unlabel(self.config, ids)
            else:
                n = faces.label(self.config, str(name), faces=ids)
        return {"changed": n}

    def photo_label(self, body: dict) -> dict:
        with self.lock:
            state = body.get("state", True if body.get("present", True) else None)
            faces.set_photo_label(self.config, str(body["media"]), str(body["name"]), state)
        return faces.photo_faces(self.config, str(body["media"]))

    def rematch(self) -> dict:
        with self.lock:
            _, summary = faces.match(self.config, self.params)
        return summary

    def crop(self, face_id: int) -> Path | None:
        db = faces._connect_uri(self.config)
        row = db.execute("SELECT crop_path FROM faces WHERE id=?", (face_id,)).fetchone()
        db.close()
        return faces.faces_dir(self.config) / row[0] if row and row[0] else None

    def photo(self, media_id: str) -> Path | None:
        """Only files the download DB knows about: no path traversal through the URL."""
        db = sqlite3.connect(f"file:{self.config.db_path}?mode=ro", uri=True)
        row = db.execute(
            "SELECT local_path FROM media WHERE media_id=? AND status='downloaded'", (media_id,)
        ).fetchone()
        db.close()
        return self.config.out_dir / row[0] if row else None


def make_handler(app: ReviewApp) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args) -> None:
            log.debug(fmt, *args)

        def _send(self, status: int, body: bytes, ctype: str, cache: bool = False) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "max-age=3600" if cache else "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, data, status: int = 200) -> None:
            self._send(status, json.dumps(data).encode(), "application/json")

        def _file(self, path: Path | None, ctype: str) -> None:
            if path is None or not path.is_file():
                self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain")
                return
            self._send(HTTPStatus.OK, path.read_bytes(), ctype, cache=True)

        def do_GET(self) -> None:
            url = urlparse(self.path)
            parts = [unquote(p) for p in url.path.strip("/").split("/") if p]
            try:
                with app.lock:
                    self._get(parts)
            except Exception as e:  # noqa: BLE001 — report to the page, keep serving
                log.exception("GET %s", self.path)
                self._json({"error": str(e)}, HTTPStatus.INTERNAL_SERVER_ERROR)

        def _get(self, parts: list[str]) -> None:
            if not parts:
                self._send(HTTPStatus.OK, app.page(), "text/html; charset=utf-8")
            elif parts == ["api", "state"]:
                self._json(app.state())
            elif parts == ["api", "status"]:
                self._json(app.status())
            elif parts == ["api", "clusters"]:
                self._json(faces.cluster_overview(app.config))
            elif parts == ["api", "history"]:
                self._json(faces.history(app.config))
            elif len(parts) == 4 and parts[:2] == ["api", "photo"] and parts[3] == "faces":
                self._json(faces.photo_faces(app.config, parts[2]))
            elif len(parts) == 2 and parts[0] == "crop" and parts[1].isdigit():
                self._file(app.crop(int(parts[1])), "image/jpeg")
            elif len(parts) == 2 and parts[0] == "photo":
                path = app.photo(parts[1])
                ctype = "image/png" if path and path.suffix.lower() == ".png" else "image/jpeg"
                self._file(path, ctype)
            else:
                self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain")

        def do_POST(self) -> None:
            if not secrets.compare_digest(self.headers.get("X-Review-Token", ""), app.token):
                self._send(HTTPStatus.FORBIDDEN, b"bad token", "text/plain")
                return
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
                with app.lock:
                    self._post(body)
            except Exception as e:  # noqa: BLE001
                log.exception("POST %s", self.path)
                self._json({"error": str(e)}, HTTPStatus.INTERNAL_SERVER_ERROR)

        def _post(self, body: dict) -> None:
            if self.path == "/api/label":
                self._json(app.label(body))
            elif self.path == "/api/photo_label":
                self._json(app.photo_label(body))
            elif self.path == "/api/rematch":
                self._json(app.rematch())
            elif self.path == "/api/assign":
                self._json(app.assign(body))
            elif self.path == "/api/undo":
                self._json(app.undo(body))
            elif self.path == "/api/scan":
                self._json(app.start_scan())
            elif self.path == "/api/cluster":
                self._json(app.cluster())
            else:
                self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain")

    return Handler


def serve(
    config: Config, params: faces.MatchParams, port: int, host: str = "127.0.0.1"
) -> ThreadingHTTPServer:
    app = ReviewApp(config, params)
    ThreadingHTTPServer.request_queue_size = 64  # the grid loads many thumbnails at once
    return ThreadingHTTPServer((host, port), make_handler(app))
