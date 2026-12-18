"""Default configuration. Stored/versioned in the database; secrets come only from the environment."""
import os
from pathlib import Path

DEFAULTS = {
    "daily_target": 100,
    "min_seconds": 15,
    "max_seconds": 60,
    "max_clips_per_source": 10,
    # Only these licences may ever be used. NC/ND licences are deliberately excluded.
    "allowed_licenses": ["public-domain", "cc0", "cc-by", "owned", "permission"],
    "auto_approve_licenses": [],          # empty = every source needs a human approval click
    "platforms": ["youtube", "facebook", "instagram", "tiktok"],
    # Conservative per-platform daily caps. CONFIRM against your own app's approved quota.
    "platform_daily_cap": {"youtube": 6, "facebook": 25, "instagram": 25, "tiktok": 15},
    # Un-audited YouTube / TikTok apps can only post private. Raise only after approval.
    "privacy": {"youtube": "private", "tiktok": "SELF_ONLY"},
    "active_hours": [6, 22],              # UTC publishing window
    "max_attempts": 5,
    "dedupe_similarity": 0.8,
    "min_samples": 20,                    # videos per group before learning may act
    "max_weight_step": 0.2,               # a config version may move a weight by at most 20%
    "category_weights": {},
    "duration_weights": {},
    # --- analytics / learning data-quality gates
    "analytics_ages_days": [5, 7, 14, 30],  # dated snapshot points after publication
    "analytics_delay_days": 3,              # official docs: 48-72h latency. Reports end at today - delay (complete days only)
    "analytics_max_seconds": 120,           # wall-clock budget per collection run
    "learning_age_bucket": 7,                # every video is judged at the SAME age
    "learning_max_age_slack_days": 3,        # ... and a late snapshot (age > bucket + slack) is not comparable
    "min_data_coverage": 0.7,                # qualifying / all snapshots in a group (guards survivorship bias)
    "learning_min_new_videos": 20,           # new evidence required before another update
    "learning_cooldown_days": 7,
    "analytics_max_per_run": 50,
    "analytics_retention_min_views": 100,   # only ask for the retention curve when there is something to show
    "learning_min_views": 50,                # per video
    "min_sources": 3,                        # distinct source videos per group (avoid one-sermon bias)
    "max_single_video_view_share": 0.5,      # a group dominated by one video is not trusted
    "learning_objective": "engagement",     # engagement | retention (avg view percentage)
    "discovery_queries": ["sermon", "bible teaching", "christian testimony", "prayer"],
}


def data_dir() -> Path:
    p = Path(os.getenv("SHORTS_DATA_DIR", "data"))
    p.mkdir(parents=True, exist_ok=True)
    return p


def token_dir() -> Path:
    """OAuth tokens live outside the repo by default, mode 0700."""
    p = Path(os.getenv("SHORTS_TOKEN_DIR", str(Path.home() / ".shorts-secrets")))
    p.mkdir(parents=True, exist_ok=True)
    try:
        p.chmod(0o700)
    except OSError:
        pass
    return p
