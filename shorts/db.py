"""SQLite persistence: sources, persistent job queue, videos, publications, metrics, versioned config."""
import json
import sqlite3
import threading
import time
from datetime import datetime, timezone

from .config import DEFAULTS

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources(
  id INTEGER PRIMARY KEY, url TEXT UNIQUE NOT NULL, title TEXT, channel TEXT,
  license TEXT, owner TEXT, attribution TEXT, evidence TEXT,
  status TEXT NOT NULL DEFAULT 'pending',   -- pending|approved|rejected
  processed INTEGER NOT NULL DEFAULT 0, error TEXT, created REAL);
CREATE TABLE IF NOT EXISTS jobs(
  id INTEGER PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL, dedupe_key TEXT UNIQUE,
  state TEXT NOT NULL DEFAULT 'queued',     -- queued|running|done|failed
  attempts INTEGER NOT NULL DEFAULT 0, next_run REAL NOT NULL, error TEXT, updated REAL);
CREATE TABLE IF NOT EXISTS videos(
  id INTEGER PRIMARY KEY, source_id INTEGER NOT NULL, start REAL, end REAL, path TEXT, sha256 TEXT,
  text TEXT, hook TEXT, title TEXT, description TEXT, hashtags TEXT, category TEXT, duration REAL,
  state TEXT NOT NULL DEFAULT 'approved',   -- approved|rejected
  qa_notes TEXT, created REAL, UNIQUE(source_id, start, end));
CREATE TABLE IF NOT EXISTS publications(
  id INTEGER PRIMARY KEY, video_id INTEGER NOT NULL, platform TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'scheduled',  -- scheduled|uploading|published|failed|needs_reconnect
  remote_id TEXT, scheduled_for REAL, attempts INTEGER NOT NULL DEFAULT 0, error TEXT, updated REAL,
  UNIQUE(video_id, platform));
CREATE TABLE IF NOT EXISTS metrics(
  id INTEGER PRIMARY KEY, publication_id INTEGER NOT NULL, fetched REAL, views REAL, watch_time REAL,
  retention REAL, likes REAL, comments REAL, shares REAL, followers REAL);
CREATE TABLE IF NOT EXISTS config_versions(
  version INTEGER PRIMARY KEY AUTOINCREMENT, data TEXT NOT NULL, reason TEXT, created REAL);
