"""Learning from YouTube Analytics snapshots. Nothing changes production settings unless data-quality gates pass:
mature snapshots only, min views per video, min videos AND distinct sources per group, no single-video dominance.
NULL metrics are excluded, never treated as zero. Other platforms contribute nothing (analytics unavailable)."""
import json
from collections import defaultdict

from .analytics import PLATFORM_ANALYTICS
from .segmenter import duration_bucket


def _rows(store, cfg):
    rows = store.all(
        "SELECT s.*, v.category, v.duration, v.hook FROM analytics_snapshots s JOIN videos v ON v.id=s.video_id "
        "WHERE s.platform='youtube' AND s.status IN ('ok','partial') AND s.age_bucket>=?", (cfg["learning_min_age_days"],))
    latest = {}
    for r in rows:                      # newest mature snapshot per publication
        if r["publication_id"] not in latest or r["age_bucket"] > latest[r["publication_id"]]["age_bucket"]:
            latest[r["publication_id"]] = r
    return list(latest.values())


def _value(r, objective):
    if objective == "retention":
        return r["avg_view_pct"]
    if None in (r["likes"], r["comments"], r["shares"]):
        return None
    return (r["likes"] + 2 * r["comments"] + 3 * r["shares"]) / r["views"]


def analyse(store, cfg):
    """Returns (report, usable_rows). report[dim][group] = n, sources, engagement, avg_view_pct, view_share_top."""
    rows = [r for r in _rows(store, cfg) if (r["views"] or 0) >= cfg["learning_min_views"]]
    groups = {"category": defaultdict(list), "duration": defaultdict(list), "hook": defaultdict(list)}
    for r in rows:
        groups["category"][r["category"]].append(r)
        groups["duration"][duration_bucket(r["duration"] or 0)].append(r)
        groups["hook"]["question" if (r["hook"] or "").strip().endswith("?") else "statement"].append(r)

    def stat(rs, key):
        v = [x for x in (key(r) for r in rs) if x is not None]
        return round(sum(v) / len(v), 4) if v else None
    report = {}
    for dim, d in groups.items():
        report[dim] = {}
        for g, rs in d.items():
            views = sum(r["views"] for r in rs)
            report[dim][g] = {
                "n": len(rs), "sources": len({r["source_id"] for r in rs}),
                "engagement": stat(rs, lambda r: _value(r, "engagement")),
                "avg_view_pct": stat(rs, lambda r: r["avg_view_pct"]),
                "avg_view_duration_s": stat(rs, lambda r: r["avg_view_duration_s"]),
                "top_video_view_share": round(max(r["views"] for r in rs) / views, 3) if views else None}
    return report, rows


def evaluate(store):
    """{'ready': bool, 'changes': {...}, 'reasons': [...], 'report': ..., 'platforms': ...} - pure, applies nothing."""
    cfg = store.config()
    report, rows = analyse(store, cfg)
    objective = cfg["learning_objective"]
    reasons, changes = [], {}
    if not rows:
        reasons.append("no mature YouTube snapshots with enough views yet")
    for dim, cfg_key in (("category", "category_weights"), ("duration", "duration_weights")):
        eligible = {}
        for g, s in report[dim].items():
            val = s["engagement"] if objective == "engagement" else s["avg_view_pct"]
            if s["n"] < cfg["min_samples"]:
                reasons.append(f"{dim}:{g} has {s['n']} videos (< {cfg['min_samples']})")
            elif s["sources"] < cfg["min_sources"]:
                reasons.append(f"{dim}:{g} comes from {s['sources']} source(s) (< {cfg['min_sources']})")
            elif (s["top_video_view_share"] or 0) > cfg["max_single_video_view_share"]:
                reasons.append(f"{dim}:{g} dominated by one video ({s['top_video_view_share']:.0%} of views)")
            elif val is None:
                reasons.append(f"{dim}:{g} has no {objective} data reported")
            else:
                eligible[g] = val
        if len(eligible) < 2:
            reasons.append(f"{dim}: fewer than 2 eligible groups, no comparison possible")
            continue
        overall = sum(eligible.values()) / len(eligible)
        if overall <= 0:
            reasons.append(f"{dim}: no positive {objective} signal")
            continue
        weights = dict(cfg[cfg_key])
        for g, val in eligible.items():
            cur = weights.get(g, 1.0)
            step = max(-cfg["max_weight_step"], min(cfg["max_weight_step"], val / overall - cur))
            weights[g] = round(max(0.5, min(1.5, cur + step)), 3)
        changes[cfg_key] = weights
    return {"ready": bool(changes), "changes": changes, "reasons": reasons, "report": report, "usable_videos": len(rows),
            "objective": objective, "platforms": PLATFORM_ANALYTICS}


def propose_update(store, apply=True):
    """Applies a new numbered config version ONLY if evaluate() passes; returns the changes ({} otherwise)."""
    ev = evaluate(store)
    store.put("learning_last_check", json.dumps({"ready": ev["ready"], "reasons": ev["reasons"]}))
    if ev["changes"] and apply:
        store.set_config(ev["changes"], f"learning update from {ev['usable_videos']} measured YouTube videos ({ev['objective']})")
    return ev["changes"]
