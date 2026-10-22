# Remini API — findings so far

Context: Remini (remini.me) is the app our daycare uses to post updates, photos and videos. The goal is to automate downloading media of my kids. This document records what was learned by inspecting the Remini **web app** (`https://remini.me/all/`) while logged in as a parent. The API is undocumented; everything below is observed behavior, not a spec. Architecture and requirements are still to be worked out.

## Transport

- Single RPC-style endpoint for everything: `POST https://www.remini.me/indexWebWebWeb.php`
- Body: `application/x-www-form-urlencoded; charset=UTF-8`
- The operation is selected by `functionName`; arguments go in `params[...]` fields (PHP-style arrays, e.g. `params[entityIdCollection][]=123`).
- Responses are JSON. Top level includes `success` and `QerrorMessage`, plus operation-specific keys.
- Replaying requests from a plain `fetch` with just the form body worked; no special headers were required.

## Auth

- No cookies are used. Auth is a 64-character token, `rsid`, sent as `params[rsid]` on every call.
- The web app stores it in `localStorage` under the key `rsid`.
- Every call also sends `params[activeUserId]` (my adult user ID) and `params[languageId]=1`.
- Token lifetime is **unknown**, but see the session error codes below.

### Login — verified 2026-10-16

Exercised in the browser after a manual login (values not recorded):
- After login: `rsid` is 64 alphanumeric characters, and the remember-me token is **40 hex characters** (looks like SHA-1, possibly
  of the password). `email`, `rsid` and the token (key `password`) are in localStorage.
