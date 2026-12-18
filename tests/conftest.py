import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from shorts.db import Store  # noqa: E402
from shorts.manager import Manager, Services  # noqa: E402

TRANSCRIPT = [  # synthetic speech-like text over a 90s synthetic video
    {"start": 0, "end": 8, "text": "Welcome everyone, let us open in prayer."},
    {"start": 8, "end": 20, "text": "Are you carrying fear today? God says do not fear, for he is with you."},
    {"start": 20, "end": 34, "text": "Isaiah 41:10 reminds us that he will strengthen and help us. Trust him with your hope."},
    {"start": 34, "end": 44, "text": "and because of that we keep going"},
    {"start": 44, "end": 58, "text": "Why does grace matter for your family? Because the cross forgives and redeems every failure."},
    {"start": 58, "end": 72, "text": "You were not saved by works. Salvation is a gift, and you can rest in it today."},
    {"start": 72, "end": 90, "text": "Thank you all for coming tonight and see you next week friends."},
]


@pytest.fixture(scope="session")
def sample_video(tmp_path_factory):
    d = tmp_path_factory.mktemp("media")
    p = d / "sermon.mp4"
    subprocess.run(["ffmpeg", "-y", "-f", "lavfi", "-i", "testsrc=size=1280x720:rate=30:duration=90",
                    "-f", "lavfi", "-i", "sine=frequency=300:duration=90", "-c:v", "libx264", "-preset", "ultrafast",
                    "-c:a", "aac", "-shortest", str(p)], check=True, capture_output=True)
    p.with_suffix(".transcript.json").write_text(json.dumps(TRANSCRIPT))
    return p


class FakePub:
    def __init__(self, name, fail=None):
        self.name, self.calls, self.fail, self._conn = name, [], fail, True

    def connected(self):
        return self._conn

    def publish(self, video, cfg):
        if self.fail:
            raise self.fail
        self.calls.append(video["id"])
        return f"{self.name}-{video['id']}"

    def fetch_metrics(self, rid):
        return {"views": 100, "likes": 10, "comments": 1, "shares": 1}


class Clock:
    t = 1_800_000_000.0 + 10 * 3600  # 10:00 UTC on some day

    def __call__(self):
        return self.t


@pytest.fixture
def env(tmp_path, sample_video):
    store = Store(tmp_path / "t.db")
    clock = Clock()
    pubs = {p: FakePub(p) for p in ("youtube", "facebook", "instagram", "tiktok")}
    svc = Services(publishers=pubs, now=clock, discover=lambda s, c: 0)
    store.set_config({"max_clips_per_source": 2}, "test")
    mgr = Manager(store, svc, out_dir=tmp_path / "out")
    return store, mgr, pubs, clock, sample_video
