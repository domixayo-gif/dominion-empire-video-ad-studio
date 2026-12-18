"""YouTube Data API v3 resumable upload (videos.insert, ~1600 quota units each)."""
from .base import AuthError, Publisher, QuotaError


class YouTube(Publisher):
    name = "youtube"
    token_url = "https://oauth2.googleapis.com/token"
    client_id_env, client_secret_env = "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET"

    def publish(self, video, cfg):
        tok = self.access_token()
        title = video["title"]
        if "#shorts" not in (title + video["description"]).lower():
            title = (title[:88] + " #Shorts").strip()
        body = {"snippet": {"title": title[:100], "description": video["description"][:4900],
                            "categoryId": "22"},
                "status": {"privacyStatus": cfg["privacy"]["youtube"], "selfDeclaredMadeForKids": False}}
        h = {"Authorization": f"Bearer {tok}", "X-Upload-Content-Type": "video/mp4"}
        r = self.http.post("https://www.googleapis.com/upload/youtube/v3/videos",
                           params={"uploadType": "resumable", "part": "snippet,status"}, json=body, headers=h, timeout=60)
        self._check(r)
        url = r.headers["Location"]
        with open(video["path"], "rb") as f:
            r = self.http.put(url, data=f, headers={"Content-Type": "video/mp4"}, timeout=600)
        self._check(r)
        return r.json()["id"]

    @staticmethod
    def _check(r):
        if r.status_code == 401:
            raise AuthError("YouTube rejected token")
        if r.status_code == 403 and "quota" in r.text.lower():
            raise QuotaError("YouTube quota exceeded")
        r.raise_for_status()

    def fetch_metrics(self, remote_id):
        tok = self.access_token()
        r = self.http.get("https://www.googleapis.com/youtube/v3/videos", params={
            "part": "statistics", "id": remote_id}, headers={"Authorization": f"Bearer {tok}"}, timeout=30)
        self._check(r)
        items = r.json().get("items")
        if not items:
            return None
        s = items[0]["statistics"]
        # Watch time/retention need the YouTube Analytics API (separate scope); not collected here.
        return {"views": int(s.get("viewCount", 0)), "likes": int(s.get("likeCount", 0)),
                "comments": int(s.get("commentCount", 0))}
