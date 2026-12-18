"""Regression tests from the audit of the YouTube Analytics integration against Google's official docs
(developers.google.com/youtube/analytics: channel_reports, metrics, dimensions, data_model)."""
import json
import os
import sqlite3
import stat
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.dirname(__file__))
from old_schema import OLD_SCHEMA  # noqa: E402
from test_analytics import (AHttp, DAY, R, RET_HEADERS, T0, TOTAL_HEADERS, Clock, collector,  # noqa
                            good, seed, snap, st, tokens)
from shorts import cli, learning, smoke_youtube_analytics as smoke
from shorts.analytics import AnalyticsCollector
from shorts.db import Store
from shorts.manager import Manager, Services
from shorts.publishers.base import Tokens
from shorts.youtube_analytics import FIELDS, SCOPE, YouTubeAnalytics, classify_error

day = lambda t: datetime.fromtimestamp(t, timezone.utc).date().isoformat()


# ================= 1. every request matches the documented report definitions =================
def test_totals_query_matches_documented_basic_stats_report(st, tokens):
    clock = Clock(); clock.t = T0 + 8 * DAY
    seed(st, "VID123")
    c, http = collector(st, good, clock)
    c.run()
    q = http.calls[0]
    assert q["ids"] == "channel==MINE"
    assert "dimensions" not in q                                    # Basic stats: Dimensions [None]
    assert q["filters"] == "video==VID123"                           # video filter, single value
    assert q["metrics"].split(",") == ["views", "estimatedMinutesWatched", "averageViewDuration", "averageViewPercentage",
                                       "likes", "comments", "shares", "subscribersGained"]
    assert q["startDate"] == day(T0) and q["endDate"] == day(T0 + 5 * DAY)       # complete days only (today - 3)
    assert datetime.strptime(q["startDate"], "%Y-%m-%d") and datetime.strptime(q["endDate"], "%Y-%m-%d")
    assert not ({"estimatedRevenue", "cpm", "grossRevenue"} & set(q["metrics"].split(",")))   # no monetary (needs other scope)
    assert "liveOrOnDemand" not in q["filters"]                       # cannot combine with averageViewPercentage


def test_retention_query_matches_documented_audience_retention_report(st, tokens):
    clock = Clock(); clock.t = T0 + 8 * DAY
    seed(st, "VID123")
    c, http = collector(st, good, clock)
    c.run()
    q = next(x for x in http.calls if "dimensions" in x)
    assert q["dimensions"] == "elapsedVideoTimeRatio"                # required dimension
    assert q["metrics"] == "audienceWatchRatio,relativeRetentionPerformance"
    assert q["filters"] == "video==VID123;audienceType==ORGANIC"     # video required+single, audienceType optional
    assert ";" in q["filters"] and "," not in q["filters"]            # filters are ';'-separated, a list would be rejected


# ================= 2. retention: unavailable and malformed data =================
def _curve(rows):
    return lambda p: R(js={"columnHeaders": RET_HEADERS, "rows": rows}) if "dimensions" in p else good(p)


@pytest.mark.parametrize("rows", [
    [],                                                              # low traffic withheld
    [[0.5, None, 0.4]],                                              # missing audienceWatchRatio
    [[None, 0.9, 0.4]],                                              # missing ratio
    [[1.5, 0.9, 0.4]],                                               # ratio outside (0, 1]
    [[0.5, -0.2, 0.4]],                                              # negative watch ratio
    [[0.5, 0.9, 1.7]],                                               # relative performance outside [0, 1]
    [[i / 200, 1.0, 0.5] for i in range(1, 150)],                    # more than the documented 100 points
])
def test_unavailable_or_malformed_retention_is_never_stored(st, tokens, rows):
    clock = Clock(); clock.t = T0 + 8 * DAY
    seed(st)
    collector(st, _curve(rows), clock)[0].run()
    r = st.one("SELECT status,retention_status,retention_json FROM analytics_snapshots")
    assert r["status"] == "ok" and r["retention_status"] == "unavailable" and r["retention_json"] is None


