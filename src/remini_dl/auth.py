"""Where credentials come from: env vars, or a token file written by `remini-dl login`."""

from __future__ import annotations

import json
import os
from pathlib import Path

from remini_dl.client import AuthError, Credentials

AUTH_FILE = "auth.json"


def state_dir() -> Path:
    return Path(os.environ.get("REMINI_STATE_DIR", "state"))


def save_credentials(creds: Credentials, directory: Path | None = None) -> Path:
    directory = directory or state_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / AUTH_FILE
    # Create with 0600 from the start rather than chmod-ing afterwards.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"email": creds.email, "token": creds.token}, f)
    return path


def load_credentials(directory: Path | None = None) -> Credentials:
    """REMINI_EMAIL + REMINI_TOKEN env vars win; otherwise the saved token file."""
    email, token = os.environ.get("REMINI_EMAIL"), os.environ.get("REMINI_TOKEN")
    if email and token:
        return Credentials(email=email, token=token)
    path = (directory or state_dir()) / AUTH_FILE
    try:
        data = json.loads(path.read_text())
        return Credentials(email=data["email"], token=data["token"])
    except FileNotFoundError:
        raise AuthError(
            f"no credentials: run `remini-dl login` (writes {path}) "
            "or set REMINI_EMAIL and REMINI_TOKEN"
        ) from None
    except (KeyError, ValueError) as e:
        raise AuthError(f"malformed {path}: {e}") from e
