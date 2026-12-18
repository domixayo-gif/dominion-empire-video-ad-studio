"""Learn from real metrics, conservatively: needs min_samples videos per group, bounded step per version,
and every change is a new numbered config version (old ones kept for rollback)."""
from collections import defaultdict

from .segmenter import duration_bucket


def _rows(store):
    return store.all("""
        SELECT v.category, v.duration, v.hook, m.views, m.likes, m.comments, m.shares, m.retention
        FROM metrics m JOIN publications p ON p.id=m.publication_id JOIN videos v ON v.id=p.video_id
        WHERE m.id IN (SELECT MAX(id) FROM metrics GROUP BY publication_id)""")


def _engagement(r):
    views = r["views"] or 0
    return ((r["likes"] or 0) + 2 * (r["comments"] or 0) + 3 * (r["shares"] or 0)) / views if views >= 50 else None


def analyse(store, cfg):
    rows = [r for r in _rows(store) if _engagement(r) is not None]
    groups = {"category": defaultdict(list), "duration": defaultdict(list), "hook": defaultdict(list)}
    for r in rows:
        e = _engagement(r)
        groups["category"][r["category"]].append(e)
        groups["duration"][duration_bucket(r["duration"] or 0)].append(e)
        groups["hook"]["question" if (r["hook"] or "").strip().endswith("?") else "statement"].append(e)
    mean = lambda xs: sum(xs) / len(xs)
    return {k: {g: {"n": len(v), "engagement": round(mean(v), 4)} for g, v in d.items()} for k, d in groups.items()}, rows


def propose_update(store, apply=True):
    """Returns dict of applied changes ({} if evidence insufficient)."""
    cfg = store.config()
    report, rows = analyse(store, cfg)
    changes = {}
    for key, cfg_key in (("category", "category_weights"), ("duration", "duration_weights")):
        eligible = {g: s for g, s in report[key].items() if s["n"] >= cfg["min_samples"]}
        if len(eligible) < 2:
            continue
        overall = sum(s["engagement"] for s in eligible.values()) / len(eligible)
        if overall <= 0:
            continue
        weights = dict(cfg[cfg_key])
        for g, s in eligible.items():
            target = s["engagement"] / overall
            cur = weights.get(g, 1.0)
            step = max(-cfg["max_weight_step"], min(cfg["max_weight_step"], (target - cur)))
            weights[g] = round(max(0.5, min(1.5, cur + step)), 3)
        changes[cfg_key] = weights
    if changes and apply:
        store.set_config(changes, "learning update from %d measured videos" % len(rows))
    return changes
