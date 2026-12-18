import time

from shorts import qa, rights, segmenter
from shorts.config import DEFAULTS
from shorts.manager import Manager
from conftest import TRANSCRIPT

CFG = dict(DEFAULTS)


def add(store, video, **kw):
    f = dict(license="owned", owner="Test Church", evidence="signed permission 2026-01-01", status="approved", title="Sermon")
    f.update(kw)
    return store.add_source(str(video), **f)


# ---- rights
def test_rights_gate():
    ok = lambda **k: rights.check_source({"license": "owned", "owner": "x", "evidence": "e", "status": "approved", **k}, CFG)[0]
    assert ok()
    assert not ok(status="pending")
    assert not ok(license="cc-by-nc")
    assert not ok(license="")
    assert not ok(owner=None)
    assert not ok(evidence=None)
    assert not rights.check_source({"license": "cc-by", "owner": "x", "status": "approved"}, CFG)[0]  # no attribution
    assert rights.license_from_url("https://creativecommons.org/licenses/by-nc/4.0/").startswith("unusable")
    assert rights.license_from_url("https://creativecommons.org/licenses/by/4.0/") == "cc-by"


# ---- segmenter
def test_segmenter_clean_boundaries():
    clips = segmenter.pick_segments(TRANSCRIPT, CFG)
    assert clips
    for c in clips:
        assert 15 <= c["duration"] <= 60
        assert c["text"].rstrip().endswith((".", "?", "!"))
        assert not c["text"].lower().startswith(segmenter.BAD_STARTS)
    spans = sorted((c["start"], c["end"]) for c in clips)
    assert all(a[1] <= b[0] for a, b in zip(spans, spans[1:]))  # no overlap
    assert not any("because of that we keep going" in c["text"] for c in clips)  # context-destroying fragment


def test_metadata_uses_only_speaker_words():
    c = [x for x in segmenter.pick_segments(TRANSCRIPT, CFG) if "Isaiah" in x["text"]][0]
    m = segmenter.build_metadata(c, {}, "Source: X")
    assert "Isaiah 41:10" in m["description"]
    assert m["hook"] in c["text"].replace("  ", " ") or c["text"].startswith(m["hook"].rstrip("…"))
    assert "Source: X" in m["description"]


# ---- end to end render + QA with real ffmpeg
def test_process_source_renders_valid_shorts(env):
    store, mgr, pubs, clock, video = env
    src = add(store, video)
    store.enqueue("process_source", {"source_id": src["id"]})
    mgr.run_jobs()
    vids = store.all("SELECT * FROM videos")
    assert vids and all(v["state"] == "approved" for v in vids), [v["qa_notes"] for v in vids]
    info = qa.probe(vids[0]["path"])
    v = next(s for s in info["streams"] if s["codec_type"] == "video")
    assert (v["width"], v["height"]) == (1080, 1920)
    assert 15 <= float(info["format"]["duration"]) <= 61
    assert any(s["codec_type"] == "audio" for s in info["streams"])


def test_unapproved_source_never_processed(env):
    store, mgr, pubs, clock, video = env
    src = add(store, video, status="pending")
    store.enqueue("process_source", {"source_id": src["id"]})
    mgr.run_jobs()
    assert store.all("SELECT * FROM videos") == []
    assert "needs approval" in store.one("SELECT error FROM sources")["error"]


def test_near_duplicate_content_rejected(env):
    store, mgr, pubs, clock, video = env
    a = add(store, video)
    store.enqueue("process_source", {"source_id": a["id"]}); mgr.run_jobs()
    n = len(store.all("SELECT * FROM videos WHERE state='approved'"))
    b = store.add_source("second-copy", license="owned", owner="T", evidence="e", status="approved")
    mgr.svc.fetch_media = lambda s, d: video
    store.enqueue("process_source", {"source_id": b["id"]}); mgr.run_jobs()
    assert len(store.all("SELECT * FROM videos WHERE state='approved'")) == n
    assert any("duplicate" in (v["qa_notes"] or "") for v in store.all("SELECT * FROM videos WHERE state='rejected'"))


