# remini-dl

Mirrors Remini daycare feeds (classroom and personal) to a directory: photos, videos and
attachments, with dates, captions and tagged children written into each file. A SQLite database
tracks what was downloaded, so files can be cleaned up later without ever being fetched again.

One-shot by design: each run logs in, walks the feeds incrementally, downloads what's new and
exits. Schedule it (Synology Task Scheduler, cron); nothing runs in between.

See `PLAN.md` for the design and `remini-api-findings.md` for the observed API behaviour.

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
remini-dl faces scan            # detect + embed faces in new downloads
remini-dl faces cluster         # HDBSCAN over all faces → HTML contact sheet in state/faces/
remini-dl faces label --cluster 42 --name Max    # or --face ID (repeatable); --name - = not mine
remini-dl faces match           # score faces vs labeled children → review sheet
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

## Face matching and the library

1. `faces scan`, then `faces cluster`, and look at the contact sheet.
2. Label your children's clusters (`faces label --cluster N --name X`, using the names from
   `child_names`) and fix individual faces with `--face ID`.
3. `faces match` writes a review sheet (new matches weakest first, near misses). The default
   threshold, 0.41, was reviewed as 100% precise; `--calibrate` prints a data-driven suggestion.
4. `export` copies every photo/video where a child is face-matched or tagged in Remini into
   `library_dir/{yyyy}/{date}/`, tagged with all of them (`PersonInImage` + keywords). A copy
   you delete is never re-exported; newly found children are added to existing copies.

Faces, embeddings and labels live in `state/faces.sqlite` and `state/faces/`. They include
other children's faces, so keep them local.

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
2. `cp .env.example .env` and adjust `PUID`/`PGID` (`id` over SSH) and the paths. Create the
   state directory. Copy `config.docker.yaml` to the path in `REMINI_CONFIG_FILE` and adjust.
3. Build (over SSH, in that directory): `sudo docker compose build`.
   Or build elsewhere for the NAS's CPU (`docker buildx build --platform linux/amd64 -t remini-dl .`)
   and `docker save remini-dl | ssh nas sudo docker load`.
   The default `faces` target includes InsightFace; set `REMINI_TARGET=base` for the downloader
   only. The face model (~280 MB) is downloaded into the state directory on first use.
4. Log in once, interactively:
   `sudo docker compose run --rm -it remini-dl login`.
   Or, to continue from a Mac run, copy `state/auth.json`, `state/remini.sqlite`,
   `state/faces.sqlite` and `state/faces/` (and optionally `state/models/`) into the NAS state
   directory. Paths are relative to the shares, so they carry over.
5. Task Scheduler → Create → Scheduled Task → User-defined script, user `root`, every few
   hours: `sh /volume1/docker/remini-dl/scripts/synology-task.sh`. Enable email notification
   "only when the script terminates abnormally".
6. Optional: set `REMINI_PING_URL` (healthchecks.io) to be alerted when runs fail or stop.
