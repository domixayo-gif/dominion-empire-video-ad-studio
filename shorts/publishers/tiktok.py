"""TikTok Content Posting API (direct post, FILE_UPLOAD). Un-audited apps can only post SELF_ONLY (private)."""
import os

from .base import AuthError, Publisher, QuotaError


class TikTok(Publisher):
    name = "tiktok"
    token_url = "https://open.tiktokapis.com/v2/oauth/token/"
    client_id_env, client_secret_env = "TIKTOK_CLIENT_KEY", "TIKTOK_CLIENT_SECRET"

    def refresh_payload(self, t):
        return {"grant_type": "refresh_token", "refresh_token": t["refresh_token"],
                "client_key": os.environ[self.client_id_env], "client_secret": os.environ[self.client_secret_env]}

    def publish(self, video, cfg):
        tok = self.access_token()
        size = os.path.getsize(video["path"])
        h = {"Authorization": f"Bearer {tok}", "Content-Type": "application/json; charset=UTF-8"}
        body = {"post_info": {"title": (video["title"] + " " + video["hashtags"])[:150],
                              "privacy_level": cfg["privacy"]["tiktok"], "disable_comment": False},
                "source_info": {"source": "FILE_UPLOAD", "video_size": size, "chunk_size": size, "total_chunk_count": 1}}
        r = self.http.post("https://open.tiktokapis.com/v2/post/publish/video/init/", json=body, headers=h, timeout=60)
        self._check(r)
        data = r.json()["data"]
        with open(video["path"], "rb") as f:
            u = self.http.put(data["upload_url"], data=f, headers={
                "Content-Type": "video/mp4", "Content-Length": str(size),
                "Content-Range": f"bytes 0-{size - 1}/{size}"}, timeout=600)
        u.raise_for_status()
        return data["publish_id"]

    @staticmethod
    def _check(r):
        if r.status_code == 401:
            raise AuthError("TikTok rejected token")
        try:
            err = r.json().get("error", {}).get("code", "ok")
        except ValueError:
            err = "ok"
        if err in ("access_token_invalid", "scope_not_authorized"):
            raise AuthError(f"TikTok auth error: {err}")
        if err in ("rate_limit_exceeded", "spam_risk_too_many_posts"):
            raise QuotaError(f"TikTok limit: {err}")
        r.raise_for_status()
        if err != "ok":
            raise RuntimeError(f"TikTok error: {err}")
