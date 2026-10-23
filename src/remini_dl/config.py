"""Settings: an optional YAML file, with a few env-var overrides for container paths."""

from __future__ import annotations

import datetime as dt
import os
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

DEFAULT_CONFIG_PATH = Path("config.yaml")


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")

    out_dir: Path = Path("out")
    state_dir: Path = Path("state")

    # Feed selection: "auto" = every child on the account / every frame of the selected children.
    children: list[int] | Literal["auto"] = "auto"
    frames: list[int] | Literal["auto"] = "auto"
    exclude_frames: list[int] = Field(default_factory=list)

    since: dt.date = dt.date(2026, 8, 1)  # ignore posts created before this (local date)
    timezone: str = "America/Los_Angeles"
    lookback_days: int = 14  # incremental runs re-walk this far behind the newest known post
    draft_grace_days: int = 14  # download drafts once they are this old (from the DB; no re-walk)

    # Classroom responses are capped at ~260 posts and numberOfPosts counts albums there;
    # small pages are the only way to get everything (see findings).
    class_page_size: int = 3
    personal_page_size: int = 60
    max_pages: int = 500

    api_delay: float = 2.0
    download_delay: float = 1.5
    download_concurrency: int = 1
    max_downloads_per_run: int | None = None
    include_datafiles: bool = True

    # Face matching (extra `faces`). A face is a child if its similarity to the child's labeled
    # faces is >= face_floor and beats the closest competitor (other child, classmate cluster,
    # "not mine" faces) by face_margin in the child's own feeds, face_margin_outside elsewhere.
    face_floor: float = 0.30
    face_margin: float = -0.02  # reviewed: 216/219 found, 3 false (0.41 cut: 207, 3)
    face_margin_outside: float = 0.10
    # One name per child, used for PersonInImage/keywords and to line face labels up with
    # Remini tags (face labels must use these names). Default: the name in Remini.
    child_names: dict[int, str] = Field(default_factory=dict)

    # Curated library: copies of photos/videos showing my children (face-matched or tagged in
    # Remini), e.g. a Synology Photos folder. None disables `export`.
    library_dir: Path | None = None
    library_layout: str = "{yyyy}/{date}/{name}"

    # Optional healthchecks.io-style URL: `<ping_url>/<exit code>` is requested after every sync.
    ping_url: str | None = None

    layout: str = "{feed}/{yyyy}/{date}_{album}/{date}_{post_id}_{pos:02d}_{mid6}.{ext}"

    @field_validator("out_dir", "state_dir", "library_dir")
    @classmethod
    def _expand(cls, v: Path | None) -> Path | None:
        return v.expanduser() if v is not None else None

    @model_validator(mode="after")
    def _check(self) -> Config:
        ZoneInfo(self.timezone)  # raises for unknown zones
        if self.class_page_size > 5:
            raise ValueError("class_page_size > 5 silently loses posts (see findings)")
        return self

    @property
    def db_path(self) -> Path:
        return self.state_dir / "remini.sqlite"

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


def load_config(path: Path | None = None) -> Config:
    """Load from `path`, $REMINI_CONFIG, or ./config.yaml if present; then apply env overrides."""
    path = path or (Path(p) if (p := os.environ.get("REMINI_CONFIG")) else None)
    data: dict = {}
    if path is not None:
        data = yaml.safe_load(path.read_text()) or {}
    elif DEFAULT_CONFIG_PATH.exists():
        data = yaml.safe_load(DEFAULT_CONFIG_PATH.read_text()) or {}
    for env, key in (
        ("REMINI_OUT_DIR", "out_dir"),
        ("REMINI_STATE_DIR", "state_dir"),
        ("REMINI_PING_URL", "ping_url"),
        ("REMINI_LIBRARY_DIR", "library_dir"),
    ):
        if os.environ.get(env):
            data[key] = os.environ[env]
    return Config.model_validate(data)
