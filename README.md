# remini-dl

Mirrors Remini daycare feeds (classroom and personal) to a directory: photos, videos and
attachments, with dates, captions and tagged children written into each file. A SQLite database
tracks what was downloaded, so files can be cleaned up later without ever being fetched again.

One-shot by design: each run logs in, walks the feeds incrementally, downloads what's new and
exits. Schedule it (Synology Task Scheduler, cron); nothing runs in between.

See `remini-api-findings.md` for the observed API behaviour.

## Commands

```
remini-dl login                 # once: prompts for the password, stores only a remember-me token
remini-dl discover [--count]    # list selected feeds; --count sizes a sync
remini-dl sync                  # walk feeds, then download and tag what's queued
    --dry-run                   #   walk and report, save nothing
    --no-download               #   walk only
    --max-downloads N           #   cap this run (spread a big backfill over runs)
    --full                      #   ignore watermarks, re-walk back to --since
    --since YYYY-MM-DD --feed frame-123 ...
remini-dl download              # only download what is already queued
remini-dl rewrite-metadata [--all]  # (re)write tags into downloaded files
remini-dl export [--dry-run]    # copy media showing my children into library_dir
remini-dl run                   # scheduled job: sync + download, faces scan + match, export

# face matching (pip extra `faces`)
remini-dl faces app             # web app: setup → choose your children → review (see below)
remini-dl faces scan | cluster | label | match   # the same steps from the command line
```

Exit codes: `0` ok · `1` some feeds/downloads failed (retried next run) · `2` login rejected or
expired (run `login` again) · `3` fatal (e.g. output share not mounted). Overlapping runs are
skipped with exit `0`.

## Behaviour worth knowing

- **Polite pacing:** one API call every ~2 s and one download every ~1.5 s, both with jitter.
- **Never re-downloads:** media marked downloaded stays done even if you delete the file.
- **Drafts** are downloaded once they're 14 days old, or as soon as they're published (tagged
  `remini-draft` if still a draft).
- **Dates:** video recording time if plausible → post time if posted on the event day →
  event date at noon (album order preserved). Always from the *first-seen* post values, since
  publishing a draft rewrites them.
- **Layout:** `{feed}/{yyyy}/{date}_{album}/{date}_{post}_{pos}_{id}.{ext}`, configurable.
  Point it outside Synology Photos' indexed folders: other children are in class photos.

## Tagging your children (face matching)

Optional (`pip install -e '.[faces]'`, or the `faces` Docker image). Runs entirely on your
machine: photos, faces and decisions never leave it.

```
remini-dl faces app             # opens http://127.0.0.1:8765
```

1. **Setup**: scan the downloaded photos for faces, then group similar faces. Re-grouping after
   new downloads is safe: your choices are kept (they're stored per face).
2. **Your children**: for each child, groups are ranked by how often they appear in that
   child's own photos (personal feed, or teacher-tagged). A clear winner is marked *Suggested*.
   Confirm it with "This is …", or pick other groups (a child may span several). "Not … (undo
   choice)" removes only what that choice added; faces you labeled one by one are kept.
3. **Review matches**: every face is scored against your choices and against everyone it could
   be confused with (classmates, faces you marked "not mine"). Review the weakest matches and the
   near misses: click a face to see the whole photo with every face outlined.
   - <kbd>Y</kbd> it's them · <kbd>N</kbd> not mine · <kbd>S</kbd> not sure · <kbd>O</kbd> other
     child · <kbd>U</kbd> undo · <kbd>←</kbd>/<kbd>→</kbd> next/previous
   - Click any outlined face in the photo to label that one instead; "X is here" marks a photo
     where your child is present but no face could be detected (e.g. back to the camera).
   - "Confirm all unmarked" / "Mark all unmarked as not mine" finish a section in one click;
     both make future matching better.
4. **Undo / History** (header, or ⌘Z / Ctrl+Z): every decision in either step is logged and can
   be reverted, the latest one or any earlier one.