# ---- queue persistence / recovery
def test_restart_recovers_running_jobs_and_no_duplicate_enqueue(env):
    store, mgr, *_ = env
    assert store.enqueue("discover", {}, dedupe_key="k")
    assert not store.enqueue("discover", {}, dedupe_key="k")
    job = store.claim()
    assert job and store.one("SELECT state FROM jobs")["state"] == "running"
    store.recover()  # simulated restart
    assert store.one("SELECT state FROM jobs")["state"] == "queued"


def test_backoff_then_failed_then_retry(env):
    store, *_ = env
    store.enqueue("x", {})
    for i in range(1, 4):
        j = store.claim(time.time() + 10 ** 6)
        store.fail(j, "boom", 3, now=1000.0)
    assert store.one("SELECT state FROM jobs")["state"] == "failed"
    store.retry_failed()
    assert store.one("SELECT state,attempts FROM jobs") == {"state": "queued", "attempts": 0}


# ---- scheduling / publishing
def seed_videos(store, n):
    s = store.add_source("u", license="owned", owner="o", evidence="e", status="approved")
    for i in range(n):
        store.q("INSERT INTO videos(source_id,start,end,path,hook,title,description,hashtags,state,created) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (s["id"], i, i + 20, "/x.mp4", f"h{i}", f"t{i}", "d", "#a", "approved", 1_800_000_000.0 + 10 * 3600))


def test_quota_queues_overflow_and_never_double_posts(env):
    store, mgr, pubs, clock, _ = env
    store.set_config({"platform_daily_cap": {"youtube": 3, "facebook": 3, "instagram": 3, "tiktok": 3}, "daily_target": 10}, "t")
    seed_videos(store, 8)
    for day in range(3):
        for hour in range(0, 24, 2):
            clock.t = 1_800_000_000.0 + day * 86400 + hour * 3600
            mgr.tick(); mgr.run_jobs()
    st = store.all("SELECT state,COUNT(*) n FROM publications WHERE platform='youtube' GROUP BY state")
    assert {r["state"]: r["n"] for r in st} == {"published": 8}   # all delivered eventually, over days
    assert sorted(pubs["youtube"].calls) == sorted(set(pubs["youtube"].calls))  # no duplicates
    per_day = {}
    for p in store.all("SELECT updated FROM publications WHERE platform='youtube'"):
        per_day[int(p["updated"] // 86400)] = per_day.get(int(p["updated"] // 86400), 0) + 1
    assert max(per_day.values()) <= 3                                   # cap never exceeded
    n = len(pubs["youtube"].calls)
    mgr.tick(); mgr.run_jobs()
    assert len(pubs["youtube"].calls) == n                              # rerun posts nothing new


def test_auth_failure_flags_reconnect_and_notifies(env):
    from shorts.publishers.base import AuthError
    store, mgr, pubs, clock, _ = env
    pubs["tiktok"].fail = AuthError("token revoked")
    seed_videos(store, 1)
    mgr.tick(); clock.t += 4 * 86400 // 4; mgr.tick(); mgr.run_jobs()
    assert store.one("SELECT state FROM publications WHERE platform='tiktok'")["state"] == "needs_reconnect"
    assert "tiktok" in store.one("SELECT message FROM notifications")["message"]
    assert store.one("SELECT status FROM accounts WHERE platform='tiktok'")["status"] == "needs_reconnect"


def test_pause_and_stop_halt_processing(env):
    store, mgr, pubs, clock, _ = env
    seed_videos(store, 2)
    store.put("paused", 1)
    mgr.tick(); mgr.run_jobs()
    assert store.all("SELECT * FROM publications") == []
    store.put("paused", 0)
    mgr.tick()
    assert store.all("SELECT * FROM publications")


def test_unconnected_platform_is_skipped(env):
    store, mgr, pubs, clock, _ = env
    pubs["instagram"]._conn = False
    seed_videos(store, 1)
    mgr.tick()
    assert {p["platform"] for p in store.all("SELECT platform FROM publications")} == {"youtube", "facebook", "tiktok"}
