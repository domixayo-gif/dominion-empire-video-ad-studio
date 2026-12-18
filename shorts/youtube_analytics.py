"""YouTube Analytics API v2 client (separate from the Data API used for uploads).
Requires the OAuth scope https://www.googleapis.com/auth/yt-analytics.readonly on the channel owner's token.
Unreported values are returned as None - never 0."""
from .publishers.base import AuthError, Publisher, QuotaError

REPORTS = "https://youtubeanalytics.googleapis.com/v2/reports"
SCOPE = "https://www.googleapis.com/auth/yt-analytics.readonly"
QUOTA_REASONS = {"quotaExceeded", "rateLimitExceeded", "dailyLimitExceeded", "userRateLimitExceeded"}
FIELDS = {"views": "views", "estimatedMinutesWatched": "watch_minutes", "averageViewDuration": "avg_view_duration_s",
          "averageViewPercentage": "avg_view_pct", "likes": "likes", "comments": "comments", "shares": "shares",
          "subscribersGained": "subs_gained"}


class AnalyticsUnavailable(Exception):
    """The API says this report cannot be produced for this video/window (HTTP 400)."""


def _reasons(r):
    try:
        return {e.get("reason") for e in r.json().get("error", {}).get("errors", [])}
    except (ValueError, AttributeError):
        return set()


class YouTubeAnalytics(Publisher):
    name = "youtube"            # shares the channel owner's token file with the uploader
    token_url = "https://oauth2.googleapis.com/token"
    client_id_env, client_secret_env = "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET"

    def _get(self, params):
        tok = self.access_token()
        scope = self.tokens.load().get("scope")
        if scope is not None and SCOPE not in scope.split():
            raise AuthError("YouTube token lacks the yt-analytics.readonly scope: reconnect the account")
        r = self.http.get(REPORTS, params={"ids": "channel==MINE", **params},
                          headers={"Authorization": f"Bearer {tok}"}, timeout=30)
        sc = r.status_code
        if sc == 401:
            raise AuthError("YouTube Analytics rejected the token")
        if sc == 429 or (sc == 403 and _reasons(r) & QUOTA_REASONS):
            raise QuotaError("YouTube Analytics quota/rate limit reached")
        if sc == 403:
            raise AuthError("YouTube Analytics access forbidden (missing scope or not the channel owner)")
        if sc == 400:
            raise AnalyticsUnavailable(r.text[:200])
        if sc >= 500:
            raise RuntimeError(f"YouTube Analytics server error {sc}")
        r.raise_for_status()
        return r.json()

    def video_totals(self, video_id, start, end):
        """dict of snapshot fields (None where unreported) or None if the API has no rows for the window."""
        j = self._get({"startDate": start, "endDate": end, "filters": f"video=={video_id}",
                       "metrics": ",".join(FIELDS)})
        rows = j.get("rows") or []
        if not rows:
            return None
        names = [h["name"] for h in j.get("columnHeaders", [])]
        row = dict(zip(names, rows[0]))
        return {FIELDS[k]: row.get(k) for k in FIELDS}

    def retention_curve(self, video_id, start, end):
        """List of {ratio, audience_watch_ratio, relative_performance}, or None when YouTube doesn't provide it."""
        try:
            j = self._get({"startDate": start, "endDate": end, "dimensions": "elapsedVideoTimeRatio",
                           "filters": f"video=={video_id};audienceType==ORGANIC",
                           "metrics": "audienceWatchRatio,relativeRetentionPerformance"})
        except AnalyticsUnavailable:
            return None
        rows = j.get("rows") or []
        if not rows:
            return None
        names = [h["name"] for h in j.get("columnHeaders", [])]
        out = []
        for row in rows:
            d = dict(zip(names, row))
            out.append({"ratio": d.get("elapsedVideoTimeRatio"), "audience_watch_ratio": d.get("audienceWatchRatio"),
                        "relative_performance": d.get("relativeRetentionPerformance")})
        return out