Matching rules (tunable in the config): a face is your child if it is similar enough to the
faces you chose (`face_floor`) and beats the closest competitor by `face_margin` in the child's
own feeds, or by the stricter `face_margin_outside` in other classrooms. Classroom membership
comes from Remini on every sync, so moving up a class needs no change. Each child counts at
most once per photo, and of two children in one photo a far weaker match is dropped.

`export` then copies every photo/video showing your children (face-matched, marked present, or
tagged in Remini) into `library_dir/{yyyy}/{date}/`, tagged with all of them.

On a NAS, run the app in the container with the port bound to localhost and reach it through
an SSH tunnel:

```
sudo docker compose run --rm -p 127.0.0.1:8765:8765 remini-dl faces app --host 0.0.0.0 --no-open
ssh -L 8765:127.0.0.1:8765 you@nas     # then open http://127.0.0.1:8765 on your laptop
```

CLI equivalents exist for scripting: `faces scan | cluster | label | match`.

## Local use

```
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
cp config.example.yaml config.yaml   # set out_dir
.venv/bin/remini-dl login
.venv/bin/remini-dl sync
.venv/bin/pytest
```

## Synology (Container Manager)

1. Copy the repo to the NAS, e.g. `/volume1/docker/remini-dl/` (including `scripts/`).
   From a Mac with the NAS's docker share mounted: `scripts/deploy-nas.sh /Volumes/docker/remini-dl`
   (also copies your settings from the git-ignored `private/` folder, if you keep them there).
2. Create a user for the job (Control Panel → User & Group): only in `users`, every application
   denied, a random password. DSM can't create "system internal" users, but this one can't log
   in anywhere either. Give it Read/Write on the raw-archive share (Shared Folder → Permissions),
   then over SSH on its other folders:

   ```sh
   for d in /volume1/docker/remini-dl /volume1/photo/Remini; do
       sudo synoacltool -add "$d" user:remini_dl:allow:rwxpdDaARWc--:fd--
   done
   ```

   Contents normally inherit the grant (check with `sudo synoacltool -get <subfolder>`). If an
   existing subfolder doesn't, reset what's *below* the folder to inherit:
   `sudo find <folder> -mindepth 1 -exec synoacltool -enforce-inherit {} \;`. Don't run
   `-enforce-inherit` on the folder itself: it drops the grant you just added.

   Folders created over SMB often grant access only via "administrators", and Docker doesn't pass
   a user's other groups to the container, so running as your own user may hit "Permission denied".
3. `cp .env.example .env` and set `PUID`/`PGID` to that user (`id remini_dl`) and the paths. Create
   the state directory. Copy `config.docker.example.yaml` to `config.docker.yaml` (or the path in
   `REMINI_CONFIG_FILE`) and adjust.
4. Build (over SSH, in that directory): `sudo docker compose build`.
   Or build elsewhere for the NAS's CPU (`docker buildx build --platform linux/amd64 -t remini-dl .`)
   and `docker save remini-dl | ssh nas sudo docker load`.
   The default `faces` target includes InsightFace; set `REMINI_TARGET=base` for the downloader
   only. The face model (~280 MB) is downloaded into the state directory on first use.
5. Log in once, interactively:
   `sudo docker compose run --rm -it remini-dl login`.
   Or, to continue from a Mac run, copy `state/auth.json`, `state/remini.sqlite`,
   `state/faces.sqlite` and `state/faces/` (and optionally `state/models/`) into the NAS state
   directory. Paths are relative to the shares, so they carry over.
6. Task Scheduler → Create → Scheduled Task → User-defined script, user `root`, every few
   hours: `sh /volume1/docker/remini-dl/scripts/synology-task.sh`. Enable email notification
   "only when the script terminates abnormally".
7. Optional: set `REMINI_PING_URL` (healthchecks.io) to be alerted when runs fail or stop.
