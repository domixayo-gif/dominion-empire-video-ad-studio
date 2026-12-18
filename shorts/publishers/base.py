"""Shared publisher plumbing: token storage/refresh and error taxonomy. HTTP client is injectable for tests."""
import json
import os
import time

import requests

from ..config import token_dir


class AuthError(Exception):
    """Token missing/expired/revoked: user must reconnect the account."""


class QuotaError(Exception):
    """Platform quota/rate limit hit: leave queued, try later."""


class Tokens:
    def __init__(self, platform):
        self.path = token_dir() / f"{platform}.json"

    def load(self):
        if not self.path.exists():
            raise AuthError(f"{self.path.stem} account not connected")
        return json.loads(self.path.read_text())

    def save(self, data):
        """Atomic write, created 0600 (no window where the file is world-readable; no torn reads)."""
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(data))
        os.replace(tmp, self.path)

    def exists(self):
        return self.path.exists()

    def delete(self):
        if self.path.exists():
            self.path.unlink()


class Publisher:
    name = "base"
    token_url = None
    client_id_env = client_secret_env = None

    def __init__(self, http=requests, tokens=None):
        self.http = http
        self.tokens = tokens or Tokens(self.name)

    def connected(self):
        return self.tokens.exists()

    def access_token(self, force_refresh=False):
        t = self.tokens.load()
        if force_refresh or (t.get("expires_at") and t["expires_at"] - 60 < time.time()):
            t = self.refresh(t)
        return t["access_token"]

    def refresh(self, t):
        if not (t.get("refresh_token") and self.token_url):
            raise AuthError(f"{self.name} token expired and cannot be refreshed")
        r = self.http.post(self.token_url, data=self.refresh_payload(t), timeout=30)
        if r.status_code in (400, 401):
            raise AuthError(f"{self.name} refresh rejected: {r.text[:200]}")
        r.raise_for_status()
        j = r.json()
        t = {**t, **self.parse_refresh(j)}
        self.tokens.save(t)
        return t

    def refresh_payload(self, t):
        return {"grant_type": "refresh_token", "refresh_token": t["refresh_token"],
                "client_id": os.environ[self.client_id_env], "client_secret": os.environ[self.client_secret_env]}

    def parse_refresh(self, j):
        out = {"access_token": j["access_token"], "expires_at": time.time() + int(j.get("expires_in", 3600))}
        if j.get("refresh_token"):
            out["refresh_token"] = j["refresh_token"]
        return out

    def publish(self, video, cfg):  # -> remote id
        raise NotImplementedError

    def fetch_metrics(self, remote_id):  # -> dict or None
        return None
