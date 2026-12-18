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
