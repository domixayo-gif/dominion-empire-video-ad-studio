"""Learning from YouTube Analytics snapshots. Production settings change ONLY when every gate passes:
  * every video judged at the same age bucket (learning_age_bucket) and snapshotted on time (age slack),
  * >= learning_min_views per video, >= min_samples videos and >= min_sources distinct sources per group,
  * data coverage >= min_data_coverage (videos with no/low/errored data count AGAINST the group, so silent
    zero-view flops cannot be dropped to flatter a category),
  * no single video above max_single_video_view_share of a group's views,
  * >= 2 eligible groups to compare, >= learning_min_new_videos NEW videos and a cooldown since the last update
    (the same evidence can never be applied twice).
NULL metrics are excluded, never zero. Other platforms contribute nothing (analytics unavailable)."""
import json
import time
from collections import defaultdict

from .analytics import PLATFORM_ANALYTICS
from .segmenter import duration_bucket


def _all_at_bucket(store, cfg):
    """Every YouTube snapshot at the learning bucket, whatever its status (needed for coverage)."""
    return store.all(
        "SELECT s.*, v.category, v.duration, v.hook FROM analytics_snapshots s JOIN videos v ON v.id=s.video_id "
        "WHERE s.platform='youtube' AND s.age_bucket=?", (cfg["learning_age_bucket"],))


def _on_time(r, cfg):
    return r["age_days"] is not None and r["age_days"] <= r["age_bucket"] + cfg["learning_max_age_slack_days"]


def _qualifies(r, cfg):
    return (r["status"] in ("ok", "partial") and _on_time(r, cfg) and (r["views"] or 0) >= cfg["learning_min_views"])


def _value(r, objective):
    if objective == "retention":
        return r["avg_view_pct"]
    if None in (r["likes"], r["comments"], r["shares"]) or not r["views"]:
        return None
    return (r["likes"] + 2 * r["comments"] + 3 * r["shares"]) / r["views"]


def _group_keys(r):
    return (("category", r["category"]), ("duration", duration_bucket(r["duration"] or 0)),
            ("hook", "question" if (r["hook"] or "").strip().endswith("?") else "statement"))


def analyse(store, cfg):
    """Returns (report, qualifying_rows). report[dim][group] has n, total, coverage, sources, metrics."""
    allrows = _all_at_bucket(store, cfg)
    good = [r for r in allrows if _qualifies(r, cfg)]
    tot, qual = defaultdict(list), defaultdict(list)
    for r in allrows:
        for k in _group_keys(r):
            tot[k].append(r)
    for r in good:
        for k in _group_keys(r):
            qual[k].append(r)

    def stat(rs, key):
        v = [x for x in (key(r) for r in rs) if x is not None]
        return round(sum(v) / len(v), 4) if v else None
    report = {"category": {}, "duration": {}, "hook": {}}
    for (dim, g), rs in qual.items():
        views = sum(r["views"] for r in rs)
        report[dim][g] = {
            "n": len(rs), "total": len(tot[(dim, g)]), "coverage": round(len(rs) / len(tot[(dim, g)]), 3),
            "sources": len({r["source_id"] for r in rs}),
            "engagement": stat(rs, lambda r: _value(r, "engagement")),
            "avg_view_pct": stat(rs, lambda r: r["avg_view_pct"]),
            "avg_view_duration_s": stat(rs, lambda r: r["avg_view_duration_s"]),
            "top_video_view_share": round(max(r["views"] for r in rs) / views, 3) if views else None}
    return report, good


def evaluate(store, now=None):
    """Pure check: {'ready','changes','reasons','report',...}. Applies nothing."""
    cfg, now = store.config(), now if now is not None else time.time()
    report, rows = analyse(store, cfg)
    objective = cfg["learning_objective"]
    reasons, changes = [], {}
    if not rows:
        reasons.append("no on-time YouTube snapshots at the learning age with enough views yet")
    for dim, cfg_key in (("category", "category_weights"), ("duration", "duration_weights")):
        eligible = {}
        for g, s in report[dim].items():
            val = s["engagement"] if objective == "engagement" else s["avg_view_pct"]
            if s["n"] < cfg["min_samples"]:
                reasons.append(f"{dim}:{g} has {s['n']} videos (< {cfg['min_samples']})")
            elif s["sources"] < cfg["min_sources"]:
                reasons.append(f"{dim}:{g} comes from {s['sources']} source(s) (< {cfg['min_sources']})")
            elif s["coverage"] < cfg["min_data_coverage"]:
                reasons.append(f"{dim}:{g} data coverage {s['coverage']:.0%} (< {cfg['min_data_coverage']:.0%}): "
                               "too many videos with missing/low-view data")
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
    ids = sorted({r["publication_id"] for r in rows})
    if changes:                                      # never re-apply the same evidence
        last = json.loads(store.get("learning_applied") or "null")
        if last:
            new = [i for i in ids if i not in set(last["ids"])]
            if len(new) < cfg["learning_min_new_videos"]:
                reasons.append(f"only {len(new)} new videos since the last update (< {cfg['learning_min_new_videos']})")
                changes = {}
            elif now - last["at"] < cfg["learning_cooldown_days"] * 86400:
                reasons.append(f"cooldown: last update {(now - last['at']) / 86400:.1f} days ago "
                               f"(< {cfg['learning_cooldown_days']})")
                changes = {}
    return {"ready": bool(changes), "changes": changes, "reasons": reasons, "report": report,
            "usable_videos": len(rows), "evidence_ids": ids, "objective": objective, "platforms": PLATFORM_ANALYTICS}


def propose_update(store, apply=True, now=None):
    """Applies a new numbered config version ONLY if evaluate() passes; returns the changes ({} otherwise)."""
    now = now if now is not None else time.time()
    ev = evaluate(store, now)
    store.put("learning_last_check", json.dumps({"ready": ev["ready"], "reasons": ev["reasons"], "at": now}))
    if ev["changes"] and apply:
        store.set_config(ev["changes"], f"learning update from {ev['usable_videos']} measured YouTube videos ({ev['objective']})")
        store.put("learning_applied", json.dumps({"at": now, "ids": ev["evidence_ids"]}))
    return ev["changes"]
