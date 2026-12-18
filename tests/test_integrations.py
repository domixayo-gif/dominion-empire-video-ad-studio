import json
import threading
import urllib.request

import pytest

from shorts import learning, oauth
from shorts.config import DEFAULTS
from shorts.dashboard import make_server
from shorts.publishers.base import AuthError, QuotaError, Tokens
from shorts.publishers.meta import Facebook, Instagram
from shorts.publishers.tiktok import TikTok
from shorts.publishers.youtube import YouTube


class Resp:
    def __init__(self, code=200, js=None, headers=None, text=""):
        self.status_code, self._js, self.headers, self.text = code, js or {}, headers or {}, text or json.dumps(js or {})

    def json(self):
        return self._js

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeHttp:
    def __init__(self, routes):
        self.routes, self.log = routes, []

    def _do(self, method, url, **kw):
        self.log.append((method, url, kw))
        for (m, frag), r in self.routes.items():
            if m == method and frag in url:
                return r() if callable(r) else r
        raise AssertionError(f"unexpected {method} {url}")

    post = lambda self, url, **kw: self._do("POST", url, **kw)
    get = lambda self, url, **kw: self._do("GET", url, **kw)
    put = lambda self, url, **kw: self._do("PUT", url, **kw)


@pytest.fixture
def tokdir(tmp_path, monkeypatch):
    monkeypatch.setenv("SHORTS_TOKEN_DIR", str(tmp_path / "tok"))
    for k in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "TIKTOK_CLIENT_KEY", "TIKTOK_CLIENT_SECRET", "META_APP_ID", "META_APP_SECRET"):
        monkeypatch.setenv(k, "x")
    return tmp_path


@pytest.fixture
def clip(tmp_path):
    p = tmp_path / "v.mp4"
    p.write_bytes(b"0" * 2048)
    return {"id": 1, "path": str(p), "title": "A title", "description": "desc", "hashtags": "#faith"}


def test_youtube_upload_and_private_by_default(tokdir, clip):
    import time
    Tokens("youtube").save({"access_token": "a", "refresh_token": "r", "expires_at": time.time() + 999})
    h = FakeHttp({("POST", "upload/youtube"): Resp(headers={"Location": "https://up/1"}), ("PUT", "https://up/1"): Resp(js={"id": "YT1"})})
    assert YouTube(http=h).publish(clip, DEFAULTS) == "YT1"
    body = h.log[0][2]["json"]
    assert body["status"]["privacyStatus"] == "private" and "#Shorts" in body["snippet"]["title"]


def test_youtube_refreshes_expired_token_and_reports_revoked(tokdir, clip):
    Tokens("youtube").save({"access_token": "old", "refresh_token": "r", "expires_at": 1})
    h = FakeHttp({("POST", "oauth2.googleapis.com"): Resp(js={"access_token": "new", "expires_in": 3600}),
                  ("POST", "upload/youtube"): Resp(headers={"Location": "https://up/1"}), ("PUT", "up/1"): Resp(js={"id": "Y"})})
    YouTube(http=h).publish(clip, DEFAULTS)
    assert Tokens("youtube").load()["access_token"] == "new"
    Tokens("youtube").save({"access_token": "old", "refresh_token": "r", "expires_at": 1})
    bad = FakeHttp({("POST", "oauth2.googleapis.com"): Resp(400, text="invalid_grant")})
    with pytest.raises(AuthError):
        YouTube(http=bad).publish(clip, DEFAULTS)


def test_youtube_quota(tokdir, clip):
    import time
    Tokens("youtube").save({"access_token": "a", "expires_at": time.time() + 999})
    h = FakeHttp({("POST", "upload/youtube"): Resp(403, text="quotaExceeded")})
    with pytest.raises(QuotaError):
        YouTube(http=h).publish(clip, DEFAULTS)


def test_tiktok_flow(tokdir, clip):
    import time
    Tokens("tiktok").save({"access_token": "a", "expires_at": time.time() + 999})
    h = FakeHttp({("POST", "video/init"): Resp(js={"data": {"upload_url": "https://tt/up", "publish_id": "P9"}, "error": {"code": "ok"}}),
                  ("PUT", "tt/up"): Resp()})
    assert TikTok(http=h).publish(clip, DEFAULTS) == "P9"
    assert h.log[0][2]["json"]["post_info"]["privacy_level"] == "SELF_ONLY"
    h2 = FakeHttp({("POST", "video/init"): Resp(js={"error": {"code": "access_token_invalid"}})})
    with pytest.raises(AuthError):
        TikTok(http=h2).publish(clip, DEFAULTS)


