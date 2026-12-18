import json
import time

import pytest

from shorts import learning
from shorts.analytics import AnalyticsCollector, PLATFORM_ANALYTICS
from shorts.config import DEFAULTS
from shorts.db import Store
from shorts.publishers.base import Tokens
from shorts.youtube_analytics import SCOPE, YouTubeAnalytics

DAY = 86400
T0 = 1_800_000_000.0 + 10 * 3600


class R:
    def __init__(self, code=200, js=None, text=""):
        self.status_code, self._js, self.text, self.headers = code, js or {}, text or json.dumps(js or {}), {}

    def json(self):
        return self._js

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


TOTAL_HEADERS = [{"name": n} for n in ("views", "estimatedMinutesWatched", "averageViewDuration", "averageViewPercentage",
                                       "likes", "comments", "shares", "subscribersGained")]
RET_HEADERS = [{"name": "elapsedVideoTimeRatio"}, {"name": "audienceWatchRatio"}, {"name": "relativeRetentionPerformance"}]


class AHttp:
    """Fake Analytics API. handler(params) -> R. Records calls."""

    def __init__(self, handler):
        self.handler, self.calls, self.token_posts = handler, [], []
        self.token_response = R(js={"access_token": "refreshed", "expires_in": 3600})

    def post(self, url, data=None, timeout=None, **kw):
        assert url == "https://oauth2.googleapis.com/token"
        self.token_posts.append(data)
        return self.token_response

    def get(self, url, params=None, headers=None, timeout=None):
        assert "youtubeanalytics.googleapis.com" in url and params["ids"] == "channel==MINE"
        self.calls.append(params)
        return self.handler(params)


def good(params):
    if "dimensions" in params:
        return R(js={"columnHeaders": RET_HEADERS, "rows": [[0.01, 1.0, 0.5], [0.5, 0.62, 0.4], [1.0, 0.3, 0.2]]})
    return R(js={"columnHeaders": TOTAL_HEADERS, "rows": [[500, 120.5, 21.0, 70.0, 40, 5, 8, 3]]})


@pytest.fixture
def tokens(tmp_path, monkeypatch):
    monkeypatch.setenv("SHORTS_TOKEN_DIR", str(tmp_path / "tok"))
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "x"); monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "x")
    Tokens("youtube").save({"access_token": "a", "refresh_token": "r", "expires_at": time.time() + 10 ** 6,
                            "scope": f"https://www.googleapis.com/auth/youtube.upload {SCOPE}"})


class Clock:
    t = T0

    def __call__(self):
        return self.t


@pytest.fixture
def st(tmp_path):
    return Store(tmp_path / "a.db")


def seed(store, remote="YT1", published_at=T0, source=None, start=0, cat="prayer", dur=25, hook="h.", cfgv=None):
    src = source or store.add_source(f"src-{remote}", license="owned", owner="o", evidence="e", status="approved")
    v = store.q("INSERT INTO videos(source_id,start,end,category,duration,hook,state,config_version) VALUES(?,?,?,?,?,?,?,?)",
                (src["id"], start, start + dur, cat, dur, hook, "approved", cfgv if cfgv is not None else store.config_version())).lastrowid
    p = store.q("INSERT INTO publications(video_id,platform,state,remote_id,published_at,updated) VALUES(?,?,?,?,?,?)",
                (v, "youtube", "published", remote, published_at, published_at)).lastrowid
    return p, v, src


def collector(store, handler, clock, notify=None):
    http = AHttp(handler)
    return AnalyticsCollector(store, YouTubeAnalytics(http=http), clock, notify), http


# ---------- successful retrieval + lineage
def test_successful_snapshot_with_lineage_and_retention(st, tokens):
    clock = Clock()
    st.set_config({"daily_target": 100}, "v1")          # config version 1 at production time
    p, v, src = seed(st, start=30)
    st.set_config({"daily_target": 90}, "v2")                    # config moves on after production
    clock.t = T0 + 8 * DAY
    c, http = collector(st, good, clock)
    s = c.run()
    assert s["ok"] == 1 and s["attempted"] == 1
    r = st.one("SELECT * FROM analytics_snapshots")
    assert (r["views"], r["watch_minutes"], r["avg_view_duration_s"], r["avg_view_pct"]) == (500, 120.5, 21.0, 70.0)
    assert (r["likes"], r["comments"], r["shares"], r["subs_gained"]) == (40, 5, 8, 3)
    assert r["age_bucket"] == 7 and r["status"] == "ok" and r["platform"] == "youtube" and r["remote_id"] == "YT1"
    assert (r["video_id"], r["source_id"], r["clip_start"], r["clip_end"]) == (v, src["id"], 30, 55)
    assert r["video_config_version"] == 1 and r["snapshot_config_version"] == 2     # production vs. snapshot-time config
    assert r["retention_status"] == "available" and len(json.loads(r["retention_json"])) == 3
    from datetime import datetime, timezone
    day = lambda t: datetime.fromtimestamp(t, timezone.utc).date().isoformat()
    assert (r["window_start"], r["window_end"], r["snapshot_date"]) == (day(T0), day(T0 + 5 * DAY), day(T0 + 8 * DAY))   # window ends at today-3 (complete days)


