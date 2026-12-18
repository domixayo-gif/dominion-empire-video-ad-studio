# Christian Shorts automation (`shorts/` package)

Extends this repo's FFmpeg know-how into: rights-gated discovery -> transcription -> clip selection -> 9:16 render
with captions -> QA -> scheduled multi-platform publishing -> metrics -> conservative learning. Stdlib + `requests` only.

## Run
```bash
pip install -r requirements.txt            # + faster-whisper on the server for transcription
export SHORTS_DASH_TOKEN=$(openssl rand -hex 24)
python -m shorts add-source /path/to/sermon.mp4 --license owned --owner "My Church" --evidence "I own this recording"
python -m shorts serve                     # dashboard on 127.0.0.1:8080, worker loop, crash recovery
python -m pytest tests                     # full suite
```
Deploy: `deploy/shorts.service` (systemd, `Restart=always`, enabled at boot) + `deploy/shorts.env.example`.
Put the dashboard behind HTTPS (e.g. Caddy/nginx) before using the Connect buttons; OAuth redirect URI is `<base>/oauth/callback`.

## Rights model
A source is used only if: licence is in `allowed_licenses` (public-domain, cc0, cc-by, owned, permission; **NC/ND never**),
status is `approved`, owner is recorded, and CC-BY has attribution / owned+permission has evidence. Discovered sources
(YouTube CC filter, archive.org PD/CC) land as **pending** until you click approve (change `auto_approve_licenses` to automate).
Attribution is appended to every description. The YouTube "Creative Commons" flag is set by the uploader and can be wrong - review.
Note: YouTube's terms restrict downloading; prefer sources you own, archive.org, or files supplied directly.

## Platform limits you must confirm
Defaults are conservative: YouTube 6/day (10,000 units, ~1,600 per upload, unless Google raises quota), FB 25, IG 25, TikTok 15.
Unaudited YouTube and TikTok apps can only post **private**; defaults are `private` / `SELF_ONLY`. Overflow is queued to the next day, never forced.
So "100 produced per day" is supported; "100 published per day on every platform" depends on your approved quotas.

## YouTube Analytics (watch time, retention) and learning

**Status: implemented, audited against Google's official docs, and unit-tested against a mocked API. NOT yet verified
against your live channel: run the read-only smoke test below first.**