def test_watch_ratio_above_one_is_valid_rewatch(st, tokens):          # docs: rewatching can push audienceWatchRatio above 1
    clock = Clock(); clock.t = T0 + 8 * DAY
    seed(st)
    collector(st, _curve([[0.01, 1.0, 0.5], [0.5, 1.2, 0.5], [1.0, 0.4, 0.2]]), clock)[0].run()
    pts = json.loads(st.one("SELECT retention_json j FROM analytics_snapshots")["j"])
    assert [p["audience_watch_ratio"] for p in pts] == [1.0, 1.2, 0.4]


def test_retention_400_not_supported_is_unavailable_not_error(st, tokens):
    clock = Clock(); clock.t = T0 + 8 * DAY
    seed(st)
    h = lambda p: R(400, text="The query is not supported") if "dimensions" in p else good(p)
    assert collector(st, h, clock)[0].run()["ok"] == 1
    assert st.one("SELECT retention_status s FROM analytics_snapshots")["s"] == "unavailable"


def test_zero_and_null_values_are_distinguished(st, tokens):
    clock = Clock(); clock.t = T0 + 8 * DAY
    seed(st)
    h = lambda p: R(js={"columnHeaders": TOTAL_HEADERS, "rows": [[500, 10, 20, 50, 0, 0, 0, None]]}) if "dimensions" not in p else R(js={"columnHeaders": RET_HEADERS})
    collector(st, h, clock)[0].run()
    r = st.one("SELECT likes,comments,shares,subs_gained FROM analytics_snapshots")
    assert (r["likes"], r["comments"], r["shares"], r["subs_gained"]) == (0, 0, 0, None)   # real zeros vs unreported


# ================= 3. OAuth scopes and token refresh =================
def test_connect_requests_analytics_scope_and_stores_granted_scope(tokens):
    from shorts import oauth
    url = oauth.start_url("youtube", "http://localhost/cb")
    assert "yt-analytics.readonly" in url and "access_type=offline" in url
    state = url.split("state=")[1].split("&")[0]
    class H:
        def post(self, *a, **k):
            return R(js={"access_token": "A", "refresh_token": "R", "expires_in": 3600, "scope": f"x {SCOPE}"})
    oauth.finish(state, "c", "http://localhost/cb", http=H())
    assert SCOPE in Tokens("youtube").load()["scope"].split()


def test_expired_token_refreshes_once_and_persists_with_scope_kept(tokens):
    Tokens("youtube").save({"access_token": "old", "refresh_token": "r", "expires_at": 1, "scope": SCOPE})
    http = AHttp(good)
    api = YouTubeAnalytics(http=http)
    assert api.video_totals("V", "2027-01-01", "2027-01-05")["views"] == 500
    assert len(http.token_posts) == 1 and http.token_posts[0]["grant_type"] == "refresh_token"
    t = Tokens("youtube").load()
    assert t["access_token"] == "refreshed" and t["refresh_token"] == "r" and t["scope"] == SCOPE
    api.video_totals("V", "2027-01-01", "2027-01-05")
    assert len(http.token_posts) == 1                              # not refreshed again while valid


def test_revoked_refresh_token_is_auth_error_not_crash(st, tokens):
    Tokens("youtube").save({"access_token": "old", "refresh_token": "r", "expires_at": 1, "scope": SCOPE})
    clock = Clock(); clock.t = T0 + 8 * DAY
    seed(st)
    c, http = collector(st, good, clock)
    http.token_response = R(400, text='{"error":"invalid_grant"}')
    assert c.run()["stopped"] == "auth" and http.calls == []
    assert st.one("SELECT status FROM accounts WHERE platform='youtube_analytics'")["status"] == "needs_reconnect"


