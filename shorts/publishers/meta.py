"""Meta Graph API: Facebook Page Reels and Instagram Reels via resumable upload (no public URL needed).
Token file must hold: access_token (Page token), page_id, ig_user_id. Written by the OAuth connect flow."""
import time

from .base import AuthError, Publisher, QuotaError

GRAPH = "https://graph.facebook.com/v21.0"


def _check(r):
    if r.status_code >= 400:
        try:
            err = r.json().get("error", {})
        except ValueError:
            err = {}
        if err.get("code") in (190, 102) or r.status_code == 401:
            raise AuthError(f"Meta token invalid: {err.get('message', r.text[:150])}")
        if err.get("code") in (4, 17, 32, 613, 9):
            raise QuotaError(f"Meta rate limit: {err.get('message')}")
        r.raise_for_status()
    return r


class Facebook(Publisher):
    name = "facebook"

    def _token(self):
        return self.tokens.load()

    def publish(self, video, cfg):
        t = self._token()
        tok, page = t["access_token"], t["page_id"]
        size = __import__("os").path.getsize(video["path"])
        r = _check(self.http.post(f"{GRAPH}/{page}/video_reels", data={"upload_phase": "start", "access_token": tok}, timeout=60))
        vid, upload_url = r.json()["video_id"], r.json()["upload_url"]
        with open(video["path"], "rb") as f:
            _check(self.http.post(upload_url, data=f, headers={"Authorization": f"OAuth {tok}", "offset": "0",
                                                                "file_size": str(size)}, timeout=600))
        _check(self.http.post(f"{GRAPH}/{page}/video_reels", data={
            "upload_phase": "finish", "video_id": vid, "video_state": "PUBLISHED",
            "description": video["description"][:2000], "access_token": tok}, timeout=60))
        return vid


class Instagram(Publisher):
    name = "instagram"

    def publish(self, video, cfg):
        t = self.tokens.load()
        tok, ig = t["access_token"], t["ig_user_id"]
        size = __import__("os").path.getsize(video["path"])
        r = _check(self.http.post(f"{GRAPH}/{ig}/media", data={
            "media_type": "REELS", "upload_type": "resumable", "caption": video["description"][:2200],
            "access_token": tok}, timeout=60))
        cid, upload_url = r.json()["id"], r.json().get("uri") or f"https://rupload.facebook.com/ig-api-upload/v21.0/{r.json()['id']}"
        with open(video["path"], "rb") as f:
            _check(self.http.post(upload_url, data=f, headers={"Authorization": f"OAuth {tok}", "offset": "0",
                                                                "file_size": str(size)}, timeout=600))
        for _ in range(30):
            s = _check(self.http.get(f"{GRAPH}/{cid}", params={"fields": "status_code", "access_token": tok}, timeout=30))
            code = s.json().get("status_code")
            if code == "FINISHED":
                break
            if code == "ERROR":
                raise RuntimeError("Instagram container processing failed")
            time.sleep(self.poll_seconds)
        else:
            raise RuntimeError("Instagram container not ready in time")
        r = _check(self.http.post(f"{GRAPH}/{ig}/media_publish", data={"creation_id": cid, "access_token": tok}, timeout=60))
        return r.json()["id"]

    poll_seconds = 5
