"""READ-ONLY live smoke test for the YouTube Analytics integration, against YOUR connected channel.

  python -m shorts.smoke_youtube_analytics [--video-id VIDEO_ID] [--out DIR]

Safety, enforced in code (not by convention):
  * Only HTTP GET is ever sent to YouTube. The HTTP layer raises on PUT/PATCH/DELETE and on any POST except the
    OAuth token-refresh endpoint, so nothing can be uploaded, published, edited or deleted.
  * The refreshed access token is kept in memory only; your token file is never modified.
  * Authorization headers, tokens and the token-endpoint body are never printed or written; every output is also
    scrubbed of the literal token values.
It prints and saves the exact (secret-free) requests and API responses, and classifies permission / quota / setup problems."""
import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

from .config import data_dir
from .publishers.base import AuthError, Tokens
from .youtube_analytics import FIELDS, NOT_ENABLED_REASONS, QUOTA_REASONS, REPORTS, SCOPE, YouTubeAnalytics, _reasons

DATA_API = "https://www.googleapis.com/youtube/v3"
TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
DELAY_DAYS = 3          # official docs: 48-72h latency -> ask only for fully processed days


class ReadOnlyTokens:
    """Reads the real token file but keeps any refresh in memory (never writes to disk)."""

    def __init__(self, real):
        self.real, self.mem = real, None

    def exists(self):
        return self.real.exists()

    def load(self):
        return self.mem or self.real.load()

    def save(self, data):
        self.mem = data


class GuardedHttp:
    """Transcript-keeping HTTP client that can only read."""

    def __init__(self, session=requests):
        self.session, self.log = session, []

    def get(self, url, params=None, headers=None, timeout=30):
        r = self.session.get(url, params=params, headers=headers, timeout=timeout)
        try:
            body = r.json()
        except ValueError:
            body = (r.text or "")[:2000]
        self.log.append({"method": "GET", "url": url, "params": params, "status": r.status_code, "response": body})
        return r

    def post(self, url, **kw):
        if url != TOKEN_ENDPOINT:
            raise PermissionError(f"smoke test is read-only: POST to {url} blocked")
        r = self.session.post(url, **kw)
        self.log.append({"method": "POST", "url": url, "status": r.status_code, "response": "<redacted: OAuth refresh>"})
        return r

    def _blocked(self, *a, **k):
        raise PermissionError("smoke test is read-only: write method blocked")
    put = patch = delete = _blocked


def diagnose(r, api):
    """(kind, human message) for a non-2xx response, or None."""
    if r.status_code < 400:
        return None
    rs = _reasons(r)
    if r.status_code == 429 or rs & QUOTA_REASONS:
        return "quota", f"{api}: quota/rate limit reached {sorted(rs)}"
    if r.status_code == 403 and rs & NOT_ENABLED_REASONS:
        return "api_not_enabled", f"{api} is not enabled in the Google Cloud project (enable it in APIs & Services)"
    if r.status_code in (401, 403):
        return "auth", f"{api}: HTTP {r.status_code} {sorted(rs)} - missing scope, revoked token, or not the channel owner"
    if r.status_code == 400:
        return "bad_request", f"{api}: HTTP 400 {r.text[:200]}"
    return "error", f"{api}: HTTP {r.status_code}"