def test_401_then_forced_refresh_then_success(tokens):
    state = {"n": 0}
    def h(p):
        state["n"] += 1
        return R(401) if state["n"] == 1 else good(p)
    http = AHttp(h)
    assert YouTubeAnalytics(http=http).video_totals("V", "2027-01-01", "2027-01-05")["views"] == 500
    assert len(http.calls) == 2 and len(http.token_posts) == 1


def test_token_file_is_never_world_readable_and_written_atomically(tokens):
    t = Tokens("youtube")
    t.save({"access_token": "a"})
    assert stat.S_IMODE(t.path.stat().st_mode) == 0o600
    t.save({"access_token": "b"})
    assert stat.S_IMODE(t.path.stat().st_mode) == 0o600 and t.load()["access_token"] == "b"
    assert not list(t.path.parent.glob("*.tmp"))


@pytest.mark.parametrize("code,body,exc", [
    (403, {"error": {"errors": [{"reason": "accessNotConfigured"}]}}, "ApiNotEnabled"),
    (403, {"error": {"status": "PERMISSION_DENIED", "details": [{"reason": "SERVICE_DISABLED"}]}}, "ApiNotEnabled"),
    (403, {"error": {"details": [{"reason": "ACCESS_TOKEN_SCOPE_INSUFFICIENT"}]}}, "AuthError"),
    (403, {"error": {"errors": [{"reason": "insufficientPermissions"}]}}, "AuthError"),
    (403, {"error": {"errors": [{"reason": "quotaExceeded"}]}}, "QuotaError"),
    (429, {"error": {"status": "RESOURCE_EXHAUSTED"}}, "QuotaError"),
    (401, {}, "AuthError"), (400, {}, "AnalyticsUnavailable"), (503, {}, "RuntimeError"), (200, {}, None),
])
def test_error_classification(code, body, exc):
    e = classify_error(R(code, js=body))
    assert (type(e).__name__ if e else None) == exc


def test_api_not_enabled_is_an_operator_alert_not_a_reconnect(st, tokens):
    clock = Clock(); clock.t = T0 + 8 * DAY
    seed(st)
    h = lambda p: R(403, js={"error": {"errors": [{"reason": "accessNotConfigured"}]}})
    assert collector(st, h, clock)[0].run()["stopped"] == "api_not_enabled"
    assert st.one("SELECT status FROM accounts WHERE platform='youtube_analytics'")["status"] == "api_not_enabled"


def test_success_clears_stale_alert(st, tokens):
    clock = Clock(); clock.t = T0 + 8 * DAY
    seed(st)
    c, http = collector(st, lambda p: R(401), clock)
    c.run()
    assert st.one("SELECT 1 x FROM accounts WHERE platform='youtube_analytics'")
    http.handler = good; clock.t += DAY
    c.run()
    assert st.one("SELECT 1 x FROM accounts WHERE platform='youtube_analytics'") is None


# ================= 4. migrations preserve data =================
def _old_db(path):
    db = sqlite3.connect(path)
    db.executescript(OLD_SCHEMA)
    db.execute("INSERT INTO sources(url,title,license,owner,status,created) VALUES('u','T','owned','o','approved',1)")
    db.execute("INSERT INTO videos(source_id,start,end,path,title,state,created) VALUES(1,0,20,'/p.mp4','Title','approved',5)")
    db.execute("INSERT INTO videos(source_id,start,end,path,title,state,created) VALUES(1,30,50,'/q.mp4','Two','rejected',6)")
    db.execute("INSERT INTO publications(video_id,platform,state,remote_id,scheduled_for,updated) VALUES(1,'youtube','published','YT1',100,150.5)")
    db.execute("INSERT INTO publications(video_id,platform,state,scheduled_for,updated) VALUES(1,'tiktok','scheduled',200,160)")
    db.execute("INSERT INTO metrics(publication_id,fetched,views) VALUES(1,9,77)")
    db.execute("INSERT INTO config_versions(data,reason,created) VALUES('{\"daily_target\": 55}','old',1)")
    db.execute("INSERT INTO kv(key,value) VALUES('paused','1')")
    db.execute("INSERT INTO jobs(kind,payload,next_run,state) VALUES('x','{}',1,'queued')")
    db.commit(); db.close()


