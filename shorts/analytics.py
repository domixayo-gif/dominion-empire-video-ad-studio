"""Dated YouTube Analytics snapshots tied to publication -> video -> source/clip -> config version.
Rules: unreported metrics stay NULL (never 0); young data is 'delayed' and not fetched; auth/quota errors
stop the run safely; one failed attempt never blocks later retries."""
import json
import time
from datetime import datetime, timedelta, timezone

from .publishers.base import AuthError, QuotaError
from .youtube_analytics import AnalyticsUnavailable, ApiNotEnabled

PLATFORM_ANALYTICS = {
    "youtube": {"available": True, "metrics": "views, watch time, avg view duration, avg view %, likes, comments, "
                "shares, subscribers gained; retention curve when YouTube provides it",
                "note": "needs the yt-analytics.readonly scope on the channel owner's token"},
    "facebook": {"available": False, "reason": "analytics not implemented or verified"},
    "instagram": {"available": False, "reason": "analytics not implemented or verified"},
    "tiktok": {"available": False, "reason": "analytics not implemented or verified"},
}


def _d(ts):
    return datetime.fromtimestamp(ts, timezone.utc).date()


class AnalyticsCollector:
    def __init__(self, store, client, now=time.time, notify=None):
        self.store, self.client, self.now, self.notify = store, client, now, notify

    # ---- which snapshots are due
    def due(self, cfg):
        today = _d(self.now())
        rows = self.store.all(
            "SELECT p.id pid, p.remote_id, p.published_at, p.updated, v.id vid, v.source_id, v.start, v.end, v.config_version "
            "FROM publications p JOIN videos v ON v.id=p.video_id "
            "WHERE p.platform='youtube' AND p.state='published' AND p.remote_id IS NOT NULL")
        out = []
        for r in rows:
            pub_day = _d(r["published_at"] or r["updated"])
            age = (today - pub_day).days
            ready = [b for b in cfg["analytics_ages_days"] if age >= b]
            if not ready:
                continue
            bucket = max(ready)                      # one snapshot per run: the newest bucket reached
            prev = self.store.one("SELECT status, snapshot_date FROM analytics_snapshots WHERE publication_id=? AND age_bucket=?",
                                  (r["pid"], bucket))
            if prev and (prev["status"] in ("ok", "partial") or prev["snapshot_date"] == today.isoformat()):
                continue                              # done, or already tried today
            out.append({**r, "age": age, "bucket": bucket, "pub_day": pub_day})
        return out

    # ---- one run
    def run(self):
        cfg = self.store.config()
        summary = {"attempted": 0, "ok": 0, "partial": 0, "no_data": 0, "delayed": 0, "error": 0, "stopped": None}
        until = float(self.store.get("analytics_backoff_until", 0) or 0)
        if self.now() < until:
            summary["stopped"] = "quota_backoff"
            return summary
        started = time.monotonic()
        for item in self.due(cfg)[: cfg["analytics_max_per_run"]]:
            if time.monotonic() - started > cfg["analytics_max_seconds"]:
                summary["stopped"] = "time_budget"      # never hog the worker; remaining items wait for the next run
                break
            try:
                status = self._snapshot(item, cfg)
            except AuthError as e:
                self._account_alert(str(e), "needs_reconnect")
                summary["stopped"] = "auth"
                break
            except ApiNotEnabled as e:
                self._account_alert(str(e), "api_not_enabled")
                summary["stopped"] = "api_not_enabled"
                break
            except QuotaError:
                self.store.put("analytics_backoff_until", self.now() + 6 * 3600)
                summary["stopped"] = "quota"
                break
            except Exception as e:  # noqa: BLE001 - network/5xx: record, continue, retry next run
                status = "error"
                try:
                    self._write(item, cfg, "error", {}, note=f"{type(e).__name__}: {e}"[:300])
                except Exception:  # noqa: BLE001 - even a failed note must not abort the run
                    pass
            summary["attempted"] += 1
            summary[status] += 1
            if status in ("ok", "partial"):
                self.store.q("DELETE FROM accounts WHERE platform='youtube_analytics'")
        return summary

    def _snapshot(self, item, cfg):
        # Official docs: 48-72h latency; the API silently truncates to the last fully processed day.
        # Ask only for complete days (today - delay) so every snapshot covers a comparable, finished window.
        end_day = _d(self.now()) - timedelta(days=cfg["analytics_delay_days"])
        if end_day < item["pub_day"]:
            self._write(item, cfg, "delayed", {}, note="no fully processed day yet; not requested")
            return "delayed"
        start, end = item["pub_day"].isoformat(), end_day.isoformat()
        totals = self.client.video_totals(item["remote_id"], start, end)
        if totals is None:
            self._write(item, cfg, "no_data", {}, note="API returned no rows (not yet reported, or no views)")
            return "no_data"
        needed = ("avg_view_duration_s", "avg_view_pct")
        status = "ok" if totals.get("views") is not None and all(totals.get(k) is not None for k in needed) else "partial"
        retention, rstatus = None, "not_requested"
        if (totals.get("views") or 0) >= cfg["analytics_retention_min_views"]:
            curve = self.client.retention_curve(item["remote_id"], start, end)
            retention, rstatus = (json.dumps(curve), "available") if curve else (None, "unavailable")
        self._write(item, cfg, status, totals, retention=retention, rstatus=rstatus, window=(start, end))
        return status

    def _write(self, item, cfg, status, m, retention=None, rstatus="not_requested", window=(None, None), note=None):
        today = _d(self.now()).isoformat()
        cols = ("views", "watch_minutes", "avg_view_duration_s", "avg_view_pct", "likes", "comments", "shares", "subs_gained")
        vals = [m.get(c) for c in cols]
        self.store.q(
            "INSERT INTO analytics_snapshots(platform,publication_id,remote_id,video_id,source_id,clip_start,clip_end,"
            "video_config_version,snapshot_config_version,age_bucket,age_days,snapshot_date,fetched,window_start,window_end,"
            "status," + ",".join(cols) + ",retention_status,retention_json,note) "
            "VALUES('youtube',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?," + ",".join("?" * len(cols)) + ",?,?,?) "
            "ON CONFLICT(publication_id,age_bucket) DO UPDATE SET snapshot_date=excluded.snapshot_date,fetched=excluded.fetched,"
            "age_days=excluded.age_days,window_start=excluded.window_start,window_end=excluded.window_end,"
            "status=excluded.status,retention_status=excluded.retention_status,retention_json=excluded.retention_json,"
            "note=excluded.note,snapshot_config_version=excluded.snapshot_config_version,attempts=attempts+1,"
            + ",".join(f"{c}=excluded.{c}" for c in cols),
            (item["pid"], item["remote_id"], item["vid"], item["source_id"], item["start"], item["end"],
             item["config_version"], self.store.config_version(), item["bucket"], item["age"], today, self.now(),
             window[0], window[1], status, *vals, rstatus, retention, note))

    def _account_alert(self, msg, status="needs_reconnect"):
        row = self.store.one("SELECT updated FROM accounts WHERE platform='youtube_analytics'")
        now = self.now()
        self.store.q("INSERT INTO accounts(platform,status,detail,updated) VALUES('youtube_analytics',?,?,?) "
                     "ON CONFLICT(platform) DO UPDATE SET status=excluded.status,detail=excluded.detail,updated=excluded.updated",
                     (status, msg, now))
        if not row or now - row["updated"] > 86400:   # at most one alert per day
            self.store.notify(f"YouTube Analytics unavailable: {msg}")
            if self.notify:
                try:
                    self.notify(f"YouTube Analytics unavailable: {msg}")
                except Exception:  # noqa: BLE001
                    pass


def snapshot_summary(store):
    rows = store.all("SELECT status, COUNT(*) n FROM analytics_snapshots GROUP BY status")
    acct = store.one("SELECT status, detail FROM accounts WHERE platform='youtube_analytics'")
    return {"snapshots_by_status": {r["status"]: r["n"] for r in rows}, "account": acct}
