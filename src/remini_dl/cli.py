"""Command-line entry point. Every command is one-shot."""

from __future__ import annotations

import datetime as dt
import logging
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import typer

from remini_dl.auth import load_credentials, save_credentials
from remini_dl.client import AuthError, Client
from remini_dl.config import Config, load_config
from remini_dl.feeds import local_date, select_feeds, walk_feed
from remini_dl.models import parse_profile

app = typer.Typer(no_args_is_help=True, add_completion=False)

EXIT_AUTH = 2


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


if __name__ == "__main__":
    app()