def test_dated_snapshots_accumulate_over_time(st, tokens):
    clock = Clock()
    seed(st)
    c, _ = collector(st, good, clock)
    for days in (5, 7, 14, 30, 31):
        clock.t = T0 + days * DAY
        c.run()
    rows = st.all("SELECT age_bucket, snapshot_date FROM analytics_snapshots ORDER BY age_bucket")
    assert [r["age_bucket"] for r in rows] == [5, 7, 14, 30]       # history kept, one per bucket
    assert len({r["snapshot_date"] for r in rows}) == 4
    n = len(c.client.http.calls)
    c.run()
    assert len(c.client.http.calls) == n                             # nothing re-fetched once complete


# ---------- missing data is never zero
def test_missing_metrics_stay_null_and_status_partial(st, tokens):
    def partial(params):
        if "dimensions" in params:
            return R(400, text="not supported")
        return R(js={"columnHeaders": TOTAL_HEADERS, "rows": [[500, 100, None, None, 40, 5, 8, None]]})
    clock = Clock(); clock.t = T0 + 7 * DAY
    seed(st)
    c, _ = collector(st, partial, clock)
    assert c.run()["partial"] == 1
    r = st.one("SELECT * FROM analytics_snapshots")
    assert r["status"] == "partial" and r["views"] == 500
    assert r["avg_view_duration_s"] is None and r["avg_view_pct"] is None and r["subs_gained"] is None   # NOT 0
    assert r["retention_status"] == "unavailable" and r["retention_json"] is None                        # not invented


def test_no_rows_means_no_data_not_zero_views_and_retries_next_day(st, tokens):
    calls = {"n": 0}
    def empty(params):
        calls["n"] += 1
        return R(js={"columnHeaders": TOTAL_HEADERS})
    clock = Clock(); clock.t = T0 + 7 * DAY
    seed(st)
    c, _ = collector(st, empty, clock)
    assert c.run()["no_data"] == 1
    r = st.one("SELECT * FROM analytics_snapshots")
    assert r["status"] == "no_data" and r["views"] is None and r["retention_status"] == "not_requested"
    c.run(); assert calls["n"] == 1                                  # not hammered within the same day
    clock.t += DAY
    c.run(); assert calls["n"] == 2 and st.one("SELECT attempts FROM analytics_snapshots")["attempts"] == 2


def test_low_view_video_skips_retention_request(st, tokens):
    def low(params):
        assert "dimensions" not in params                            # curve must not be requested
        return R(js={"columnHeaders": TOTAL_HEADERS, "rows": [[12, 3, 9, 40, 1, 0, 0, 0]]})
    clock = Clock(); clock.t = T0 + 7 * DAY
    seed(st)
    collector(st, low, clock)[0].run()
    assert st.one("SELECT retention_status s FROM analytics_snapshots")["s"] == "not_requested"


# ---------- delayed reporting
def test_young_publication_is_not_queried(st, tokens):
    clock = Clock(); clock.t = T0 + 1 * DAY                          # published yesterday, first bucket is day 3
    seed(st)
    c, http = collector(st, good, clock)
    assert c.run()["attempted"] == 0 and http.calls == [] and st.all("SELECT * FROM analytics_snapshots") == []


def test_bucket_inside_delay_window_is_marked_delayed_without_api_call(st, tokens):
    st.set_config({"analytics_ages_days": [1], "analytics_delay_days": 2}, "t")
    clock = Clock(); clock.t = T0 + 1 * DAY
    seed(st)
    c, http = collector(st, good, clock)
    assert c.run()["delayed"] == 1 and http.calls == []
    assert st.one("SELECT status, views FROM analytics_snapshots") == {"status": "delayed", "views": None}


# ---------- auth failures
def test_http_401_flags_account_and_alerts_once_per_day(st, tokens):
    clock = Clock(); clock.t = T0 + 7 * DAY
    seed(st, "A"); seed(st, "B")
    sent = []
    c, http = collector(st, lambda p: R(401, text="unauthorized"), clock, notify=sent.append)
    s = c.run()
    assert s["stopped"] == "auth" and len(http.calls) == 2 and len(http.token_posts) == 1   # one forced refresh+retry, then stop
    assert st.one("SELECT status FROM accounts WHERE platform='youtube_analytics'")["status"] == "needs_reconnect"
    c.run()
    assert len(st.all("SELECT * FROM notifications")) == 1 and len(sent) == 1
    assert st.all("SELECT * FROM analytics_snapshots") == []          # nothing fabricated


