"""Command-line entry point. Every command is one-shot."""

from __future__ import annotations

import datetime as dt
import logging
from collections import Counter
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import typer

from remini_dl.annotate import Annotator
from remini_dl.auth import load_credentials, save_credentials
from remini_dl.client import AuthError, Client, SessionExpired
from remini_dl.config import Config, load_config
from remini_dl.download import MAX_ATTEMPTS, DownloadStats, run_downloads
from remini_dl.feeds import Feed, local_date, select_feeds, walk_feed
from remini_dl.lock import AlreadyRunning, run_lock
from remini_dl.models import parse_profile
from remini_dl.staging import edit_in_place
from remini_dl.store import Store
from remini_dl.sync import sync_all

app = typer.Typer(no_args_is_help=True, add_completion=False)

EXIT_PARTIAL = 1
EXIT_AUTH = 2
EXIT_FATAL = 3


@dataclass
class State:
    config: Config = field(default_factory=Config)


state = State()


@app.callback()
def main(
    config: Path | None = typer.Option(None, "--config", "-c", help="YAML config file"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    state.config = load_config(config)


def _client() -> Client:
    try:
        creds = load_credentials(state.config.state_dir)
    except AuthError as e:
        typer.echo(f"Auth failed: {e}", err=True)
        raise typer.Exit(EXIT_AUTH) from e
    return Client(creds, api_delay=state.config.api_delay)


@app.command()
def login(
    email: str = typer.Option(..., prompt=True),
    password: str = typer.Option(..., prompt=True, hide_input=True),
) -> None:
    """Log in once with your password and save the remember-me token (password is not stored)."""
    with Client() as client:
        try:
            creds = client.login_with_password(email, password)
        except AuthError as e:
            typer.echo(f"Login failed: {e}", err=True)
            raise typer.Exit(EXIT_AUTH) from e
    path = save_credentials(creds, state.config.state_dir)
    typer.echo(f"Logged in as user {client.session.user_id}; token saved to {path}")


@app.command()
def discover(
    count: bool = typer.Option(False, "--count", help="Walk each feed back to --since and count"),
    since: dt.datetime | None = typer.Option(None, formats=["%Y-%m-%d"], help="Default: config"),
) -> None:
    """List the feeds selected by the config; optionally count what a sync would fetch."""
    cfg = state.config
    since_date = since.date() if since else cfg.since
    try:
        with _client() as client:
            session = client.login_with_token()
            children = parse_profile(client.adult_profile(dt.date.today().isoformat()))
            feeds = select_feeds(children, cfg)

            typer.echo(f"User {session.user_id}: {session.first_name} {session.last_name}")
            for c in children:
                typer.echo(f"  child {c.id}: {c.name} (tz {c.tz or '-'}, {len(c.frames)} frames)")
            typer.echo(f"\n{len(feeds)} feeds selected:")
            if not count:
                for f in feeds:
                    typer.echo(f"  {f.key:>14}  {f.name}")
                return

            typer.echo(f"Counting posts created on/after {since_date} ({cfg.timezone})…\n")
            header = (
                f"  {'feed':>14}  {'posts':>5} {'drafts':>6} {'img':>5} {'vid':>4} {'file':>4}  "
            )
            typer.echo(header + f"{'range':<23}  name")
            all_media: dict[str, str] = {}
            totals: Counter[str] = Counter()
            for f in feeds:
                posts = {}
                for page in walk_feed(client, f, cfg, since=since_date):
                    for p in page.posts:
                        if local_date(p.time_created, cfg.tz) >= since_date:
                            posts[p.id] = p
                media = {m.id: m.type for p in posts.values() for m in p.media}
                all_media.update(media)
                types = Counter(media.values())
                drafts = sum(p.is_draft for p in posts.values())
                dates = sorted(local_date(p.time_created, cfg.tz) for p in posts.values())
                span = f"{dates[0]} … {dates[-1]}" if dates else "-"
                totals.update(posts=len(posts), drafts=drafts)
                typer.echo(
                    f"  {f.key:>14}  {len(posts):>5} {drafts:>6} {types['image']:>5} "
                    f"{types['video']:>4} {types['datafile']:>4}  {span:<23}  {f.name}"
                )
            unique = Counter(all_media.values())
            typer.echo(
                f"\nTotal: {totals['posts']} posts ({totals['drafts']} drafts); unique media "
                f"{len(all_media)}: {unique['image']} images, {unique['video']} videos, "
                f"{unique['datafile']} files"
            )
    except AuthError as e:
        typer.echo(f"Auth failed: {e}", err=True)
        raise typer.Exit(EXIT_AUTH) from e


def _filter_feeds(feeds: list[Feed], wanted: list[str]) -> list[Feed]:
    """--feed accepts a key (frame-123) or a bare id."""
    if not wanted:
        return feeds
    picked = [f for f in feeds if f.key in wanted or str(f.id) in wanted]
    missing = set(wanted) - {f.key for f in picked} - {str(f.id) for f in picked}
    if missing:
        typer.echo(
            f"Unknown feeds (see `remini-dl discover`): {', '.join(sorted(missing))}", err=True
        )
        raise typer.Exit(EXIT_FATAL)
    return picked


@app.command()
def sync(
    dry_run: bool = typer.Option(False, "--dry-run", help="Walk and report, but save nothing"),
    full: bool = typer.Option(False, "--full", help="Ignore watermarks; re-walk back to --since"),
    since: dt.datetime | None = typer.Option(None, formats=["%Y-%m-%d"], help="Default: config"),
    feed: list[str] = typer.Option([], "--feed", help="Only this feed (key or id); repeatable"),
    download: bool = typer.Option(True, "--download/--no-download", help="Fetch queued media"),
    max_downloads: int | None = typer.Option(None, help="Cap downloads this run (default: config)"),
) -> None:
    """Walk feeds, record new posts and media, then download what is queued."""
    cfg = state.config
    since_date = since.date() if since else cfg.since
    limit = max_downloads if max_downloads is not None else cfg.max_downloads_per_run
    try:
        with run_lock(cfg.state_dir / "sync.lock"):
            code = _sync_and_download(cfg, since_date, dry_run, full, feed, download, limit)
    except AlreadyRunning as e:
        typer.echo(f"Skipping: {e}")
        raise typer.Exit(0) from e
    if not dry_run:
        _ping(cfg, code)
    raise typer.Exit(code)


def _sync_and_download(
    cfg: Config,
    since: dt.date,
    dry_run: bool,
    full: bool,
    feeds: list[str],
    download: bool,
    limit: int | None,
) -> int:
    code = _sync(cfg, since, dry_run=dry_run, full=full, feed_filter=feeds)
    if code in (0, EXIT_PARTIAL) and download and not dry_run:
        code = max(code, _download(cfg, limit))
    return code


@app.command("run")
def run_all() -> None:
    """Scheduled job: sync + download, then (if available) face scan + match, then export."""
    cfg = state.config
    log = logging.getLogger("remini_dl")
    try:
        with run_lock(cfg.state_dir / "sync.lock"):
            code = _sync_and_download(
                cfg, cfg.since, False, False, [], True, cfg.max_downloads_per_run
            )
            if code in (0, EXIT_PARTIAL):
                code = max(code, _faces_and_export(cfg, log))
    except AlreadyRunning as e:
        typer.echo(f"Skipping: {e}")
        raise typer.Exit(0) from e
    _ping(cfg, code)
    raise typer.Exit(code)


def _faces_and_export(cfg: Config, log: logging.Logger) -> int:
    """Face scan + match, then export: separate steps, so a face failure never blocks the
    export (videos and already-matched photos still get exported)."""
    code = 0
    try:
        from remini_dl import faces
    except ImportError:
        faces = None  # image without the faces extra: export by teacher tags only
    if faces is not None and (cfg.state_dir / "faces.sqlite").exists():
        try:
            stats = faces.scan(cfg)
            typer.echo(
                f"Faces: scanned {stats.get('images', 0)} images, {stats.get('faces', 0)} faces"
            )
            try:
                _, summary = faces.match(cfg, _match_params(cfg))
                typer.echo(f"Faces: photos matched {summary['photos_matched']}")
            except ValueError as e:  # no labels yet
                typer.echo(f"Faces: matching skipped ({e})")
        except Exception:
            log.exception("face scan/match failed")
            code = EXIT_PARTIAL
    if cfg.library_dir is not None:
        from remini_dl import library

        try:
            store = Store(cfg.db_path)
            try:
                stats, stale = library.export(cfg, store)
            finally:
                store.close()
            typer.echo("Export: " + ", ".join(f"{k} {v}" for k, v in sorted(stats.items())))
            if stale:
                typer.echo(
                    f"Export: {len(stale)} library copies no longer qualify; "
                    "see `remini-dl export --list-stale`"
                )
            if stats["failed"]:
                code = EXIT_PARTIAL  # details were logged; the next run retries them
        except Exception:
            log.exception("export failed")
            code = EXIT_PARTIAL
    return code


def _ping(cfg: Config, code: int) -> None:
    """Report the exit code to a healthchecks.io-style monitor (never fails the run)."""
    if not cfg.ping_url:
        return
    try:
        httpx.get(f"{cfg.ping_url.rstrip('/')}/{code}", timeout=10)
    except httpx.HTTPError as e:
        logging.getLogger("remini_dl").warning("ping failed: %s", e)


def _sync(cfg: Config, since: dt.date, *, dry_run: bool, full: bool, feed_filter: list[str]) -> int:
    store = Store(cfg.db_path)
    mode = "dry-run" if dry_run else ("full" if full else "incremental")
    run_id = None if dry_run else store.start_run(mode)
    stats: dict = {}
    try:
        with _client() as client, store.transaction(rollback=dry_run):
            client.login_with_token()
            children = parse_profile(client.adult_profile(dt.date.today().isoformat()))
            feeds = _filter_feeds(select_feeds(children, cfg), feed_filter)
            typer.echo(f"{mode} sync of {len(feeds)} feeds, posts since {since}")

            results = sync_all(client, store, feeds, cfg, full=full, since=since)

            typer.echo(
                f"\n  {'feed':>14}  {'pages':>5} {'seen':>5} {'new':>5} {'chg':>4} {'media+':>6}"
            )
            for r in results:
                line = f"  {r.feed:>14}  {r.pages:>5} {r.posts_seen:>5} {r.new_posts:>5} "
                line += f"{r.changed_posts:>4} {r.new_media:>6}"
                typer.echo(line + (f"  ERROR {r.error}" if r.error else ""))

            draft_cutoff = dt.datetime.now(dt.UTC) - dt.timedelta(days=cfg.draft_grace_days)
            queue = store.download_queue(
                draft_cutoff=draft_cutoff,
                include_datafiles=cfg.include_datafiles,
                max_attempts=MAX_ATTEMPTS,
            )
            by_type = Counter(row["type"] for row in queue)
            held = store.held_drafts(draft_cutoff=draft_cutoff)
            stats = {
                "feeds": len(results),
                "failed_feeds": [r.feed for r in results if r.error],
                "new_posts": sum(r.new_posts for r in results),
                "new_media": sum(r.new_media for r in results),
                "queued": len(queue),
                "held_drafts": held,
                "media_status": store.media_counts(),
            }
            typer.echo(
                f"\nQueued for download: {len(queue)} ({by_type['image']} images, "
                f"{by_type['video']} videos, {by_type['datafile']} files); "
                f"{held} draft media held until {cfg.draft_grace_days} days old"
            )
            if dry_run:
                typer.echo("Dry run: nothing was saved.")
    except (AuthError, SessionExpired) as e:
        typer.echo(f"Auth failed: {e} — if this persists, run `remini-dl login` again", err=True)
        _finish(store, run_id, stats, str(e))
        return EXIT_AUTH
    except typer.Exit:
        _finish(store, run_id, stats, "aborted")
        raise
    except Exception as e:
        logging.getLogger("remini_dl").exception("sync failed")
        _finish(store, run_id, stats, f"{type(e).__name__}: {e}")
        return EXIT_FATAL
    _finish(store, run_id, stats, None)
    return EXIT_PARTIAL if stats.get("failed_feeds") else 0


def _finish(store: Store, run_id: int | None, stats: dict, error: str | None) -> None:
    if run_id is not None:
        store.finish_run(run_id, stats, error)
    store.close()


@app.command("download")
def download_cmd(
    max_downloads: int | None = typer.Option(None, help="Cap downloads this run (default: config)"),
) -> None:
    """Download what is already queued, without walking the feeds."""
    cfg = state.config
    limit = max_downloads if max_downloads is not None else cfg.max_downloads_per_run
    try:
        with run_lock(cfg.state_dir / "sync.lock"):
            code = _download(cfg, limit)
    except AlreadyRunning as e:
        typer.echo(f"Skipping: {e}")
        code = 0
    raise typer.Exit(code)


def _download(cfg: Config, limit: int | None) -> int:
    if not cfg.out_dir.is_dir():
        typer.echo(
            f"Output directory {cfg.out_dir} does not exist (is the share mounted?)", err=True
        )
        return EXIT_FATAL
    store = Store(cfg.db_path)
    run_id = store.start_run("download")
    started = dt.datetime.now()

    def progress(i: int, total: int, media_id: str) -> None:
        if i % 25 == 0 or i == total:
            elapsed = int((dt.datetime.now() - started).total_seconds())
            typer.echo(f"  {i}/{total}  {elapsed // 60}m{elapsed % 60:02d}s")

    stats = DownloadStats()
    try:
        stats = run_downloads(store, cfg, limit=limit, on_progress=progress)
    except Exception as e:
        logging.getLogger("remini_dl").exception("download failed")
        _finish(store, run_id, vars(stats), f"{type(e).__name__}: {e}")
        return EXIT_FATAL
    counts = store.media_counts()
    typer.echo(
        f"Downloaded {stats.downloaded} files ({stats.bytes / 1e6:.1f} MB), {stats.failed} failed, "
        f"{stats.tag_errors} tagging errors. "
        f"Totals: {counts.get('downloaded', 0)} downloaded, {counts.get('pending', 0)} pending, "
        f"{counts.get('failed', 0)} failed."
    )
    for err in stats.errors[:10]:
        typer.echo(f"  ! {err}", err=True)
    _finish(store, run_id, {**vars(stats), "errors": stats.errors[:50]}, None)
    return EXIT_PARTIAL if stats.failed else 0


@app.command("rewrite-metadata")
def rewrite_metadata(
    all_files: bool = typer.Option(
        False, "--all", help="Re-tag every downloaded file, not just untagged/failed ones"
    ),
) -> None:
    """(Re)write dates and tags into files that are already downloaded."""
    cfg = state.config
    try:
        with run_lock(cfg.state_dir / "sync.lock"):
            store = Store(cfg.db_path)
            annotator = Annotator(store, cfg)
            rows = store.downloaded_media(only_untagged=not all_files)
            done = missing = errors = 0
            for row in rows:
                path = cfg.out_dir / row["local_path"]
                if not path.exists():
                    missing += 1  # cleaned up by the user: fine, never re-fetched
                    continue
                with edit_in_place(path, cfg.state_dir) as local:  # no in-place edits on SMB
                    ann = annotator.annotate(local, row, annotator.context(row))
                annotator.record(row["media_id"], ann)
                errors += bool(ann.error)
                done += 1
            store.close()
    except AlreadyRunning as e:
        typer.echo(f"Skipping: {e}")
        raise typer.Exit(0) from e
    typer.echo(f"Tagged {done} files ({errors} errors); {missing} no longer on disk.")
    raise typer.Exit(EXIT_PARTIAL if errors else 0)


@app.command("export")
def export_cmd(
    dry_run: bool = typer.Option(False, "--dry-run", help="Report what would be exported"),
    list_stale: bool = typer.Option(
        False, "--list-stale", help="Also print library copies that no longer show my children"
    ),
) -> None:
    """Copy photos/videos showing my children into library_dir (see README for the rules)."""
    from remini_dl import library

    cfg = state.config
    try:
        # A dry run only reads, so it may run alongside a sync.
        with nullcontext() if dry_run else run_lock(cfg.state_dir / "sync.lock"):
            store = Store(cfg.db_path)
            try:
                stats, stale = library.export(cfg, store, dry_run=dry_run)
            finally:
                store.close()
    except AlreadyRunning as e:
        typer.echo(f"Skipping: {e}")
        raise typer.Exit(0) from e
    except (ValueError, FileNotFoundError) as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(EXIT_FATAL) from e
    typer.echo(
        ("Dry run: " if dry_run else "") + ", ".join(f"{k} {v}" for k, v in sorted(stats.items()))
    )
    if stale and list_stale:
        typer.echo("Library copies that no longer show any of my children (not deleted):")
        for path in stale:
            typer.echo(f"  {path}")
    elif stale:
        typer.echo(f"{len(stale)} library copies no longer qualify; list them with --list-stale")
    if stats["failed"]:
        raise typer.Exit(EXIT_PARTIAL)


faces_app = typer.Typer(no_args_is_help=True, help="Face detection and clustering (extra: faces)")
app.add_typer(faces_app, name="faces")


@faces_app.command("scan")
def faces_scan(limit: int | None = typer.Option(None, help="Scan at most N new images")) -> None:
    """Detect and embed faces in downloaded images that haven't been scanned."""
    from remini_dl import faces

    started = dt.datetime.now()

    def progress(i: int, total: int) -> None:
        if i % 100 == 0 or i == total:
            elapsed = int((dt.datetime.now() - started).total_seconds())
            typer.echo(f"  {i}/{total}  {elapsed // 60}m{elapsed % 60:02d}s")

    stats = faces.scan(state.config, limit=limit, progress=progress)
    typer.echo(
        f"Scanned {stats.get('images', 0)} images: {stats.get('faces', 0)} faces, "
        f"{stats.get('errors', 0)} unreadable, {stats.get('missing', 0)} missing on disk."
    )


@faces_app.command("bench")
def faces_bench(n: int = typer.Option(20, help="Photos to test")) -> None:
    """Check the face model runs here and agrees with the stored scan (writes nothing)."""
    import json

    from remini_dl import faces

    try:
        result = faces.bench(state.config, n)
    except ValueError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(EXIT_FATAL) from e
    typer.echo(json.dumps(result, indent=1))
    raise typer.Exit(0 if result["agrees"] else EXIT_FATAL)


@faces_app.command("cluster")
def faces_cluster(
    min_cluster_size: int = typer.Option(5),
    min_samples: int = typer.Option(3),
    min_score: float = typer.Option(0.6, help="Detector confidence threshold"),
    min_face: int = typer.Option(40, help="Ignore faces smaller than this (px)"),
) -> None:
    """Cluster scanned faces (HDBSCAN) and write an HTML contact sheet to state/faces/."""
    from remini_dl import faces

    params = faces.ClusterParams(min_score, min_face, min_cluster_size, min_samples)
    run, summary = faces.cluster(state.config, params)
    path = faces.report(state.config, run, faces.faces_dir(state.config) / f"clusters-{run}.html")
    typer.echo(f"Run {run}: {summary}")
    typer.echo(f"Report: {path}")


@faces_app.command("label")
def faces_label(
    name: str = typer.Option(..., "--name", help="Child's name, or '-' for not one of mine"),
    cluster: int | None = typer.Option(None, help="Label every face in this cluster"),
    run: str | None = typer.Option(None, help="Clustering run (default: latest)"),
    face: list[int] = typer.Option([], "--face", help="Face id; repeatable"),
) -> None:
    """Attach a name to faces: a whole cluster, or individual faces (manual labels win)."""
    from remini_dl import faces

    if cluster is None and not face:
        typer.echo("Give --cluster or --face", err=True)
        raise typer.Exit(EXIT_FATAL)
    n = faces.label(state.config, name, faces=face, run=run, cluster=cluster)
    typer.echo(f"Labeled {n} faces as {name!r}")


@faces_app.command("match")
def faces_match(
    floor: float | None = typer.Option(None, help="Default: config face_floor"),
    margin: float | None = typer.Option(None, help="Default: config face_margin"),
    margin_outside: float | None = typer.Option(None, help="Default: config face_margin_outside"),
    k: int = typer.Option(5, help="Neighbours averaged per reference group"),
) -> None:
    """Score every face against the labeled children and write a review sheet."""
    import json

    from remini_dl import faces

    params = _match_params(state.config, floor, margin, margin_outside, k)
    run, summary = faces.match(state.config, params)
    path = faces.match_report(
        state.config,
        run,
        faces.faces_dir(state.config) / f"matches-{run}.html",
        params,
        summary["flagged_clusters"],
    )
    typer.echo(json.dumps(summary, indent=1))
    typer.echo(f"Report: {path}")


@faces_app.command("app")
def faces_web_app(
    port: int = typer.Option(8765),
    host: str = typer.Option(
        "127.0.0.1", help="Bind address. Use 0.0.0.0 only inside Docker with a localhost-bound port"
    ),
    open_browser: bool = typer.Option(True, "--open/--no-open", help="Open it in your browser"),
) -> None:
    """Local web app: scan, pick your children's clusters, review matches."""
    import webbrowser

    from remini_dl import review

    if host not in ("127.0.0.1", "localhost", "::1"):
        typer.echo(
            f"Warning: listening on {host}. Anyone who can reach it can see the photos; "
            "map the port to 127.0.0.1 or use an SSH tunnel.",
            err=True,
        )
    server = review.serve(state.config, _match_params(state.config), port, host)
    url = f"http://127.0.0.1:{port}/"
    typer.echo(f"Face tagging app at {url}  (Ctrl-C to stop)")
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


faces_app.command("review", help="Alias for `faces app`.")(faces_web_app)


def _match_params(cfg: Config, floor=None, margin=None, margin_outside=None, k: int = 5):
    from remini_dl import faces

    return faces.MatchParams(
        k=k,
        floor=cfg.face_floor if floor is None else floor,
        margin=cfg.face_margin if margin is None else margin,
        margin_outside=cfg.face_margin_outside if margin_outside is None else margin_outside,
    )


if __name__ == "__main__":
    app()
