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
4. Log in once, interactively:
   `sudo docker compose run --rm -it remini-dl login`.
   Or, to continue from a Mac run, copy `state/auth.json` and `state/remini.sqlite` into the
   NAS state directory. `local_path`s are relative to the output share, so they carry over.
5. Task Scheduler → Create → Scheduled Task → User-defined script, user `root`, every few
   hours: `sh /volume1/docker/remini-dl/scripts/synology-task.sh`. Enable email notification
   "only when the script terminates abnormally".
6. Optional: set `REMINI_PING_URL` (healthchecks.io) to be alerted when runs fail or stop.