def test_meta_reels_flows(tokdir, clip):
    Tokens("facebook").save({"access_token": "pt", "page_id": "PG"})
    Tokens("instagram").save({"access_token": "pt", "ig_user_id": "IG"})
    fb = FakeHttp({("POST", "PG/video_reels"): lambda: Resp(js={"video_id": "V1", "upload_url": "https://rup/1"}),
                   ("POST", "https://rup/1"): Resp()})
    assert Facebook(http=fb).publish(clip, DEFAULTS) == "V1"
    ig = FakeHttp({("POST", "IG/media_publish"): Resp(js={"id": "M1"}), ("POST", "IG/media"): Resp(js={"id": "C1"}),
                   ("POST", "rupload"): Resp(), ("GET", "C1"): Resp(js={"status_code": "FINISHED"})})
    pub = Instagram(http=ig); pub.poll_seconds = 0
    assert pub.publish(clip, DEFAULTS) == "M1"
    expired = FakeHttp({("POST", "PG/video_reels"): Resp(400, js={"error": {"code": 190, "message": "expired"}})})
    with pytest.raises(AuthError):
        Facebook(http=expired).publish(clip, DEFAULTS)


def test_oauth_state_and_token_storage(tokdir):
    url = oauth.start_url("youtube", "http://localhost/cb")
    state = url.split("state=")[1].split("&")[0]
    h = FakeHttp({("POST", "oauth2.googleapis.com"): Resp(js={"access_token": "A", "refresh_token": "R", "expires_in": 100})})
    assert oauth.finish(state, "code", "http://localhost/cb", http=h) == "youtube"
    assert Tokens("youtube").load()["refresh_token"] == "R"
    assert oct(Tokens("youtube").path.stat().st_mode & 0o777) == "0o600"
    with pytest.raises(ValueError):
        oauth.finish(state, "code", "x", http=h)       # state is single-use (CSRF protection)


# ---- learning
def views_off(store, sid):
    return store.one("SELECT COUNT(*) n FROM videos WHERE source_id=?", (sid,))["n"] * 1000


def _seed_metrics(store, cat, n, views, likes):
    s = store.add_source(f"s-{cat}", license="owned", owner="o", evidence="e", status="approved")
    for i in range(n):
        v = store.q("INSERT INTO videos(source_id,start,end,category,duration,hook,state) VALUES(?,?,?,?,?,?,?)",
                    (s["id"], i + views_off(store, s["id"]), i + 20 + views_off(store, s["id"]), cat, 25, "h.", "approved")).lastrowid
        p = store.q("INSERT INTO publications(video_id,platform,state) VALUES(?,?,?)", (v, "youtube", "published")).lastrowid
        store.q("INSERT INTO metrics(publication_id,fetched,views,likes,comments,shares) VALUES(?,?,?,?,?,?)", (p, 1, views, likes, 0, 0))


def test_learning_needs_enough_data_and_is_bounded(env):
    store = env[0]
    _seed_metrics(store, "prayer", 3, 1000, 500)          # a "viral" group, tiny sample
    _seed_metrics(store, "hope", 3, 1000, 10)
    assert learning.propose_update(store) == {}            # under min_samples -> no change
    v0 = store.one("SELECT COUNT(*) n FROM config_versions")["n"]
    _seed_metrics(store, "prayer", 25, 1000, 300)
    _seed_metrics(store, "hope", 25, 1000, 10)
    ch = learning.propose_update(store)
    w = ch["category_weights"]
    assert w["prayer"] > w["hope"] and max(w.values()) <= 1.2 and min(w.values()) >= 0.8   # one step, bounded
    assert store.one("SELECT COUNT(*) n FROM config_versions")["n"] == v0 + 1                # versioned


# ---- dashboard
def test_dashboard_auth_and_controls(env):
    store, mgr, *_ = env
    srv = make_server(mgr, port=0, token="t" * 20)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        urllib.request.urlopen(base + "/api/status")
        raise AssertionError("should be 401")
    except urllib.error.HTTPError as e:
        assert e.code == 401
    def call(path, body=None):
        r = urllib.request.Request(base + path, data=json.dumps(body).encode() if body else None, headers={"X-Token": "t" * 20})
        return json.load(urllib.request.urlopen(r))
    call("/api/control", {"action": "pause"})
    assert call("/api/status")["paused"] is True
    call("/api/control", {"action": "set_target", "value": 40})
    assert call("/api/status")["target"] == 40
    call("/api/control", {"action": "resume"})
    assert call("/api/status")["paused"] is False
    srv.shutdown()
    with pytest.raises(RuntimeError):
        make_server(mgr, port=0, token="short")
