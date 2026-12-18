"""Pick self-contained 15-60s moments from a timestamped transcript, and derive metadata
ONLY from the speaker's own words (nothing is invented, no scripture is generated)."""
import re

SCRIPTURE_RE = re.compile(
    r"\b(?:[1-3]\s)?(?:Genesis|Exodus|Leviticus|Numbers|Deuteronomy|Joshua|Judges|Ruth|Samuel|Kings|Chronicles|Ezra|"
    r"Nehemiah|Esther|Job|Psalms?|Proverbs|Ecclesiastes|Isaiah|Jeremiah|Lamentations|Ezekiel|Daniel|Hosea|Joel|Amos|"
    r"Obadiah|Jonah|Micah|Nahum|Habakkuk|Zephaniah|Haggai|Zechariah|Malachi|Matthew|Mark|Luke|John|Acts|Romans|"
    r"Corinthians|Galatians|Ephesians|Philippians|Colossians|Thessalonians|Timothy|Titus|Philemon|Hebrews|James|"
    r"Peter|Jude|Revelation)\s\d{1,3}(?::\d{1,3}(?:-\d{1,3})?)?", re.I)
BAD_STARTS = ("and ", "but ", "so ", "because ", "which ", "that ", "then ", "or ", "also ", "for ", "yet ")
CATEGORIES = {
    "prayer": ["pray", "prayer", "amen", "intercession"],
    "scripture": ["scripture", "verse", "bible", "word of god", "psalm", "gospel"],
    "testimony": ["testimony", "i was", "god saved", "god healed", "my life", "delivered"],
    "hope": ["hope", "faith", "trust", "strength", "peace", "fear not", "do not fear"],
    "salvation": ["salvation", "saved", "grace", "cross", "forgive", "repent", "redeem"],
    "life-advice": ["marriage", "family", "work", "purpose", "decision", "wisdom", "anxiety"],
}
HASHTAGS = {"prayer": ["#prayer"], "scripture": ["#bible", "#scripture"], "testimony": ["#testimony"],
            "hope": ["#faith", "#hope"], "salvation": ["#grace", "#jesus"], "life-advice": ["#christianliving"],
            "general": ["#christian"]}


def words(text):
    return re.findall(r"[A-Za-z0-9']+", text.lower())


def categorise(text):
    t = text.lower()
    scores = {c: sum(t.count(k) for k in ks) for c, ks in CATEGORIES.items()}
    best = max(scores, key=scores.get)
    return best if scores[best] else "general"


def _ends_sentence(text):
    return text.strip().endswith((".", "?", "!", '."', '?"', '!"'))


def _score(text, dur, cfg):
    w = words(text)
    if not w:
        return -1
    rate = len(w) / dur
    s = 0.0
    s += 2.0 if 2.0 <= rate <= 3.6 else 0.5            # speech density
    first = text.strip().split(".")[0].split("?")[0]
    if "?" in first or text.strip().endswith("?"):
        s += 1.0                                       # question hook
    if re.match(r"(?i)(you|if you|don't|do not|stop|never|what|why|how|the truth)", text.strip()):
        s += 1.0
    if SCRIPTURE_RE.search(text):
        s += 1.0
    if text.strip().lower().startswith(BAD_STARTS):
        s -= 3.0                                       # context-destroying start
    if not _ends_sentence(text):
        s -= 3.0
    s *= cfg.get("category_weights", {}).get(categorise(text), 1.0)
    bucket = duration_bucket(dur)
    return s * cfg.get("duration_weights", {}).get(bucket, 1.0)


def duration_bucket(d):
    return "15-30" if d < 30 else "30-45" if d < 45 else "45-60"


def pick_segments(transcript, cfg):
    """transcript: [{'start','end','text'}]. Returns non-overlapping scored candidates, best first."""
    mn, mx = cfg["min_seconds"], cfg["max_seconds"]
    segs = [s for s in transcript if s["text"].strip()]
    cands = []
    for i, first in enumerate(segs):
        prev_ok = i == 0 or _ends_sentence(segs[i - 1]["text"])
        if not prev_ok:
            continue
        text = ""
        for j in range(i, len(segs)):
            text = (text + " " + segs[j]["text"].strip()).strip()
            dur = segs[j]["end"] - first["start"]
            if dur > mx:
                break
            if dur >= mn and _ends_sentence(segs[j]["text"]):
                sc = _score(text, dur, cfg)
                if sc > 0:
                    cands.append({"start": first["start"], "end": segs[j]["end"], "text": text,
                                  "score": round(sc, 3), "category": categorise(text), "duration": dur})
    cands.sort(key=lambda c: -c["score"])
    chosen = []
    for c in cands:
        if all(c["end"] <= k["start"] or c["start"] >= k["end"] for k in chosen):
            chosen.append(c)
        if len(chosen) >= cfg["max_clips_per_source"]:
            break
    return chosen


def similarity(a, b):
    """Jaccard similarity of word-trigram shingles."""
    def sh(t):
        w = words(t)
        return {" ".join(w[i:i + 3]) for i in range(max(1, len(w) - 2))}
    sa, sb = sh(a), sh(b)
    return len(sa & sb) / len(sa | sb) if sa and sb else 0.0


def build_metadata(clip, source, attribution):
    """Title/description are the speaker's own opening words + attribution. No generated quotes."""
    text = clip["text"].strip()
    first = re.split(r"(?<=[.?!])\s", text)[0]
    hook = first if len(first) <= 90 else first[:87].rsplit(" ", 1)[0] + "…"
    cat = clip["category"]
    tags = HASHTAGS.get(cat, []) + HASHTAGS["general"] + ["#shorts"]
    refs = sorted({m.group(0) for m in SCRIPTURE_RE.finditer(text)})
    desc = hook + ("\n\nReferenced: " + ", ".join(refs) if refs else "")
    desc += f"\n\n{attribution}\n" + " ".join(dict.fromkeys(tags))
    return {"hook": hook, "title": hook[:95], "description": desc, "hashtags": " ".join(dict.fromkeys(tags)),
            "category": cat}
