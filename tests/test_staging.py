import os

from remini_dl.staging import edit_in_place, new_staging_file, publish


def test_publish_new_file_via_rename_and_keeps_mtime(tmp_path):
    local = tmp_path / "local.jpg"
    local.write_bytes(b"new")
    os.utime(local, (1_700_000_000, 1_700_000_000))
    dest = tmp_path / "share" / "a" / "x.jpg"
    publish(local, dest)
    assert dest.read_bytes() == b"new"
    assert dest.stat().st_mtime == 1_700_000_000
    assert sorted(p.name for p in dest.parent.iterdir()) == ["x.jpg"]  # no .part left


def test_publish_existing_file_rewrites_contents_in_place(tmp_path):
    dest = tmp_path / "x.jpg"
    dest.write_bytes(b"old old old")
    inode = dest.stat().st_ino
    local = tmp_path / "local.jpg"
    local.write_bytes(b"new")
    publish(local, dest)
    assert dest.read_bytes() == b"new"
    assert dest.stat().st_ino == inode  # same file: nothing was deleted or replaced


def test_edit_in_place(tmp_path):
    dest = tmp_path / "x.jpg"
    dest.write_bytes(b"before")
    inode = dest.stat().st_ino
    with edit_in_place(dest, tmp_path / "state") as local:
        assert local.parent == tmp_path / "state" / "staging" and local.suffix == ".jpg"
        local.write_bytes(b"after")
    assert dest.read_bytes() == b"after" and dest.stat().st_ino == inode
    assert not list((tmp_path / "state" / "staging").iterdir())


def test_edit_in_place_failure_leaves_original(tmp_path):
    dest = tmp_path / "x.jpg"
    dest.write_bytes(b"before")
    try:
        with edit_in_place(dest, tmp_path / "state") as local:
            local.write_bytes(b"half")
            raise RuntimeError
    except RuntimeError:
        pass
    assert dest.read_bytes() == b"before"


def test_staging_names_unique(tmp_path):
    assert new_staging_file(tmp_path, ".jpg") != new_staging_file(tmp_path, ".jpg")
