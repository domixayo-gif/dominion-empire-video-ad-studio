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

**Status: implemented and unit-tested against a mocked API. Not yet verified against a live channel.**

### Required permissions
- Enable **YouTube Analytics API** (in addition to *YouTube Data API v3*) in the Google Cloud project.
- The channel owner's token needs `https://www.googleapis.com/auth/yt-analytics.readonly` (the Connect button now requests it,
  alongside `youtube.upload` and `youtube.readonly`). **Tokens created before this change lack it: disconnect and reconnect YouTube.**
  Until then the dashboard shows a "YouTube Analytics unavailable" alert (once a day) and uploads continue unaffected.
- Only the channel owner (or a manager of the Brand Account) can read a channel's Analytics.

### What is collected (per published YouTube video, per dated snapshot)
views, estimated watch minutes, average view duration, average view percentage, likes, comments, shares, subscribers gained,
and the audience-retention curve (`audienceWatchRatio`, `relativeRetentionPerformance` by `elapsedVideoTimeRatio`, organic audience)
when YouTube returns it. Each `analytics_snapshots` row links publication -> video -> source -> clip start/end ->
the config version the clip was produced under **and** the config version at snapshot time.
Snapshots are taken at 3, 7, 14 and 30 days after publication (`analytics_ages_days`), one per bucket, history kept.

### Missing-data rules
- A metric YouTube does not report is stored as **NULL, never 0**. No rows returned = status `no_data` (views NULL), retried once per day.
- `partial` = some metrics missing; `delayed` = younger than `analytics_delay_days` (2), not requested; `error` = network/5xx, retried next day.
- The retention curve is only requested when views >= 100; if YouTube refuses or returns nothing it is `unavailable`. It is never estimated.
- 401/403 (auth, missing scope) stop the run and flag the account; 429/quotaExceeded stop it and back off for 6 hours. At most 50 videos per run.

### How learning uses it
Learning reads only YouTube snapshots that are `ok`/`partial`, at least 7 days old, with >= 50 views, and with the needed metric present.
Production settings change **only** when, for a group (category or duration), all pass: >= 20 videos, >= 3 distinct sources,
no single video above 50% of the group's views, and at least two such groups to compare. Then one numbered config version is written,
each weight moving at most 20%. If any gate fails nothing changes and `/api/analytics` (and the `learning_last_check` key) lists the reasons.
Objective is `engagement` (likes+2*comments+3*shares per view) or `retention` (average view percentage): set `learning_objective`.
Snapshots from different config versions are pooled (the version is recorded for later comparison, not filtered on).
Hook learning is reported (question vs statement) but does not yet adjust any setting.

### Facebook, Instagram, TikTok analytics: UNAVAILABLE
Not implemented or verified. They are marked unavailable in the dashboard and API, contribute no rows, and never feed learning.

### Limitations
- Analytics data typically lags about 2 days; recent days are incomplete. Numbers can be revised after a snapshot.
- Retention curves and some metrics can be withheld by YouTube for low-traffic videos or small audiences.
- The Analytics API has its own quotas; the exact limits for your project are not assumed here.
- Shorts-specific metrics (e.g. viewed vs swiped away) are not collected.
- Upgrade note: existing databases are migrated automatically (adds `videos.config_version`, `publications.published_at`).
  The older `metrics` table (Data API counts) is still collected but no longer feeds learning.