CREATE TABLE IF NOT EXISTS analytics_snapshots(
  id INTEGER PRIMARY KEY, platform TEXT NOT NULL, publication_id INTEGER NOT NULL, remote_id TEXT,
  video_id INTEGER, source_id INTEGER, clip_start REAL, clip_end REAL,
  video_config_version INTEGER, snapshot_config_version INTEGER,
  age_bucket INTEGER NOT NULL, age_days INTEGER, snapshot_date TEXT NOT NULL, fetched REAL,
  window_start TEXT, window_end TEXT,
  status TEXT NOT NULL,            -- ok|partial|no_data|delayed|error
  views REAL, watch_minutes REAL, avg_view_duration_s REAL, avg_view_pct REAL,
  likes REAL, comments REAL, shares REAL, subs_gained REAL,   -- NULL = not reported (never 0)
  retention_status TEXT NOT NULL DEFAULT 'not_requested',    -- available|unavailable|not_requested
  retention_json TEXT, note TEXT, attempts INTEGER NOT NULL DEFAULT 1,
  UNIQUE(publication_id, age_bucket));
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS accounts(platform TEXT PRIMARY KEY, status TEXT, detail TEXT, updated REAL);
CREATE TABLE IF NOT EXISTS notifications(id INTEGER PRIMARY KEY, created REAL, message TEXT);
"""


def day_start(ts=None):
    t = datetime.fromtimestamp(ts if ts is not None else time.time(), timezone.utc)
    return t.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


class Store:
    def __init__(self, path):
        self.lock = threading.RLock()
        self.db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self._migrate()

    def _migrate(self):
        """Additive, idempotent migrations in one transaction. Never drops or rewrites existing rows except the
        published_at backfill (from the existing 'updated' time, only where it is NULL)."""
        have = lambda t: {r["name"] for r in self.all(f"PRAGMA table_info({t})")}
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                if "config_version" not in have("videos"):
                    self.db.execute("ALTER TABLE videos ADD COLUMN config_version INTEGER")   # NULL = unknown (old rows)
                if "published_at" not in have("publications"):
                    self.db.execute("ALTER TABLE publications ADD COLUMN published_at REAL")
                self.db.execute("UPDATE publications SET published_at=updated WHERE state='published' AND published_at IS NULL")
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                raise

    def config_version(self):
        r = self.one("SELECT MAX(version) v FROM config_versions")
        return (r or {}).get("v") or 0

    # -- helpers
    def q(self, sql, args=()):
        with self.lock:
            return self.db.execute(sql, args)

    def one(self, sql, args=()):
        r = self.q(sql, args).fetchone()
        return dict(r) if r else None

    def all(self, sql, args=()):
        return [dict(r) for r in self.q(sql, args).fetchall()]

    # -- key/value (pause/stop flags etc.)
    def get(self, key, default=None):
        r = self.one("SELECT value FROM kv WHERE key=?", (key,))
        return r["value"] if r else default

    def put(self, key, value):
        self.q("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (key, str(value)))

    # -- versioned config
    def config(self):
        r = self.one("SELECT data FROM config_versions ORDER BY version DESC LIMIT 1")
        cfg = json.loads(json.dumps(DEFAULTS))
        if r:
            cfg.update(json.loads(r["data"]))
        return cfg

    def set_config(self, changes, reason):
        cfg = self.config()
        cfg.update(changes)
        cur = self.q("INSERT INTO config_versions(data,reason,created) VALUES(?,?,?)",
                     (json.dumps(cfg), reason, time.time()))
        return cur.lastrowid

    # -- sources
    def add_source(self, url, **f):
        self.q("INSERT OR IGNORE INTO sources(url,title,channel,license,owner,attribution,evidence,status,created)"
               " VALUES(?,?,?,?,?,?,?,?,?)",
               (url, f.get("title"), f.get("channel"), f.get("license"), f.get("owner"),
                f.get("attribution"), f.get("evidence"), f.get("status", "pending"), time.time()))
        return self.one("SELECT * FROM sources WHERE url=?", (url,))

    # -- persistent queue
    def enqueue(self, kind, payload, dedupe_key=None, run_at=None):
        try:
            self.q("INSERT INTO jobs(kind,payload,dedupe_key,next_run,updated) VALUES(?,?,?,?,?)",
                   (kind, json.dumps(payload), dedupe_key, run_at or time.time(), time.time()))
            return True
        except sqlite3.IntegrityError:
            return False

    def claim(self, now=None):
        now = now if now is not None else time.time()
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                r = self.db.execute("SELECT * FROM jobs WHERE state='queued' AND next_run<=? "
                                    "ORDER BY next_run,id LIMIT 1", (now,)).fetchone()
                if not r:
                    self.db.execute("COMMIT")
                    return None
                self.db.execute("UPDATE jobs SET state='running',attempts=attempts+1,updated=? WHERE id=?",
                                (now, r["id"]))
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                raise
        job = dict(r)
        job["attempts"] += 1
        job["payload"] = json.loads(job["payload"])
        return job

    def complete(self, job_id):
        self.q("UPDATE jobs SET state='done',updated=? WHERE id=?", (time.time(), job_id))

    def fail(self, job, error, max_attempts, now=None):
        now = now if now is not None else time.time()
        if job["attempts"] >= max_attempts:
            self.q("UPDATE jobs SET state='failed',error=?,updated=? WHERE id=?", (str(error)[:500], now, job["id"]))
        else:
            delay = min(3600, 30 * 2 ** job["attempts"])
            self.q("UPDATE jobs SET state='queued',error=?,next_run=?,updated=? WHERE id=?",
                   (str(error)[:500], now + delay, now, job["id"]))

    def recover(self):
        """After a crash/restart: jobs left 'running' go back to the queue."""
        self.q("UPDATE jobs SET state='queued' WHERE state='running'")
        self.q("UPDATE publications SET state='scheduled' WHERE state='uploading' AND remote_id IS NULL")

    def retry_failed(self):
        self.q("UPDATE jobs SET state='queued',attempts=0,next_run=? WHERE state='failed'", (time.time(),))
        self.q("UPDATE publications SET state='scheduled',attempts=0 WHERE state='failed'")

    def notify(self, message):
        self.q("INSERT INTO notifications(created,message) VALUES(?,?)", (time.time(), message))
