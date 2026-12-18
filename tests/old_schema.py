"""Verbatim DB schema shipped in the first release (commit 79a1912, before analytics). Used to test migrations."""
OLD_SCHEMA = """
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
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS accounts(platform TEXT PRIMARY KEY, status TEXT, detail TEXT, updated REAL);
CREATE TABLE IF NOT EXISTS notifications(id INTEGER PRIMARY KEY, created REAL, message TEXT);
"""