def test_missing_scope_detected_locally_without_api_call(st, tokens):
    Tokens("youtube").save({"access_token": "a", "expires_at": time.time() + 10 ** 6, "scope": "https://www.googleapis.com/auth/youtube.upload"})
    clock = Clock(); clock.t = T0 + 7 * DAY
    seed(st)
    c, http = collector(st, good, clock)
    assert c.run()["stopped"] == "auth" and http.calls == []
    assert "scope" in st.one("SELECT detail FROM accounts WHERE platform='youtube_analytics'")["detail"]


def test_403_forbidden_is_auth_not_quota(st, tokens):
    clock = Clock(); clock.t = T0 + 7 * DAY
    seed(st)
    forbidden = R(403, js={"error": {"errors": [{"reason": "forbidden"}]}})
    assert collector(st, lambda p: forbidden, clock)[0].run()["stopped"] == "auth"


def test_upload_pipeline_unaffected_when_analytics_fail(st, tokens):
    clock = Clock(); clock.t = T0 + 7 * DAY
    seed(st)
    collector(st, lambda p: R(401), clock)[0].run()
    assert st.one("SELECT state FROM publications")["state"] == "published"     # publishing state untouched


# ---------- quota / transient errors
def test_quota_error_backs_off_then_resumes(st, tokens):
    clock = Clock(); clock.t = T0 + 7 * DAY
    seed(st, "A"); seed(st, "B")
    quota = R(403, js={"error": {"errors": [{"reason": "quotaExceeded"}]}})
    c, http = collector(st, lambda p: quota, clock)
    assert c.run()["stopped"] == "quota" and len(http.calls) == 1
    assert c.run()["stopped"] == "quota_backoff" and len(http.calls) == 1       # no calls while backing off
    c.client.http.handler = good
    clock.t += 7 * 3600
    s = c.run()
    assert s["ok"] == 2 and s["stopped"] is None


def test_http_429_is_quota(st, tokens):
    clock = Clock(); clock.t = T0 + 7 * DAY
    seed(st)
    assert collector(st, lambda p: R(429), clock)[0].run()["stopped"] == "quota"


def test_server_error_recorded_and_other_videos_continue(st, tokens):
    clock = Clock(); clock.t = T0 + 7 * DAY
    seed(st, "BAD"); seed(st, "OK")
    def h(params):
        return R(503) if params["filters"].startswith("video==BAD") else good(params)
    s = collector(st, h, clock)[0].run()
    assert s["error"] == 1 and s["ok"] == 1
    bad = st.one("SELECT status, views FROM analytics_snapshots WHERE remote_id='BAD'")
    assert bad == {"status": "error", "views": None}


def test_per_run_cap_respected(st, tokens):
    st.set_config({"analytics_max_per_run": 2}, "t")
    clock = Clock(); clock.t = T0 + 7 * DAY
    for i in range(5):
        seed(st, f"V{i}")
    assert collector(st, good, clock)[0].run()["attempted"] == 2


# ---------- other platforms
def test_other_platforms_marked_unavailable():
    for p in ("facebook", "instagram", "tiktok"):
        assert PLATFORM_ANALYTICS[p]["available"] is False
    assert PLATFORM_ANALYTICS["youtube"]["available"] is True


# ---------- learning gates
def snap(store, cat, n, views=1000, likes=10, comments=0, shares=0, sources=5, bucket=7, status="ok", pct=60.0, dur=25, platform="youtube", age_days=None):
    srcs = [store.add_source(f"{cat}-{status}-{platform}-{i}-{time.time_ns()}", license="owned", owner="o", evidence="e", status="approved") for i in range(sources)]
    for i in range(n):
        p, v, _ = seed(store, f"{cat}{time.time_ns()}", source=srcs[i % sources], start=i * 100 + len(store.all("SELECT 1 FROM videos")) * 10000, cat=cat, dur=dur)
        store.q("INSERT INTO analytics_snapshots(platform,publication_id,video_id,source_id,age_bucket,age_days,snapshot_date,status,views,likes,comments,shares,avg_view_pct) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", (platform, p, v, srcs[i % sources]["id"], bucket, age_days if age_days is not None else bucket,
                                                       "2027-01-20", status, views, likes, comments, shares, pct))


def test_learning_blocked_until_sample_size_and_reports_why(st):
    snap(st, "prayer", 3, likes=500); snap(st, "hope", 3, likes=10)
    v0 = st.config_version()
    assert learning.propose_update(st) == {} and st.config_version() == v0
    reasons = json.loads(st.get("learning_last_check"))["reasons"]
    assert any("prayer has 3 videos" in r for r in reasons)