def test_migration_from_first_release_schema_preserves_every_record(tmp_path):
    _old_db(tmp_path / "v1.db")
    before = {t: sqlite3.connect(tmp_path / "v1.db").execute(f"SELECT * FROM {t}").fetchall()
              for t in ("sources", "videos", "publications", "metrics", "config_versions", "kv", "jobs")}
    s = Store(tmp_path / "v1.db")
    for t, rows in before.items():                                     # old columns identical, rows all present
        n = len(rows[0])
        after = [tuple(r)[:n] for r in sqlite3.connect(tmp_path / "v1.db").execute(f"SELECT * FROM {t}").fetchall()]
        assert after == rows, t
    assert s.one("SELECT config_version FROM videos WHERE id=1")["config_version"] is None      # unknown, not invented
    assert s.one("SELECT published_at FROM publications WHERE id=1")["published_at"] == 150.5   # backfilled for published
    assert s.one("SELECT published_at FROM publications WHERE id=2")["published_at"] is None     # not published: stays NULL
    assert s.config()["daily_target"] == 55 and s.get("paused") == "1"
    assert s.one("SELECT COUNT(*) n FROM analytics_snapshots")["n"] == 0                         # new table created


def test_migration_is_idempotent_and_never_overwrites_published_at(tmp_path):
    _old_db(tmp_path / "v1.db")
    Store(tmp_path / "v1.db")
    s = Store(tmp_path / "v1.db")
    s.q("UPDATE publications SET published_at=999 WHERE id=1")
    s2 = Store(tmp_path / "v1.db")
    assert s2.one("SELECT published_at FROM publications WHERE id=1")["published_at"] == 999
    assert s2.one("SELECT COUNT(*) n FROM videos")["n"] == 2


