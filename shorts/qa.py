"""Quality gate for rendered videos: format, audio, duration, exact + near-duplicate detection."""
import hashlib
import json
import re
import subprocess

from .segmenter import similarity


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def probe(path):
    out = subprocess.check_output(["ffprobe", "-v", "error", "-print_format", "json", "-show_streams",
                                   "-show_format", str(path)], text=True)
    return json.loads(out)


def mean_volume(path):
    r = subprocess.run(["ffmpeg", "-i", str(path), "-af", "volumedetect", "-vn", "-f", "null", "-"],
                       capture_output=True, text=True)
    m = re.search(r"mean_volume:\s*(-?[\d.]+) dB", r.stderr)
    return float(m.group(1)) if m else None


def check_video(path, text, cfg, store):
    """Return (ok, notes, sha, duration)."""
    notes = []
    info = probe(path)
    v = next((s for s in info["streams"] if s["codec_type"] == "video"), None)
    a = next((s for s in info["streams"] if s["codec_type"] == "audio"), None)
    dur = float(info["format"]["duration"])
    if not v or (v["width"], v["height"]) != (1080, 1920):
        notes.append("not 1080x1920")
    if not a:
        notes.append("no audio")
    else:
        mv = mean_volume(path)
        if mv is None or mv < -45:
            notes.append(f"audio near-silent ({mv} dB)")
    if not (cfg["min_seconds"] - 1 <= dur <= cfg["max_seconds"] + 1):
        notes.append(f"duration {dur:.1f}s outside {cfg['min_seconds']}-{cfg['max_seconds']}s")
    digest = sha256(path)
    if store.one("SELECT id FROM videos WHERE sha256=? AND state='approved'", (digest,)):
        notes.append("exact duplicate file")
    for row in store.all("SELECT text FROM videos WHERE state='approved' AND text IS NOT NULL"):
        if similarity(text, row["text"]) >= cfg["dedupe_similarity"]:
            notes.append("near-duplicate of an existing clip's content")
            break
    return (not notes), notes, digest, dur
