"""YouTube Analytics API v2 client (separate from the Data API used for uploads).
Audited against developers.google.com/youtube/analytics (channel_reports, metrics, dimensions, data_model):
  * Basic-stats video report = no dimensions, filter video==ID, metrics views, estimatedMinutesWatched,
    averageViewDuration, averageViewPercentage, likes, comments, shares, subscribersGained.
  * Audience-retention report = dimension elapsedVideoTimeRatio (required), metrics audienceWatchRatio /
    relativeRetentionPerformance, filter video==<single ID> (required), audienceType==ORGANIC (optional).
Requires scope https://www.googleapis.com/auth/yt-analytics.readonly. Unreported values are None - never 0."""
from .publishers.base import AuthError, Publisher, QuotaError

REPORTS = "https://youtubeanalytics.googleapis.com/v2/reports"
SCOPE = "https://www.googleapis.com/auth/yt-analytics.readonly"
QUOTA_REASONS = {"quotaExceeded", "rateLimitExceeded", "dailyLimitExceeded", "userRateLimitExceeded",
                 "RATE_LIMIT_EXCEEDED", "RESOURCE_EXHAUSTED", "RATE_LIMIT_EXCEEDED_PER_MINUTE"}
NOT_ENABLED_REASONS = {"accessNotConfigured", "SERVICE_DISABLED", "API_KEY_SERVICE_BLOCKED"}
SCOPE_REASONS = {"insufficientPermissions", "ACCESS_TOKEN_SCOPE_INSUFFICIENT", "forbidden"}
FIELDS = {"views": "views", "estimatedMinutesWatched": "watch_minutes", "averageViewDuration": "avg_view_duration_s",
          "averageViewPercentage": "avg_view_pct", "likes": "likes", "comments": "comments", "shares": "shares",
          "subscribersGained": "subs_gained"}


class AnalyticsUnavailable(Exception):
    """HTTP 400: the API cannot produce this report for this video/window (e.g. 'The query is not supported')."""


class ApiNotEnabled(Exception):
    """YouTube Analytics API is disabled in the Google Cloud project: an operator fix, not a reconnect."""


def _reasons(r):
    out = set()
    try:
        err = r.json().get("error", {})
    except (ValueError, AttributeError):
        return out
    if isinstance(err, dict):
        out |= {e.get("reason") for e in err.get("errors", []) if isinstance(e, dict)}
        out |= {d.get("reason") for d in err.get("details", []) if isinstance(d, dict)}
        if err.get("status"):
            out.add(err["status"])
    out.discard(None)
    return out


def classify_error(r):
    """Map an HTTP error response to an exception (or None if the response is not an error)."""
    sc, rs = r.status_code, _reasons(r)
    if sc < 400:
        return None
    if sc == 401:
        return AuthError("YouTube Analytics rejected the token (expired or revoked)")
    if sc == 429 or rs & QUOTA_REASONS:
        return QuotaError(f"YouTube Analytics quota/rate limit reached ({sorted(rs) or sc})")
    if sc == 403 and rs & NOT_ENABLED_REASONS:
        return ApiNotEnabled("YouTube Analytics API is not enabled in the Google Cloud project")
    if sc == 403:
        return AuthError(f"YouTube Analytics access forbidden ({sorted(rs) or 'no reason given'}): "
                         "missing yt-analytics.readonly scope, or token is not the channel owner's")
    if sc == 400:
        return AnalyticsUnavailable(r.text[:200])
    if sc >= 500:
        return RuntimeError(f"YouTube Analytics server error {sc}")
    return RuntimeError(f"YouTube Analytics unexpected HTTP {sc}")


class YouTubeAnalytics(Publisher):
    name = "youtube"            # shares the channel owner's token file with the uploader
    token_url = "https://oauth2.googleapis.com/token"
    client_id_env, client_secret_env = "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET"

    def _request(self, params, force_refresh=False):
        tok = self.access_token(force_refresh=force_refresh)
        scope = self.tokens.load().get("scope")
        if scope is not None and SCOPE not in scope.split():
            raise AuthError("YouTube token lacks the yt-analytics.readonly scope: reconnect the account")
        return self.http.get(REPORTS, params={"ids": "channel==MINE", **params},
                             headers={"Authorization": f"Bearer {tok}"}, timeout=30)

    def _get(self, params):
        r = self._request(params)
        if r.status_code == 401:          # token may have been revoked/rotated early: one forced refresh, then give up
            r = self._request(params, force_refresh=True)
        err = classify_error(r)
        if err:
            raise err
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
        return {FIELDS[k]: _num(row.get(k)) for k in FIELDS}

    def retention_curve(self, video_id, start, end):
        """~100 points {ratio 0.01..1.0, audience_watch_ratio, relative_performance}; None when unavailable/malformed."""
        try:
            j = self._get({"startDate": start, "endDate": end, "dimensions": "elapsedVideoTimeRatio",
                           "filters": f"video=={video_id};audienceType==ORGANIC",
                           "metrics": "audienceWatchRatio,relativeRetentionPerformance"})
        except AnalyticsUnavailable:
            return None
        names = [h["name"] for h in j.get("columnHeaders", [])]
        out = []
        for row in j.get("rows") or []:
            d = dict(zip(names, row))
            pt = {"ratio": _num(d.get("elapsedVideoTimeRatio")), "audience_watch_ratio": _num(d.get("audienceWatchRatio")),
                  "relative_performance": _num(d.get("relativeRetentionPerformance"))}
            if pt["ratio"] is None or not (0 < pt["ratio"] <= 1.0001) or pt["audience_watch_ratio"] is None \
                    or pt["audience_watch_ratio"] < 0:
                return None             # malformed -> treat as unavailable, never store guesses
            rp = pt["relative_performance"]
            if rp is not None and not (0 <= rp <= 1):
                return None
            out.append(pt)
        if not out or len(out) > 100:
            return None
        return sorted(out, key=lambda x: x["ratio"])


def _num(v):
    """Numbers pass through; None/NaN/non-numeric -> None (an unreported value is never 0)."""
    if isinstance(v, bool) or v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if f != f else (int(f) if f == int(f) and abs(f) < 1e15 and not isinstance(v, float) else f)
