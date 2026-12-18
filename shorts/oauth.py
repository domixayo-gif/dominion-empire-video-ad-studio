"""OAuth authorization-code flow for the dashboard's Connect buttons. Client IDs/secrets come from env only."""
import os
import secrets
import time
from urllib.parse import urlencode

import requests

from .publishers.base import Tokens

PROVIDERS = {
    "youtube": {"auth": "https://accounts.google.com/o/oauth2/v2/auth", "token": "https://oauth2.googleapis.com/token",
                "scope": "https://www.googleapis.com/auth/youtube.upload https://www.googleapis.com/auth/youtube.readonly "
                         "https://www.googleapis.com/auth/yt-analytics.readonly",
                "id": "GOOGLE_CLIENT_ID", "secret": "GOOGLE_CLIENT_SECRET", "idparam": "client_id",
                "extra": {"access_type": "offline", "prompt": "consent"}},
    "tiktok": {"auth": "https://www.tiktok.com/v2/auth/authorize/", "token": "https://open.tiktokapis.com/v2/oauth/token/",
               "scope": "user.info.basic,video.publish,video.upload", "id": "TIKTOK_CLIENT_KEY",
               "secret": "TIKTOK_CLIENT_SECRET", "idparam": "client_key", "extra": {}},
    "meta": {"auth": "https://www.facebook.com/v21.0/dialog/oauth", "token": "https://graph.facebook.com/v21.0/oauth/access_token",
             "scope": "pages_show_list,pages_manage_posts,pages_read_engagement,instagram_basic,instagram_content_publish",
             "id": "META_APP_ID", "secret": "META_APP_SECRET", "idparam": "client_id", "extra": {}},
}
_pending = {}


def start_url(provider, redirect_uri):
    p = PROVIDERS[provider]
    state = secrets.token_urlsafe(16)
    _pending[state] = provider
    q = {p["idparam"]: os.environ[p["id"]], "redirect_uri": redirect_uri, "response_type": "code",
         "scope": p["scope"], "state": state, **p["extra"]}
    return p["auth"] + "?" + urlencode(q)


def finish(state, code, redirect_uri, http=requests):
    """Exchange the code and store tokens. Returns provider name. Raises on bad state."""
    provider = _pending.pop(state, None)
    if not provider:
        raise ValueError("unknown or reused OAuth state")
    p = PROVIDERS[provider]
    data = {"code": code, "redirect_uri": redirect_uri, "grant_type": "authorization_code",
            p["idparam"]: os.environ[p["id"]], "client_secret": os.environ[p["secret"]]}
    r = http.post(p["token"], data=data, timeout=30) if provider != "meta" else http.get(p["token"], params=data, timeout=30)
    r.raise_for_status()
    j = r.json()
    tok = j.get("access_token") or j["data"]["access_token"]
    t = {"access_token": tok, "refresh_token": j.get("refresh_token"),
         "expires_at": time.time() + int(j.get("expires_in", 3600))}
    if j.get("scope"):
        t["scope"] = j["scope"]          # lets the analytics client detect a missing scope before calling the API
    if provider == "meta":
        _meta_accounts(tok, t, http)
        for name in ("facebook", "instagram"):
            Tokens(name).save({k: v for k, v in t.items() if k not in ("refresh_token", "expires_at")})
    else:
        Tokens(provider).save(t)
    return provider


def _meta_accounts(user_token, t, http):
    """Long-lived user token -> never-expiring Page token + linked Instagram business account id."""
    ll = http.get("https://graph.facebook.com/v21.0/oauth/access_token", params={
        "grant_type": "fb_exchange_token", "client_id": os.environ["META_APP_ID"],
        "client_secret": os.environ["META_APP_SECRET"], "fb_exchange_token": user_token}, timeout=30).json()
    pages = http.get("https://graph.facebook.com/v21.0/me/accounts", params={
        "fields": "id,name,access_token,instagram_business_account", "access_token": ll["access_token"]}, timeout=30).json()
    page = (pages.get("data") or [None])[0]
    if not page:
        raise RuntimeError("no Facebook Page found on this account")
    t["access_token"], t["page_id"] = page["access_token"], page["id"]
    t["ig_user_id"] = (page.get("instagram_business_account") or {}).get("id")
