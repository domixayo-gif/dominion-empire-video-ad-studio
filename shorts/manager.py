"""Production manager: daily target, job handlers, scheduling, quota-aware publishing, crash recovery."""
import json
import os
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path

from . import discovery, qa, render, rights, segmenter, transcribe
from .config import data_dir
from .db import day_start
from .analytics import PLATFORM_ANALYTICS, AnalyticsCollector, snapshot_summary
from .publishers.base import AuthError, QuotaError


@dataclass
class Services:
    publishers: dict = field(default_factory=dict)
    fetch_media: callable = discovery.fetch_media
    transcribe: callable = transcribe.transcribe
    discover: callable = discovery.run_discovery
    render_clip: callable = render.render_clip
    notify_webhook: callable = None
    youtube_analytics: object = None   # YouTubeAnalytics client; None disables snapshots
    now: callable = time.time


class Manager:
    def __init__(self, store, services, out_dir=None):
        self.store, self.svc = store, services
        self.out_dir = Path(out_dir or data_dir() / "videos")
        self.out_dir.mkdir(parents=True, exist_ok=True)

    # ---------- control flags
    def paused(self):
        return self.store.get("paused") == "1" or self.store.get("stopped") == "1"

    # ---------- production counters
    def produced_today(self, now=None):
        return self.store.one("SELECT COUNT(*) n FROM videos WHERE state='approved' AND created>=?",
                              (day_start(now or self.svc.now()),))["n"]

    # ---------- planning tick
    def tick(self):
        if self.paused():
            return
        cfg, now = self.store.config(), self.svc.now()
        pending_jobs = self.store.one("SELECT COUNT(*) n FROM jobs WHERE kind='process_source' AND state IN ('queued','running')")["n"]
        if self.produced_today(now) < cfg["daily_target"]:
            todo = self.store.all("SELECT * FROM sources WHERE status='approved' AND processed=0")
            for s in todo:
                ok, why = rights.check_source(s, cfg)
                if ok:
                    self.store.enqueue("process_source", {"source_id": s["id"]}, dedupe_key=f"src:{s['id']}")
                else:
                    self.store.q("UPDATE sources SET error=? WHERE id=?", (why, s["id"]))
            if not todo and not pending_jobs:
                self.store.enqueue("discover", {}, dedupe_key=f"discover:{int(now // 3600)}")
        self._schedule(cfg, now)
        self._enqueue_due(cfg, now)

    def _slot_spacing(self, cfg, platform):
        a, b = cfg["active_hours"]
        per_day = max(1, min(cfg["daily_target"], cfg["platform_daily_cap"].get(platform, cfg["daily_target"])))
        return (b - a) * 3600 / per_day

    def _next_slot(self, cfg, platform, now):
        a, b = cfg["active_hours"]
        last = self.store.one("SELECT MAX(scheduled_for) m FROM publications WHERE platform=?", (platform,))["m"]
        t = max(now, (last or 0) + self._slot_spacing(cfg, platform))
        d0 = day_start(t)
        if t < d0 + a * 3600:
            t = d0 + a * 3600
        elif t >= d0 + b * 3600:
            t = d0 + 86400 + a * 3600
        return t

    def connected_platforms(self, cfg):
        return [p for p in cfg["platforms"] if p in self.svc.publishers and self.svc.publishers[p].connected()]

    def _schedule(self, cfg, now):
        plats = self.connected_platforms(cfg)
        for v in self.store.all("SELECT id FROM videos WHERE state='approved' ORDER BY id"):
            for p in plats:
                if not self.store.one("SELECT 1 FROM publications WHERE video_id=? AND platform=?", (v["id"], p)):
                    self.store.q("INSERT OR IGNORE INTO publications(video_id,platform,scheduled_for,updated) VALUES(?,?,?,?)",
                                 (v["id"], p, self._next_slot(cfg, p, now), now))

    def _enqueue_due(self, cfg, now):
        for pub in self.store.all("SELECT * FROM publications WHERE state='scheduled' AND scheduled_for<=?", (now,)):
            self.store.enqueue("publish", {"publication_id": pub["id"]}, dedupe_key=f"pub:{pub['id']}:{pub['attempts']}")

    # ---------- worker
    def run_jobs(self, limit=50):
        cfg = self.store.config()
        done = 0
        while done < limit and not self.paused():
            job = self.store.claim(self.svc.now())
            if not job:
                break
            try:
                getattr(self, "_job_" + job["kind"])(job["payload"], cfg)
                self.store.complete(job["id"])
            except Exception as e:  # noqa: BLE001 - every failure is recorded and retried with backoff
                traceback.print_exc()
                self.store.fail(job, f"{type(e).__name__}: {e}", cfg["max_attempts"], self.svc.now())
            done += 1
        return done

    # ---------- handlers
    def _job_discover(self, payload, cfg):
        self.svc.discover(self.store, cfg)

    def _job_process_source(self, payload, cfg):
        src = self.store.one("SELECT * FROM sources WHERE id=?", (payload["source_id"],))
        ok, why = rights.check_source(src, cfg)
        if not ok:  # re-check at execution time: rights may have been revoked since scheduling
            self.store.q("UPDATE sources SET error=? WHERE id=?", (why, src["id"]))
            return
        media = self.svc.fetch_media(src, self.out_dir / "sources")
        tr = self.svc.transcribe(media)
        clips = segmenter.pick_segments(tr, cfg)
        attribution = rights.attribution_line(src)
        remaining = cfg["daily_target"] - self.produced_today(self.svc.now())
        made = 0
        for c in clips:
            if made >= max(0, remaining):
                break
            if self.store.one("SELECT 1 FROM videos WHERE source_id=? AND start=? AND end=?", (src["id"], c["start"], c["end"])):
                continue
            meta = segmenter.build_metadata(c, src, attribution)
            path = self.out_dir / f"s{src['id']}_{int(c['start'])}_{int(c['end'])}.mp4"
            self.svc.render_clip(media, c["start"], c["end"], tr, meta["hook"], path, self.out_dir / "work")
            ok, notes, digest, dur = qa.check_video(path, c["text"], cfg, self.store)
            state = "approved" if ok else "rejected"
            self.store.q("INSERT OR IGNORE INTO videos(source_id,start,end,path,sha256,text,hook,title,description,hashtags,"
                         "category,duration,state,qa_notes,created,config_version) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (src["id"], c["start"], c["end"], str(path), digest, c["text"], meta["hook"], meta["title"],
                          meta["description"], meta["hashtags"], meta["category"], dur, state, "; ".join(notes), self.svc.now(), self.store.config_version()))
            made += ok
        self.store.q("UPDATE sources SET processed=1, error=NULL WHERE id=?", (src["id"],))

    def _published_today(self, platform, now):
        return self.store.one("SELECT COUNT(*) n FROM publications WHERE platform=? AND state IN ('published','uploading') "
                              "AND updated>=?", (platform, day_start(now)))["n"]

    def _job_publish(self, payload, cfg):
        now = self.svc.now()
        pub = self.store.one("SELECT * FROM publications WHERE id=?", (payload["publication_id"],))
        if pub["state"] not in ("scheduled",) or pub["remote_id"]:
            return  # already handled: duplicate prevention
        plat = pub["platform"]
        if self._published_today(plat, now) >= cfg["platform_daily_cap"].get(plat, 10 ** 6):
            nxt = day_start(now) + 86400 + cfg["active_hours"][0] * 3600
            self.store.q("UPDATE publications SET scheduled_for=?,updated=updated WHERE id=?", (nxt, pub["id"]))
            return  # over today's cap: queued for tomorrow, not forced
        video = self.store.one("SELECT * FROM videos WHERE id=?", (pub["video_id"],))
        self.store.q("UPDATE publications SET state='uploading',attempts=attempts+1,updated=? WHERE id=?", (now, pub["id"]))
        try:
            remote = self.svc.publishers[plat].publish(video, cfg)
        except AuthError as e:
            self.store.q("UPDATE publications SET state='needs_reconnect',error=?,updated=? WHERE id=?", (str(e), now, pub["id"]))
            self.store.q("INSERT INTO accounts(platform,status,detail,updated) VALUES(?,?,?,?) "
                         "ON CONFLICT(platform) DO UPDATE SET status=excluded.status,detail=excluded.detail,updated=excluded.updated",
                         (plat, "needs_reconnect", str(e), now))
            self._alert(f"{plat} account needs reconnection: {e}")
            return
        except QuotaError as e:
            nxt = day_start(now) + 86400 + cfg["active_hours"][0] * 3600
            self.store.q("UPDATE publications SET state='scheduled',scheduled_for=?,error=?,updated=? WHERE id=?",
                         (nxt, str(e), now, pub["id"]))
            return
        except Exception as e:  # noqa: BLE001
            fresh = self.store.one("SELECT attempts FROM publications WHERE id=?", (pub["id"],))
            st = "failed" if fresh["attempts"] >= cfg["max_attempts"] else "scheduled"
            delay = min(3600, 30 * 2 ** fresh["attempts"])
            self.store.q("UPDATE publications SET state=?,error=?,scheduled_for=?,updated=? WHERE id=?",
                         (st, f"{type(e).__name__}: {e}"[:400], now + delay, now, pub["id"]))
            return
        self.store.q("UPDATE publications SET state='published',remote_id=?,error=NULL,updated=?,published_at=? WHERE id=?",
                     (str(remote), now, now, pub["id"]))

    def _alert(self, msg):
        self.store.notify(msg)
        if self.svc.notify_webhook:
            try:
                self.svc.notify_webhook(msg)
            except Exception:  # noqa: BLE001
                pass

    def collect_metrics(self):
        for pub in self.store.all("SELECT * FROM publications WHERE state='published'"):
            try:
                m = self.svc.publishers[pub["platform"]].fetch_metrics(pub["remote_id"])
            except Exception:  # noqa: BLE001
                continue
            if m:
                self.store.q("INSERT INTO metrics(publication_id,fetched,views,watch_time,retention,likes,comments,shares,followers)"
                             " VALUES(?,?,?,?,?,?,?,?,?)", (pub["id"], self.svc.now(), m.get("views"), m.get("watch_time"),
                             m.get("retention"), m.get("likes"), m.get("comments"), m.get("shares"), m.get("followers")))

    def collect_analytics(self):
        if not self.svc.youtube_analytics:
            return {"stopped": "not_configured"}
        return AnalyticsCollector(self.store, self.svc.youtube_analytics, self.svc.now, self.svc.notify_webhook).run()

    # ---------- status for dashboard
    def status(self):
        s, now = self.store, self.svc.now()
        cfg = s.config()
        c = lambda sql, a=(): s.one(sql, a)["n"]
        d0 = day_start(now)
        return {
            "paused": self.paused(), "stopped": s.get("stopped") == "1", "target": cfg["daily_target"],
            "sources_discovered": c("SELECT COUNT(*) n FROM sources"),
            "sources_pending_approval": c("SELECT COUNT(*) n FROM sources WHERE status='pending'"),
            "generated_today": c("SELECT COUNT(*) n FROM videos WHERE created>=?", (d0,)),
            "approved_today": self.produced_today(now),
            "rejected_today": c("SELECT COUNT(*) n FROM videos WHERE state='rejected' AND created>=?", (d0,)),
            "published_today": c("SELECT COUNT(*) n FROM publications WHERE state='published' AND updated>=?", (d0,)),
            "queue_waiting": c("SELECT COUNT(*) n FROM jobs WHERE state='queued'") +
                             c("SELECT COUNT(*) n FROM publications WHERE state='scheduled'"),
            "failed_jobs": c("SELECT COUNT(*) n FROM jobs WHERE state='failed'") +
                           c("SELECT COUNT(*) n FROM publications WHERE state='failed'"),
            "analytics": {**PLATFORM_ANALYTICS, "youtube_status": snapshot_summary(s)},
            "platforms": {p: {"connected": p in self.svc.publishers and self.svc.publishers[p].connected(),
                              **{st: c("SELECT COUNT(*) n FROM publications WHERE platform=? AND state=?", (p, st))
                                 for st in ("scheduled", "uploading", "published", "failed", "needs_reconnect")}}
                          for p in cfg["platforms"]},
        }

    def health(self):
        import shutil
        du = shutil.disk_usage(self.out_dir)
        try:
            load = os.getloadavg()[0]
        except OSError:
            load = None
        return {"db_ok": bool(self.store.one("SELECT 1 x")), "disk_free_gb": round(du.free / 1e9, 1),
                "load_1m": load, "last_tick_age_s": round(self.svc.now() - float(self.store.get("last_tick", 0)), 1)}