def test_learning_applies_one_bounded_versioned_step_when_gates_pass(st):
    snap(st, "prayer", 25, likes=300); snap(st, "hope", 25, likes=10)
    v0 = st.config_version()
    ch = learning.propose_update(st)
    w = ch["category_weights"]
    assert w["prayer"] > w["hope"] and max(w.values()) <= 1.2 and min(w.values()) >= 0.8
    assert st.config_version() == v0 + 1 and st.config()["category_weights"] == w


def test_learning_ignores_young_unmatured_error_and_nodata_snapshots(st):
    snap(st, "prayer", 25, bucket=3, likes=300); snap(st, "hope", 25, bucket=3, likes=10)      # too young (<7d)
    snap(st, "grace", 25, status="no_data"); snap(st, "faith", 25, status="error")
    ev = learning.evaluate(st)
    assert not ev["ready"] and ev["usable_videos"] == 0 and ev["report"]["category"] == {}


def test_null_metrics_are_excluded_not_zeroed(st):
    snap(st, "prayer", 25); snap(st, "hope", 25)
    st.q("UPDATE analytics_snapshots SET likes=NULL WHERE publication_id IN (SELECT p.id FROM publications p JOIN videos v ON v.id=p.video_id WHERE v.category='prayer')")
    ev = learning.evaluate(st)
    assert ev["report"]["category"]["prayer"]["engagement"] is None          # unknown, not 0.0
    assert not ev["ready"] and any("prayer has no engagement data" in r for r in ev["reasons"])


def test_learning_requires_distinct_sources(st):
    snap(st, "prayer", 25, sources=1, likes=300); snap(st, "hope", 25, sources=5, likes=10)
    ev = learning.evaluate(st)
    assert not ev["ready"] and any("prayer comes from 1 source" in r for r in ev["reasons"])


def test_learning_rejects_group_dominated_by_one_viral_video(st):
    snap(st, "prayer", 25, views=100, likes=5); snap(st, "hope", 25, views=100, likes=5)
    st.q("UPDATE analytics_snapshots SET views=1000000 WHERE id=(SELECT MIN(id) FROM analytics_snapshots)")
    assert any("dominated by one video" in r for r in learning.evaluate(st)["reasons"])


def test_learning_ignores_low_view_videos(st):
    snap(st, "prayer", 25, views=10, likes=9); snap(st, "hope", 25, views=10)
    assert learning.evaluate(st)["usable_videos"] == 0


def test_non_youtube_rows_never_feed_learning(st):
    snap(st, "prayer", 25, platform="tiktok"); snap(st, "hope", 25, platform="tiktok")
    ev = learning.evaluate(st)
    assert ev["usable_videos"] == 0 and ev["platforms"]["tiktok"]["available"] is False


def test_retention_objective_uses_reported_avg_view_pct(st):
    st.set_config({"learning_objective": "retention"}, "t")
    snap(st, "prayer", 25, pct=80.0); snap(st, "hope", 25, pct=40.0)
    w = learning.propose_update(st)["category_weights"]
    assert w["prayer"] > w["hope"]


# ---------- migration & manager wiring
def test_old_database_is_migrated(tmp_path):
    import sqlite3
    db = sqlite3.connect(tmp_path / "old.db")
    db.executescript("CREATE TABLE videos(id INTEGER PRIMARY KEY, source_id INT, start REAL, end REAL, state TEXT);"
                     "CREATE TABLE publications(id INTEGER PRIMARY KEY, video_id INT, platform TEXT, state TEXT, remote_id TEXT, "
                     "scheduled_for REAL, attempts INT DEFAULT 0, error TEXT, updated REAL);"
                     "INSERT INTO publications(video_id,platform,state,remote_id,updated) VALUES(1,'youtube','published','X',123.0);")
    db.commit(); db.close()
    s = Store(tmp_path / "old.db")
    assert s.one("SELECT published_at FROM publications")["published_at"] == 123.0
    assert "config_version" in {r["name"] for r in s.all("PRAGMA table_info(videos)")}


def test_manager_records_config_version_published_at_and_status(env):
    store, mgr, pubs, clock, video = env
    from test_pipeline import add
    src = add(store, video)
    store.enqueue("process_source", {"source_id": src["id"]}); mgr.run_jobs()
    v = store.one("SELECT config_version FROM videos")
    assert v["config_version"] == store.config_version() >= 1
    mgr.tick(); clock.t += 3600 * 3; mgr.tick(); mgr.run_jobs()
    pub = store.one("SELECT published_at FROM publications WHERE state='published'")
    assert pub and pub["published_at"] == clock.t
    a = mgr.status()["analytics"]
    assert a["youtube"]["available"] and not a["tiktok"]["available"] and not a["facebook"]["available"] and not a["instagram"]["available"]
    assert mgr.collect_analytics() == {"stopped": "not_configured"}