def run_smoke(http, tokens, video_id=None, now=None):
    now = now or datetime.now(timezone.utc)
    http = http if isinstance(http, GuardedHttp) else GuardedHttp(http)
    result = {"steps": [], "problems": [], "verdict": None}
    problems = result["problems"]

    def step(name, ok, detail=None):
        result["steps"].append({"step": name, "ok": ok, "detail": detail})

    # 0. token preconditions (no secrets reported)
    if not tokens.exists():
        problems.append(("not_connected", "no YouTube token found: connect the channel first (dashboard -> connect)"))
        result["verdict"] = "FAIL"
        return result
    t = tokens.load()
    scopes = (t.get("scope") or "").split()
    step("token", True, {"has_refresh_token": bool(t.get("refresh_token")),
                         "expires_in_s": round(t["expires_at"] - time.time()) if t.get("expires_at") else None,
                         "scopes": scopes or "unknown (token file has no scope field)",
                         "analytics_scope_present": (SCOPE in scopes) if scopes else None})
    if scopes and SCOPE not in scopes:
        problems.append(("auth", "token lacks yt-analytics.readonly: disconnect and reconnect YouTube"))
    api = YouTubeAnalytics(http=http, tokens=tokens)
    try:
        api.access_token()
    except AuthError as e:
        problems.append(("auth", f"cannot obtain access token: {e}"))
        result["verdict"] = "FAIL"
        return result
    except KeyError as e:
        problems.append(("setup", f"environment variable {e} is not set (needed to refresh the token)"))
        result["verdict"] = "FAIL"
        return result

    def get(url, params):
        tok = api.access_token()
        return http.get(url, params=params, headers={"Authorization": f"Bearer {tok}"})

    # 1. which channel does this token act for (Data API, read-only)
    r = get(f"{DATA_API}/channels", {"part": "id,snippet,contentDetails", "mine": "true"})
    d = diagnose(r, "YouTube Data API channels.list")
    if d:
        problems.append(d); step("channel", False); result["verdict"] = "FAIL"; return result
    items = r.json().get("items") or []
    if not items:
        problems.append(("setup", "token's account has no YouTube channel"))
        result["verdict"] = "FAIL"; return result
    ch = items[0]
    step("channel", True, {"id": ch["id"], "title": ch["snippet"]["title"]})

    # 2. pick an existing video (never creates one)
    if not video_id:
        uploads = ch["contentDetails"]["relatedPlaylists"]["uploads"]
        r = get(f"{DATA_API}/playlistItems", {"part": "contentDetails", "playlistId": uploads, "maxResults": 5})
        d = diagnose(r, "YouTube Data API playlistItems.list")
        if d:
            problems.append(d); step("pick_video", False); result["verdict"] = "FAIL"; return result
        ids = [i["contentDetails"]["videoId"] for i in r.json().get("items", [])]
        if not ids:
            problems.append(("setup", "channel has no uploaded videos to test with"))
            result["verdict"] = "FAIL"; return result
        video_id = ids[-1]          # oldest of the latest five: most likely old enough to have processed data
    # 3. the video's own metadata + near-real-time counts (Data API)
    r = get(f"{DATA_API}/videos", {"part": "snippet,statistics", "id": video_id})
    d = diagnose(r, "YouTube Data API videos.list")
    if d:
        problems.append(d); step("video", False); result["verdict"] = "FAIL"; return result
    vi = (r.json().get("items") or [None])[0]
    if not vi:
        problems.append(("setup", f"video {video_id} not found"))
        result["verdict"] = "FAIL"; return result
    if vi["snippet"]["channelId"] != ch["id"]:
        problems.append(("setup", "that video belongs to a different channel: Analytics only works for your own videos"))
    published = datetime.fromisoformat(vi["snippet"]["publishedAt"].replace("Z", "+00:00")).date()
    step("video", True, {"id": video_id, "title": vi["snippet"]["title"], "publishedAt": vi["snippet"]["publishedAt"],
                         "data_api_viewCount": vi["statistics"].get("viewCount")})
    start, end = published, now.date() - timedelta(days=DELAY_DAYS)
    if end < start:
        problems.append(("too_new", f"video is younger than {DELAY_DAYS} days: no fully processed Analytics day yet (expected)"))
        result["verdict"] = "INCONCLUSIVE"; return result

    # 4. Analytics totals - exact production query
    q = {"ids": "channel==MINE", "startDate": start.isoformat(), "endDate": end.isoformat(),
         "filters": f"video=={video_id}", "metrics": ",".join(FIELDS)}
    r = get(REPORTS, q)
    d = diagnose(r, "YouTube Analytics reports.query (totals)")
    if d:
        problems.append(d); step("analytics_totals", False)
    else:
        j = r.json()
        rows = j.get("rows") or []
        step("analytics_totals", bool(rows), {"rows": len(rows)} if rows else
             "API returned no rows (not yet reported, or too little traffic): treated as NO DATA, not zero")
        if not rows:
            problems.append(("no_data", "Analytics returned no rows for the totals query"))
    # 5. audience retention - exact production query
    q = {"ids": "channel==MINE", "startDate": start.isoformat(), "endDate": end.isoformat(),
         "dimensions": "elapsedVideoTimeRatio", "filters": f"video=={video_id};audienceType==ORGANIC",
         "metrics": "audienceWatchRatio,relativeRetentionPerformance"}
    r = get(REPORTS, q)
    d = diagnose(r, "YouTube Analytics reports.query (retention)")
    if d:
        step("analytics_retention", False, d[1])
        if d[0] != "bad_request":
            problems.append(d)           # 400 'not supported' is a legitimate 'unavailable', not a failure
    else:
        n = len(r.json().get("rows") or [])
        step("analytics_retention", n > 0, {"points": n} if n else "no retention rows: unavailable (low traffic is withheld)")
    totals_ok = any(s["step"] == "analytics_totals" and s["ok"] for s in result["steps"])
    blocking = [p for p in problems if p[0] not in ("no_data",)]
    result["verdict"] = "PASS" if totals_ok and not blocking else ("INCONCLUSIVE" if not blocking else "FAIL")
    return result


def scrub(text, secrets):
    for s in secrets:
        if s and len(s) > 8:
            text = text.replace(s, "<redacted>")
    return text


def main(argv=None, http=None, now=None):
    ap = argparse.ArgumentParser(prog="shorts.smoke_youtube_analytics", description=__doc__.split("\n")[0])
    ap.add_argument("--video-id", help="an existing video on your channel (default: auto-pick from your uploads)")
    ap.add_argument("--out", help="directory for the JSON transcript (default: <data>/smoke)")
    a = ap.parse_args(argv)
    tokens = ReadOnlyTokens(Tokens("youtube"))
    http = http or GuardedHttp()
    res = run_smoke(http, tokens, a.video_id, now=now)
    secrets = []
    if tokens.exists():
        t = tokens.load()
        secrets = [t.get("access_token"), t.get("refresh_token"), os.getenv("GOOGLE_CLIENT_SECRET")]
    out = {"verdict": res["verdict"], "steps": res["steps"], "problems": [list(p) for p in res["problems"]],
           "http_transcript": http.log, "finished_utc": datetime.now(timezone.utc).isoformat()}
    text = scrub(json.dumps(out, indent=2, default=str), secrets)
    path = Path(a.out or data_dir() / "smoke")
    path.mkdir(parents=True, exist_ok=True)
    f = path / f"youtube_analytics_smoke_{int(time.time())}.json"
    f.write_text(text)
    print(text)
    print(f"\n== VERDICT: {res['verdict']} ==  (transcript saved to {f}; only GET requests and the OAuth refresh can be sent)")
    for kind, msg in res["problems"]:
        print(f"  PROBLEM [{kind}]: {msg}")
    return 0 if res["verdict"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
