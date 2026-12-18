# Christian Shorts automation (`shorts/` package)

Extends this repo's FFmpeg know-how into: rights-gated discovery -> transcription -> clip selection -> 9:16 render
with captions -> QA -> scheduled multi-platform publishing -> metrics -> conservative learning. Stdlib + `requests` only.

## Run
```bash
pip install -r requirements.txt            # + faster-whisper on the server for transcription
export SHORTS_DASH_TOKEN=$(openssl rand -hex 24)
python -m shorts add-source /path/to/sermon.mp4 --license owned --owner "My Church" --evidence "I own this recording"
python -m shorts serve                     # dashboard on 127.0.0.1:8080, worker loop, crash recovery
python -m pytest tests                     # 20 tests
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

## Learning
Needs >= `min_samples` (20) measured videos per group, moves a weight by at most 20% per config version, and every change is a numbered
`config_versions` row. YouTube metrics collected: views/likes/comments only (watch time & retention need the YouTube Analytics API: not built).
