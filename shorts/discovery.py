"""Rights-aware discovery. Finds candidates with machine-readable licences; sources are stored 'pending'
unless config auto_approve_licenses says otherwise. Nothing is downloaded here."""
import os

import requests

from .rights import license_from_url


def discover_youtube_cc(query, api_key, http=requests, max_results=10):
    """YouTube Data API search restricted to Creative Commons-licensed videos (100 quota units/search).
    NOTE: the CC flag is set by the uploader; verify they actually held the rights before approving."""
    r = http.get("https://www.googleapis.com/youtube/v3/search", params={
        "part": "snippet", "type": "video", "videoLicense": "creativeCommon", "q": query,
        "maxResults": max_results, "key": api_key}, timeout=30)
    r.raise_for_status()
    ids = [i["id"]["videoId"] for i in r.json().get("items", [])]
    if not ids:
        return []
    r = http.get("https://www.googleapis.com/youtube/v3/videos", params={
        "part": "snippet,status", "id": ",".join(ids), "key": api_key}, timeout=30)
    r.raise_for_status()
    out = []
    for it in r.json().get("items", []):
        if it["status"].get("license") != "creativeCommon":
            continue
        sn = it["snippet"]
        out.append({"url": f"https://www.youtube.com/watch?v={it['id']}", "title": sn["title"],
                    "channel": sn["channelTitle"], "owner": sn["channelTitle"], "license": "cc-by",
                    "attribution": f"\"{sn['title']}\" by {sn['channelTitle']} (CC BY), https://www.youtube.com/watch?v={it['id']}",
                    "evidence": "YouTube Data API status.license=creativeCommon"})
    return out


def discover_archive_org(query, http=requests, rows=10):
    """Internet Archive items whose licenceurl is public domain / CC0 / CC-BY."""
    q = f'({query}) AND mediatype:movies AND (licenseurl:*publicdomain* OR licenseurl:*licenses/by/*)'
    r = http.get("https://archive.org/advancedsearch.php", params={
        "q": q, "fl[]": ["identifier", "title", "creator", "licenseurl"], "rows": rows, "output": "json"}, timeout=30)
    r.raise_for_status()
    out = []
    for d in r.json()["response"]["docs"]:
        lic = license_from_url(d.get("licenseurl", ""))
        if lic.startswith("unusable") or not lic:
            continue
        creator = d.get("creator") or "unknown"
        creator = creator if isinstance(creator, str) else ", ".join(creator)
        url = f"https://archive.org/details/{d['identifier']}"
        out.append({"url": url, "title": d.get("title"), "channel": creator, "owner": creator, "license": lic,
                    "attribution": f"\"{d.get('title')}\" by {creator}, {url} ({d.get('licenseurl')})",
                    "evidence": f"archive.org licenseurl={d.get('licenseurl')}"})
    return out


def run_discovery(store, cfg, http=requests):
    found = 0
    key = os.getenv("YOUTUBE_API_KEY")
    for q in cfg["discovery_queries"]:
        cands = []
        if key:
            cands += discover_youtube_cc(q, key, http)
        cands += discover_archive_org(q, http)
        for c in cands:
            status = "approved" if c["license"] in cfg["auto_approve_licenses"] else "pending"
            before = store.one("SELECT id FROM sources WHERE url=?", (c["url"],))
            store.add_source(c["url"], status=status, **{k: v for k, v in c.items() if k != "url"})
            found += 0 if before else 1
    return found


def fetch_media(source, dest_dir, store=None):
    """Obtain the media file for an APPROVED source. Local path or direct https file, or yt-dlp if installed.
    Caller must have passed rights.check_source first."""
    import shutil
    import subprocess
    from pathlib import Path
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    url = source["url"]
    if Path(url).exists():
        return Path(url)
    if url.startswith("https://archive.org/details/"):
        ident = url.rsplit("/", 1)[1]
        meta = requests.get(f"https://archive.org/metadata/{ident}", timeout=30).json()
        files = [f for f in meta["files"] if f["name"].lower().endswith((".mp4", ".mkv", ".webm"))]
        if not files:
            raise RuntimeError("no video file in archive.org item")
        f = max(files, key=lambda x: int(x.get("size", 0)))
        target = dest_dir / f"src{source['id']}_{Path(f['name']).name}"
        with requests.get(f"https://archive.org/download/{ident}/{f['name']}", stream=True, timeout=60) as r:
            r.raise_for_status()
            with open(target, "wb") as out:
                for chunk in r.iter_content(1 << 20):
                    out.write(chunk)
        return target
    if shutil.which("yt-dlp"):
        target = dest_dir / f"src{source['id']}.mp4"
        subprocess.run(["yt-dlp", "-f", "mp4/best", "-o", str(target), url], check=True)
        return target
    raise RuntimeError("no downloader available for this source (install yt-dlp or supply a local file)")