- `reanalysis` with only `params[email]`, `params[token]`, `params[loginFromMemory]=true` → `success: true`,
  `action: "login"`. Top-level keys `details, success, user, newsFeed, invitations, affiliateCampaignDetails, action`.
  `user` keys: `id, attendanceCodeParent, language, password, firstName, lastName, rsId, isManager, showAreas,
  profileImage`. `user.password` == the same remember-me token (unchanged, so it's static, probably until a password change).
  `details` = `{maxSingleRequestTime: 45000, maxTimeOut: 45000, maxTries: 10}`. `newsFeed` empty.
- `reanalysis` returned the **same** `rsid` as the live session (no rotation); the old `rsid` kept working.
- Garbage `rsid` on `showAdultProfile` → `{success: false, errorCode: 99}` (top-level `errorCode`).
- Not tested: plain `login` with the password (the source shows it returns the same shape), and how long an
  idle `rsid` takes to hit 99 or 98.

### Login (read from web app source v2.1.0.203)

- `functionName=login`, params `email`, `password`. The web app also sends `invitationId`, `loginFromMemory`,
  `affiliateCampaignId`, `reminiVersion`, `country` (all optional/empty in practice). A second code path
  (`Persistence.nrfLogin`) sends **only** `params[email]` + `params[password]`, so the minimal form works.
- Success: `success: true`, `user.id`, `user.rsId` (the token), `user.firstName`, `user.lastName`, …,
  plus a remember-me token (`user.password` in the main flow, `token` in `nrfLogin`). The web app stores
  that token in localStorage under the misleading key `password`.
- Remember-me re-login: `functionName=reanalysis` with `params[email]` + `params[token]` (+ the same
  optional fields) → same response shape as `login`.
- Failure: `success: false`, `params.errorCode` `"10"` = email doesn't exist, `"11"` = wrong password.
- **reCAPTCHA is client-side only.** `Login.html` defines a `ReminiCaptcha` class that shows the widget
  after 3 failed attempts in the browser. No captcha token is added to the `login` call. A separate
  `validateCaptcha` function exists but the login path doesn't call it. A script that doesn't fail
  logins never meets the captcha (server-side rate limiting is still possible).
- Session errors on any call: top-level `errorCode: 99` → "session timeout", `errorCode: 98` →
  "session max timeout" (the app then forces a re-login). So sessions have an idle timeout and an absolute
  maximum lifetime. The web app also polls `checkForSession` every 2 minutes.

## IDs (my account)

| What | ID |
|---|---|
| My adult user ID | 900001 |
| Alex (child) | 100001 |
| Samuel "Sam" (child) | 100002 |
| Maxwell "Max" (child) | 100003 |
| Classroom "Sunflower 2026/2027" (frame) | 200001 |

Remini calls classrooms **frames**. Other current classrooms seen in the UI: Springfield 1st, 4's AFTERCARE 2026/2027, Lavender 2026/2027, 2026/2027 School Year (IDs not recorded; get them from `showAdultProfile`).

## Functions

### `showAdultProfile` — discover children and their classrooms

```
functionName=showAdultProfile
params[id]=900001
params[date]=2026-10-15
params[activeUserId]=900001
params[rsid]=<token>
params[languageId]=1
```

Top-level keys: `success, QerrorMessage, showDailyAllDay, user, showFrameRef, myChildren, vaccines, followChildren, invitations, developmentTags, entitiesTaggedInLastPost, myQuestionnaire, schoolAreas`.

`myChildren` is keyed by child ID. Each child has: `id, firstName, lastName, gender, tz, birthdate, frames, AttendanceDateTime, AttendanceStatus, completeProfile, profileImage, tags`.

`frames` is keyed by frame ID. Each entry has `frameId, schoolId, framePeriodId, frameName, frameDigitalContentId`. It includes **past** classrooms (Alex's go back to "Lavender 2021-2022") and catch-all frames like "Family Engagement" and "… School Year", which may also carry posts.

### `showNewsFeed` — a child's personal feed

```
functionName=showNewsFeed
params[userId]=900001
params[activeUserId]=900001
params[rsid]=<token>
params[languageId]=1
params[userType]=0
params[entityIdCollection][]=<childId>
params[numberOfPosts]=60
params[pageNum]=1
params[withoutFrames]=true
params[withoutFamily]=false
params[getDraft]=1
params[newComments]=true
```

### `showNewsFeed` — a classroom feed

Same call, with the frame ID and two flags flipped:

```
params[entityIdCollection][]=<frameId>
params[withoutFrames]=false
params[withoutFamily]=true
```

Most photos are posted to classroom feeds, not to personal feeds.

### Other calls seen (not needed so far)

`showFrameProfile` (`params[id]`, `params[date]`), `getActivityTypes`, `getNotificationsOfAdult`, `updateNotifications`, `getAdultShowMessage`, `checkReady`, `getAllChildrenForTeacher`, `getAllIncidentForms`, `GetLMSDetails`, `showTeacherFramePeriods`. Note that `updateNotifications` has side effects (marks notifications read); avoid calling it.

## `showNewsFeed` response

Everything is under `newsFeed`, as three lookup tables:

- `posts`: keyed by post ID.
- `digitalContent`: keyed by media ID, mapping to `{id, type, url}`.
- `entities`: keyed by entity ID; `type` is `child`, `adult` or `frame`.

Post fields observed: `postID, isDraft, text (HTML), timeCreation, eventDate, type, duplicatedPost, creatorAdult, privacy, groupId, measures, comments, entities, digitalContents`.

- `type`: `adult` in personal feeds, `frame` in classroom feeds.
- `eventDate`: date only (`YYYY-MM-DD`), as set by the teacher.
- `timeCreation`: posting time, `YYYY-MM-DD HH:MM:SS`, which appears to be **UTC**.
- `groupId`: multiple posts share one; corresponds to an album in the UI. 219 class posts mapped to 37 group IDs.
- `duplicatedPost`: values `adopted` (personal feed) and `wasAdopted` (class feed) seen. This suggests class posts get copied into children's feeds in some cases.
- `entities`: map of entity IDs the post is attached to. Class posts always include the frame ID, plus any tagged children.
- `digitalContents`: keyed by media ID, each `{dcId, dcWidthHeightProportion, previewDigitalContent: [...]}`. Resolve `dcId` through the top-level `digitalContent` table to get the type and URL.

Media `type` values seen: `image`, `video`, `datafile` (two `.docx` files in a class feed).

Media IDs look globally unique (e.g. `L1c7t8S6y6_p4g3b7D1Q3BhYnewnew`), so they are a natural dedupe key.

## Pagination

- `pageNum=1` returns the newest posts; 2, 3… go back in time.
- Alex's personal feed: page 1 covered 2025-03-04 to 2025-05-30 and page 2 covered 2024-11-01 to 2025-03-04, at 60 posts each.
- The Sunflower class feed returned **219 posts** on page 1 (covering 2026-08-13 to 2026-10-14) despite `numberOfPosts=60`. So `numberOfPosts` does not simply mean "posts per page" for class feeds. It might count groups or something else. Untested: what page 2 of a class feed returns.
- Safe assumption for now: keep paging until a page is empty or entirely already seen.
- JS object key order sorts integer post IDs ascending; don't rely on response order.
- Untested: whether `entityIdCollection[]` accepts several IDs in one call.

## Media

- CDN: `https://d13veqp8zx2vtq.cloudfront.net/AllUsers/<id>.<ext>`.
- URLs are not signed (no `Expires`, `Signature` or `Policy` params). They load fine without Remini auth in the browser. Not yet tested from outside the browser.
- Cross-origin `fetch` from the remini.me page fails because of CORS. That is irrelevant for a server-side script.
- Image extensions seen: `.jpg`, `.jpeg`, `.png`. Full-size images are typically 1440×1920 or 1920×1080 (the largest available).
- Thumbnails exist at `<id>.jpegsmall.jpeg`. The plain URL is the full-size one.
- Videos are plain MP4 files (no HLS/DASH), e.g. 1280×720, 20 s, 6–7 MB. The browser fetches them with range requests.
- Video poster frame: `<id>.mp4-00001.0000000.png`. In the post, `previewDigitalContent` holds `<id>.mp4-00001`.
- The CDN intermittently returns **HTTP 503** for videos; retries succeeded. A retry with backoff is needed.

## Metadata in the downloaded files

- **`.jpg`** (8 class photos checked): re-encoded server-side by GD (comment `CREATOR: gd-jpeg v1.0 (using IJG JPEG v8…)`). Only the JFIF header remains: no EXIF, dates, camera or GPS.
- **`.jpeg`** (7 checked): minimal EXIF with only Orientation, X/Y resolution, resolution unit and pixel dimensions. There is also a Photoshop IRB with an empty IPTC block and IPTC digest. No dates, camera or GPS.
- **`.mp4`** (2 checked): exported on iOS (handler names "Core Media Audio/Video"). There is no `udta`, no location and no device info, and the `meta` boxes are empty. The `mvhd`, `tkhd` and `mdhd` creation times **are** set:
  - Samuel's clip: container time 2026-10-08 00:23:00 UTC (Oct 7, 5:23 PM PDT); post `timeCreation` 2026-10-08 00:23:47; `eventDate` 2026-10-07.
  - Class clip: container time 2026-09-09 22:41:43 UTC (Sep 9, 3:41 PM PDT); `eventDate` 2026-09-09; posted 2026-09-24.
  - So the container time looks like the recording time, not the upload time, but only two samples were checked.
- No GPS was found in any file.
- The post's `eventDate` (and `timeCreation`) is the only date source for photos.

## Tagging / filtering

- Personal feed (Alex): every post was attached only to that child.
- Class feed (Sunflower): 219 posts with 126 child-tag occurrences, but only **1** post was tagged with any of my kids. Tagging is sparse and inconsistent, so it can't be used as the filter.
- Class photos include many other children.

## Web UI quirks

- On load, the web app may show an **Invitations** screen (pending classroom invitations with Accept/Decline) before the dashboard. These were left untouched.

## Phase 0 probe results (2026-10-16)

Run with `scripts/probe.py` plus ad-hoc paging checks; raw data in `probe-out/` (gitignored).

### Paging (critical)
- **Personal feeds:** `numberOfPosts` is the number of posts per page. Pages are consistent (20 × 40 pages ⊂ 60 × 40 pages, no
  gaps). Alex's personal feed has **more than 2,400 posts** (more than 40 pages of 60, back to at least 2021-09). The end wasn't reached.
- **Classroom feeds:** `numberOfPosts` is the number of **groups (albums)** per page, and a response appears to be **capped at ~260
  posts**, silently dropping the overflow. Sunflower 2026/2027, walked to the end:

  | numberOfPosts | pages | distinct posts |
  |---|---|---|
  | 1 / 2 / 3 / 5 | 44 / 23 / 16 / 10 | **1,079** (identical sets) |
  | 10 | 6 | 833 (246 missing) |
  | 20 | 4 | 307 (772 missing) |
  | 60 | 2 | 219 |

  → Use **`numberOfPosts` ≤ 3 for classroom feeds**, and treat any page with more than ~200 posts as suspicious (log a warning).
  Pages are disjoint and go newest → oldest. The end is an empty page.
- The "post counts" from the first probe (page 1 at `numberOfPosts=60`) are therefore heavy **undercounts** for classroom
  feeds. Sunflower alone has 1,079 posts in 2 months, so a full backfill across 19 frames is likely tens of thousands of media files.
- Posts flagged `isDraft: "1"` appear in class feeds (37 of 1,079 in Sunflower; requested with `getDraft=1`). 44 posts have
  no `isDraft` at all.
- `timeCreation` and `eventDate` are **mutable** (confirmed 2026-10-22, see "Drafts get published" below).

### Other questions
- **Multiple `entityIdCollection[]`:** works, and returns one merged feed paginated together (3 kids → 60 posts on page 1, nearly all
  also present in the individual feeds). Not useful for us. Per-feed calls give clearer watermarks.
- **CDN outside a browser:** works with plain `httpx` (no cookies, referer or auth). Images, videos and datafiles return 200.
  Videos support range requests (`206`, `Content-Range: bytes 0-1023/<size>`). Videos can be large (25–33 MB seen).
- **`datafile` media:** PDFs and `.docx` (`application/pdf`, `…wordprocessingml.document`).
- **Video container time:** in 7 of 10 sampled videos it was **zeroed** (`0000:00:00 00:00:00`). In the 3 where it was set, it fell on the
  post's `eventDate`, at a plausible local daytime once converted from UTC, and before posting. So: use it when present and plausible,
  otherwise fall back to post dates.
- **Frames:** 19 unique frames across the 3 kids. With content: all the classroom frames (Lavender, Fennel, Willow,
  Aftercare 3's, Sunflower 24/25, 4's Aftercare, Springfield Kinder, Sunflower 26/27, 4's Aftercare 26/27, Lavender 26/27) and the
  "School Year" catch-alls (mostly text: 0–49 media on page 1). Nearly empty: Enrichment 2023-2024 (5 posts, 0 media), Enrichment 2024-2025
  (1 post), Springfield 1st (10 posts, 1 media so far), Family Engagement (60 posts, 1 media).
- **Names are HTML-escaped** in `showAdultProfile` (`4&#x27;s AFTERCARE`) → `html.unescape`.

### Drafts get published (2026-10-22)
- The Oct 16 PE draft album (group 7000001, `eventDate` 10-14, created 10-16 21:33) was **published on Oct 18**. Post IDs stayed the same,
  `isDraft` went to `"0"`, **`timeCreation` became the publish time (10-18 17:49) and `eventDate` was overwritten to 10-18**.
  The teacher also added 7 more photos (19 → 26 posts). Published drafts therefore jump to the top of the feed.
- The Oct 7 draft album (group 7000002) is still a draft, but its `timeCreation` moved from 10-09 03:41 to 10-07 22:38.
- So the store keeps the **first-seen** `timeCreation`/`eventDate` next to the current values. The draft clock and dating use
  the first-seen values.

### Volume since 2026-08-01 (`remini-dl discover --count`, 2026-10-21)
1,777 posts across 22 feeds (23 drafts). **1,666 unique media: 1,655 images, 4 videos, 7 files** (~1 GB). Almost all of it
is in Sunflower 2026/2027 (1,205 posts), 4's Aftercare 2026/2027 (170), Lavender 2026/2027 (115) and Max's personal feed
(223). The pre-2026 frames have nothing since August.

### Personal feeds vs class feeds
- All 223 posts in Max's personal feed are `duplicatedPost: "adopted"`, attached **only** to Max, with no
  `PostParentId`.
- 67 of the 223 share `(eventDate, caption)` with a Lavender class post, but the sampled images do **not** byte-match any image in
  that class album (sizes differ too). Media IDs never overlap either.
- So personal feeds are **distinct photos of that child**, posted with the class caption. Media-ID dedupe is still correct;
  exact-byte duplicates across feeds look rare (sha256 is stored anyway). Visually near-identical copies can't be ruled
  out. A perceptual hash in v1 would catch them.

## Open questions

- Whether the remember-me token survives a password change / logout elsewhere (expected: not after a password change).
- `rsid` idle / max lifetime (errors 99 / 98 are known; the durations are not). Moot for one-shot runs.
- What `isDraft: "1"` posts are (unpublished teacher drafts?), and whether to keep them.
- Volume of a full historical backfill (pre-2026), for a later review pass.

## Ideas discussed (not decided)

- Use face recognition (e.g. InsightFace) to pick my kids out of class photos, seeded with faces from their personal feeds.
- Keep a raw archive outside Synology Photos' indexed folders, so other children's photos don't pollute the library.