### Audit against the official docs (developers.google.com/youtube/analytics, checked 2026-12-18)
| Item | Result |
|---|---|
| Endpoint `GET https://youtubeanalytics.googleapis.com/v2/reports`, `ids=channel==MINE`, scope `yt-analytics.readonly` | confirmed (docs + API discovery document) |
| Totals: no dimensions, filter `video==ID`, metrics views, estimatedMinutesWatched, averageViewDuration, averageViewPercentage, likes, comments, shares, subscribersGained | all valid for the "Basic stats" video report |
| Retention: dimension `elapsedVideoTimeRatio` (required), metrics `audienceWatchRatio,relativeRetentionPerformance`, filter `video==<single id>` (required) + `audienceType==ORGANIC` (optional; values ORGANIC/AD_INSTREAM/AD_INDISPLAY) | confirmed. YouTube returns up to 100 points, ratio 0.01-1.0; `audienceWatchRatio` can exceed 1 on re-watch; `relativeRetentionPerformance` is 0-1 |
| Data latency | docs: **48-72 hours**. Fixed: windows now end at *today - 3 days* (default `analytics_delay_days: 3`), so every snapshot covers complete days. The first version used 2 days. |
| Quota | docs: each request = 1 unit; limits are shown in the Cloud console (not assumed here) |
| Low traffic | docs: data can be limited/withheld below unpublished thresholds -> "no rows" is expected for small videos and is stored as `no_data` (never 0) |
| Semantics to know | `views` is YouTube's view count; `engagedViews` (past first frame/tap) is a different core metric (not collected). `averageViewDuration/Percentage` exclude looping-clip traffic. With a `video` filter `subscribersGained` counts only the video's watch page (Shorts-feed subscribers are not included), so it is stored but never used for learning. `averageViewPercentage`, retention metrics are non-core (not covered by Google's deprecation policy). |
| Not in those pages (Google's standard error model, confirmed only by the smoke test) | the exact 403 `reason` strings for "API not enabled" / "insufficient scope" / quota; handled leniently, see below |

### Issues found and fixed in the audit
1. Reports ended at *today* (data incomplete, inconsistent across videos) -> end at today-3, "delayed" if no complete day yet.
2. A 403 "API not enabled" was reported as "reconnect your account" -> separate `api_not_enabled` status/alert (operator fix); scope/ownership 403 stays `needs_reconnect`.
3. A 401 now forces one token refresh and one retry before giving up.
4. Token files were written then chmod'd (brief world-readable window, non-atomic with two writers) -> created 0600 and replaced atomically.
5. Retention rows were stored unchecked -> malformed/out-of-range/over-100-point data is treated as unavailable.
6. Side tasks ran in the publishing loop and, if one raised, the 6-hour timer never advanced, so metrics re-ran every 30 s (quota burn) -> analytics/metrics/learning now run in their own thread, each step isolated, stamped even on failure, with a time budget (`analytics_max_seconds`).
7. Learning could re-apply the same evidence every 6 h (compounding weights) -> needs >= 20 NEW videos and a 7-day cooldown.
8. Learning compared videos at different ages and ignored videos with no/low data (survivorship bias) -> all videos judged at the same age (7 days, <= 3 days late) and missing/low-view/errored videos count against a group's data coverage (>= 70% required).
9. Migration is now one transaction, idempotent, safe under concurrent start-up, never overwrites existing values; old rows keep `config_version = NULL` (unknown, not invented).

### Required permissions and setup
- Enable **YouTube Data API v3** *and* **YouTube Analytics API** in the Google Cloud project.
- Token scopes: `youtube.upload`, `youtube.readonly`, `yt-analytics.readonly` (the Connect button requests all three).
  **Tokens made before this change lack the analytics scope: disconnect and reconnect YouTube.**
- Only the channel owner (or Brand Account manager) can read the channel's Analytics.
- If your OAuth consent screen is in "Testing" status, Google expires refresh tokens after 7 days (`invalid_grant`): the dashboard
  then flags the account for reconnection. Publish the app (or verify it) for long-lived tokens.

### Read-only live smoke test (your channel, nothing is changed)
```bash
export SHORTS_TOKEN_DIR=...  GOOGLE_CLIENT_ID=...  GOOGLE_CLIENT_SECRET=...   # same values the service uses
python -m shorts.smoke_youtube_analytics                    # auto-picks an existing upload
python -m shorts.smoke_youtube_analytics --video-id VIDEOID # or name one (must be >= 4 days old, on your channel)
```
Only HTTP GET can be sent (code raises on any other method, and on any POST except the OAuth token refresh); your token file is never
rewritten; secrets are never printed. It prints and saves (`<data>/smoke/*.json`) the exact requests and raw API responses, then a
verdict: PASS (totals returned) / INCONCLUSIVE (video too new, or no rows) / FAIL with the problem kind: `not_connected`, `auth`
(missing scope/revoked), `api_not_enabled`, `quota`, `setup`, `bad_request`. Costs ~5 read requests.

### What is collected, per published YouTube video and dated snapshot
views, estimated watch minutes, average view duration, average view percentage, likes, comments, shares, subscribers gained, and the
retention curve when YouTube returns it. Each `analytics_snapshots` row links publication -> video -> source -> clip start/end -> the config
version the clip was produced under **and** the version at snapshot time. Snapshots are taken at 5, 7, 14 and 30 days (`analytics_ages_days`).

### Missing-data rules
- Unreported metric = **NULL, never 0** (a reported 0 stays 0). No rows = `no_data`, retried once per day. `partial` = some metrics missing.
  `delayed` = no complete day yet. `error` = network/5xx, retried next day.
- Retention is requested only when views >= 100, and is `unavailable` if YouTube refuses, returns nothing, or returns invalid values. Never estimated.
- 401 (after one refresh) / 403 scope: stop the run, flag the account, one alert per day. 429/quota: stop and back off 6 hours.
  API-not-enabled: stop and flag. At most 50 videos and 120 seconds per run. Analytics failures never touch production or publishing.

### How learning uses it (all must pass, otherwise nothing changes and `/api/analytics` lists why)
Same-age (7-day) snapshots only; >= 50 views per video; per category/duration group >= 20 videos, >= 3 distinct sources, >= 70% data
coverage, no single video > 50% of the group's views; >= 2 groups to compare; and, after the first update, >= 20 new videos and a 7-day
cooldown. Then one numbered config version is written, each weight moving at most 20%. Objective: `engagement` or `retention`
(`learning_objective`). Hook style is reported but does not change settings.

### Facebook, Instagram, TikTok analytics: UNAVAILABLE
Not implemented or verified. Marked unavailable in the dashboard/API, contribute no rows, never feed learning.

### Limitations
- Not yet run against a real channel; response shapes/error strings outside the documented ones are unconfirmed until the smoke test runs.
- Latency 48-72 h; numbers can be revised after a snapshot. Retention and some metrics are withheld for low-traffic videos.
- Shorts-specific metrics (viewed vs swiped away) are not collected. Existing databases migrate automatically; the old `metrics` table
  (Data API counts) is still collected but no longer feeds learning.