def test_concurrent_startups_do_not_crash(tmp_path):
    _old_db(tmp_path / "v1.db")
    errors = []
    def open_():
        try:
            Store(tmp_path / "v1.db")
        except Exception as e:  # noqa: BLE001
            errors.append(e)
    ts = [threading.Thread(target=open_) for _ in range(6)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert errors == []


# ================= 5. analytics failures cannot interrupt production or publishing =================
class Boom:
    def video_totals(self, *a):
        raise ValueError("unexpected explosion")
    retention_curve = video_totals


def test_unexpected_client_exception_is_contained_per_video(st, tokens):
    clock = Clock(); clock.t = T0 + 8 * DAY
    seed(st, "A"); seed(st, "B")
    s = AnalyticsCollector(st, Boom(), clock).run()
    assert s["error"] == 2 and s["stopped"] is None
    assert st.one("SELECT COUNT(*) n FROM analytics_snapshots WHERE status='error'")["n"] == 2


def test_time_budget_stops_run_without_losing_work(st, tokens):
    st.set_config({"analytics_max_seconds": 0}, "t")
    clock = Clock(); clock.t = T0 + 8 * DAY
    seed(st)
    c, http = collector(st, good, clock)
    assert c.run()["stopped"] == "time_budget" and http.calls == []
    st.set_config({"analytics_max_seconds": 120}, "t")
    assert c.run()["ok"] == 1


def test_maintenance_isolates_each_step_and_is_not_retried_every_tick(st, monkeypatch):
    calls = []
    class M:
        store = st
        def collect_metrics(self): calls.append("metrics"); raise RuntimeError("data api down")
        def collect_analytics(self): calls.append("analytics"); raise RuntimeError("analytics down")
    monkeypatch.setattr(cli.learning, "propose_update", lambda s: calls.append("learning"))
    cli.maintenance(M())                                              # must not raise
    assert calls == ["metrics", "analytics", "learning"]              # one failure does not skip the rest
    cli.maintenance(M())
    assert calls == ["metrics", "analytics", "learning"]              # stamped even on failure: no 30-second retry storm


def test_production_and_publishing_unaffected_by_broken_analytics(env, tokens):
    store, mgr, pubs, clock, video = env
    from test_pipeline import add
    mgr.svc.youtube_analytics = Boom()
    src = add(store, video)
    store.enqueue("process_source", {"source_id": src["id"]}); mgr.run_jobs()
    mgr.tick(); clock.t += 3 * 3600; mgr.tick(); mgr.run_jobs()
    assert store.all("SELECT 1 FROM videos WHERE state='approved'")
    assert store.all("SELECT 1 FROM publications WHERE state='published'")
    clock.t += 8 * DAY
    cli.maintenance(mgr, every=0)                                      # analytics explode inside maintenance only
    assert store.all("SELECT 1 FROM publications WHERE state='published'")


# ================= 6. learning cannot act on incomplete or misleading data =================
def test_same_evidence_is_never_applied_twice(st):
    snap(st, "prayer", 25, likes=300); snap(st, "hope", 25, likes=10)
    now = 2_000_000_000.0
    first = learning.propose_update(st, now=now)
    assert first and st.config_version() == 1
    for later in (now + 1, now + 30 * 86400):                          # even after the cooldown: no NEW videos
        assert learning.propose_update(st, now=later) == {}
    assert st.config_version() == 1
    assert any("new videos" in r for r in json.loads(st.get("learning_last_check"))["reasons"])


def test_new_evidence_and_cooldown_both_required_for_next_update(st):
    snap(st, "prayer", 25, likes=300); snap(st, "hope", 25, likes=10)
    now = 2_000_000_000.0
    learning.propose_update(st, now=now)
    snap(st, "prayer", 25, likes=300); snap(st, "hope", 25, likes=10)   # 50 new videos
    assert learning.propose_update(st, now=now + 2 * 86400) == {}       # inside cooldown
    assert any("cooldown" in r for r in json.loads(st.get("learning_last_check"))["reasons"])
    assert learning.propose_update(st, now=now + 8 * 86400)             # cooldown passed + new data -> allowed
    assert st.config_version() == 2


def test_survivorship_bias_missing_and_low_view_videos_count_against_coverage(st):
    snap(st, "prayer", 25, likes=300); snap(st, "hope", 25, likes=10)
    snap(st, "prayer", 12, status="no_data", views=None)                # videos with no reported data
    snap(st, "prayer", 12, views=3)                                     # videos nobody watched
    ev = learning.evaluate(st)
    assert ev["report"]["category"]["prayer"]["coverage"] < 0.7
    assert not ev["ready"] and any("prayer data coverage" in r for r in ev["reasons"])


def test_errored_snapshots_also_count_as_missing(st):
    snap(st, "prayer", 25, likes=300); snap(st, "hope", 25, likes=10)
    snap(st, "hope", 20, status="error", views=None)
    assert any("hope data coverage" in r for r in learning.evaluate(st)["reasons"])


def test_only_the_learning_age_bucket_is_compared(st):
    snap(st, "prayer", 25, bucket=14, likes=300); snap(st, "hope", 25, bucket=14, likes=10)
    snap(st, "prayer", 25, bucket=30, likes=300); snap(st, "hope", 25, bucket=30, likes=10)
    assert learning.evaluate(st)["usable_videos"] == 0                  # no mixing of 14/30-day rates with 7-day rates


def test_late_snapshots_are_not_comparable(st):
    snap(st, "prayer", 25, likes=300, age_days=13); snap(st, "hope", 25, likes=10, age_days=13)   # bucket 7 taken at day 13
    assert learning.evaluate(st)["usable_videos"] == 0
    snap(st, "grace", 25, age_days=9)                                   # within 3 days of slack: fine
    assert learning.evaluate(st)["usable_videos"] == 25


def test_learning_blocked_when_analytics_account_unhealthy_data_is_all_missing(st):
    snap(st, "prayer", 40, status="no_data", views=None); snap(st, "hope", 40, status="no_data", views=None)
    ev = learning.evaluate(st)
    assert not ev["ready"] and ev["usable_videos"] == 0 and st.config_version() == 0


def test_dashboard_and_config_not_changed_by_failed_gates(st):
    snap(st, "prayer", 25, likes=300, sources=1); snap(st, "hope", 25, likes=10)
    v = st.config_version()
    assert learning.propose_update(st) == {} and st.config_version() == v


# ================= 7. read-only live smoke test =================
class FakeSession:
    """Plays a canned Google; records everything; knows the token endpoint."""
    def __init__(self, analytics=good, channel_id="UCme", video_channel="UCme", pub="2026-11-01T10:00:00Z"):
        self.sent, self.channel_id, self.video_channel, self.pub, self.analytics = [], channel_id, video_channel, pub, analytics

    def get(self, url, params=None, headers=None, timeout=None):
        self.sent.append(("GET", url, params, headers))
        if url.endswith("/channels"):
            return R(js={"items": [{"id": self.channel_id, "snippet": {"title": "My Channel"},
                                    "contentDetails": {"relatedPlaylists": {"uploads": "UUme"}}}]})
        if url.endswith("/playlistItems"):
            return R(js={"items": [{"contentDetails": {"videoId": "V9"}}, {"contentDetails": {"videoId": "V1"}}]})
        if url.endswith("/videos"):
            return R(js={"items": [{"snippet": {"channelId": self.video_channel, "title": "Old sermon clip",
                                                "publishedAt": self.pub}, "statistics": {"viewCount": "812"}}]})
        if "youtubeanalytics" in url:
            return self.analytics(params)
        raise AssertionError(url)

    def post(self, url, **kw):
        self.sent.append(("POST", url, None, None))
        return R(js={"access_token": "NEWTOKEN-SECRET-123456", "expires_in": 3600})


def _tok(scope=f"a {SCOPE}", expires=None, refresh="REFRESH-SECRET-123456"):
    Tokens("youtube").save({"access_token": "ACCESS-SECRET-123456", "refresh_token": refresh, "scope": scope,
                            "expires_at": expires or time.time() + 3600})


NOW = datetime(2026, 12, 18, tzinfo=timezone.utc)


def test_smoke_passes_and_sends_only_gets(tokens):
    _tok()
    fs = FakeSession()
    res = smoke.run_smoke(smoke.GuardedHttp(fs), smoke.ReadOnlyTokens(Tokens("youtube")), now=NOW)
    assert res["verdict"] == "PASS" and res["problems"] == []
    assert {m for m, *_ in fs.sent} == {"GET"}                          # token valid -> not even a refresh POST
    totals = next(s for s in fs.sent if s[2] and s[2].get("metrics", "").startswith("views"))
    assert totals[2]["filters"] == "video==V1" and totals[2]["endDate"] == "2026-12-15"      # oldest of latest 5; today-3


def test_smoke_is_physically_unable_to_write(tokens):
    g = smoke.GuardedHttp(FakeSession())
    for call in (lambda: g.post("https://www.googleapis.com/upload/youtube/v3/videos"),
                 lambda: g.post("https://www.googleapis.com/youtube/v3/videos"),
                 lambda: g.put("https://x"), lambda: g.delete("https://x"), lambda: g.patch("https://x")):
        with pytest.raises(PermissionError):
            call()
    g.post(smoke.TOKEN_ENDPOINT, data={})                               # only the OAuth refresh may POST


def test_smoke_never_modifies_token_file_or_leaks_secrets(tokens, tmp_path, capsys):
    _tok(expires=1)                                                     # expired -> forces a refresh
    path = Tokens("youtube").path
    before = path.read_bytes()
    http = smoke.GuardedHttp(FakeSession())
    res = smoke.run_smoke(http, smoke.ReadOnlyTokens(Tokens("youtube")), now=NOW)
    assert path.read_bytes() == before                                  # refreshed token stayed in memory
    blob = json.dumps({"s": res["steps"], "h": http.log})
    for secret in ("ACCESS-SECRET", "REFRESH-SECRET", "NEWTOKEN-SECRET"):
        assert secret not in blob
    assert all("Authorization" not in json.dumps(e) for e in http.log)


def test_smoke_main_writes_scrubbed_transcript(tokens, tmp_path, capsys):
    _tok()
    rc = smoke.main(["--out", str(tmp_path / "o")], http=smoke.GuardedHttp(FakeSession()), now=NOW)
    out = capsys.readouterr().out
    assert rc == 0 and "VERDICT: PASS" in out and "ACCESS-SECRET" not in out and "REFRESH-SECRET" not in out
    f = next((tmp_path / "o").glob("*.json"))
    assert "ACCESS-SECRET" not in f.read_text() and '"http_transcript"' in f.read_text()


@pytest.mark.parametrize("analytics,kind", [
    (lambda p: R(403, js={"error": {"errors": [{"reason": "accessNotConfigured"}]}}), "api_not_enabled"),
    (lambda p: R(403, js={"error": {"errors": [{"reason": "insufficientPermissions"}]}}), "auth"),
    (lambda p: R(429, js={"error": {"status": "RESOURCE_EXHAUSTED"}}), "quota"),
])
def test_smoke_reports_permission_and_quota_problems(tokens, analytics, kind):
    _tok()
    res = smoke.run_smoke(smoke.GuardedHttp(FakeSession(analytics=analytics)), smoke.ReadOnlyTokens(Tokens("youtube")), now=NOW)
    assert res["verdict"] == "FAIL" and kind in [p[0] for p in res["problems"]]


def test_smoke_reports_missing_scope_before_calling_analytics(tokens):
    _tok(scope="https://www.googleapis.com/auth/youtube.upload")
    res = smoke.run_smoke(smoke.GuardedHttp(FakeSession()), smoke.ReadOnlyTokens(Tokens("youtube")), now=NOW)
    assert "auth" in [p[0] for p in res["problems"]] and res["verdict"] == "FAIL"


def test_smoke_reports_not_connected(tmp_path, monkeypatch):
    monkeypatch.setenv("SHORTS_TOKEN_DIR", str(tmp_path / "empty"))
    fs = FakeSession()
    res = smoke.run_smoke(smoke.GuardedHttp(fs), smoke.ReadOnlyTokens(Tokens("youtube")), now=NOW)
    assert res["problems"][0][0] == "not_connected" and res["verdict"] == "FAIL" and fs.sent == []


def test_smoke_reports_too_new_and_other_channel(tokens):
    _tok()
    new = smoke.run_smoke(smoke.GuardedHttp(FakeSession(pub="2026-12-17T10:00:00Z")), smoke.ReadOnlyTokens(Tokens("youtube")), now=NOW)
    assert new["verdict"] == "INCONCLUSIVE" and new["problems"][0][0] == "too_new"
    other = smoke.run_smoke(smoke.GuardedHttp(FakeSession(video_channel="UCother")), smoke.ReadOnlyTokens(Tokens("youtube")), now=NOW)
    assert "different channel" in " ".join(p[1] for p in other["problems"])


def test_smoke_no_rows_is_no_data_not_pass(tokens):
    _tok()
    empty = lambda p: R(js={"columnHeaders": TOTAL_HEADERS})
    res = smoke.run_smoke(smoke.GuardedHttp(FakeSession(analytics=empty)), smoke.ReadOnlyTokens(Tokens("youtube")), now=NOW)
    assert res["verdict"] != "PASS" and "no_data" in [p[0] for p in res["problems"]]
