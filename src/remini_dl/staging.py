"""Write to network shares without ever deleting or rename-replacing a file there.

Over SMB (macOS client → Synology), "rename over an existing file" is carried out as a delete,
and Synology's recycle bin keeps every deleted file. exiftool's normal in-place edit (write a
temp copy, rename it over the original) therefore left one recycled copy per tagged file. So:
all editing happens in a local staging directory, and the share only ever sees
  - new files: copy to `<name>.part.<ext>`, then rename to a name that does not exist yet;
  - existing files: their contents rewritten in place (open + truncate + write).
"""

from __future__ import annotations

import os
import shutil
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


def staging_dir(state_dir: Path) -> Path:
    path = state_dir / "staging"
    path.mkdir(parents=True, exist_ok=True)
    return path


def new_staging_file(state_dir: Path, suffix: str) -> Path:
    return staging_dir(state_dir) / f"{uuid.uuid4().hex}{suffix}"


def publish(local: Path, dest: Path) -> None:
    """Place a finished local file at `dest` (keeping its mtime), without deletes on the share."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        shutil.copyfile(local, dest)  # rewrites contents in place
    else:
        part = dest.with_name(f"{dest.stem}.part{dest.suffix}")
        shutil.copyfile(local, part)
        try:
            os.rename(part, dest)  # target doesn't exist: a plain rename
        except BaseException:
            part.unlink(missing_ok=True)
            raise
    shutil.copystat(local, dest)


@contextmanager
def edit_in_place(path: Path, state_dir: Path) -> Iterator[Path]:
    """Yield a local copy of `path`; on success its contents (and mtime) are written back."""
    local = new_staging_file(state_dir, path.suffix)
    shutil.copy2(path, local)
    try:
        yield local
        publish(local, path)
    finally:
        local.unlink(missing_ok=True)
