"""python -m shorts <command>"""
import argparse
import json
import os
import sys
import threading
import time

from .config import data_dir
from .dashboard import control, make_server
from .db import Store
from .manager import Manager, Services
from .publishers import default_publishers
from . import learning
from .youtube_analytics import YouTubeAnalytics


def build(path=None):
    store = Store(path or data_dir() / "shorts.db")
    hook = os.getenv("SHORTS_NOTIFY_WEBHOOK")
    notify = None
    if hook:
        import requests
        notify = lambda m: requests.post(hook, json={"text": m}, timeout=10)
    return Manager(store, Services(publishers=default_publishers(), notify_webhook=notify, youtube_analytics=YouTubeAnalytics()))


def _safe(label, fn):
    try:
        return fn()
    except Exception as e:  # noqa: BLE001 - a failing side task must never stop production/publishing
        print(f"{label} error: {type(e).__name__}: {e}", file=sys.stderr, flush=True)


def maintenance(mgr, every=6 * 3600):
    """Slow side tasks. Each step is isolated and its 'last run' stamp is saved even on failure, so a broken
    step can neither crash the loop nor be retried every 30 seconds (which would burn API quota)."""
    now = time.time()
    if now - float(mgr.store.get("last_maintenance", 0) or 0) < every:
        return
    mgr.store.put("last_maintenance", now)
    _safe("metrics", mgr.collect_metrics)
    _safe("analytics", mgr.collect_analytics)
    _safe("learning", lambda: learning.propose_update(mgr.store))


def serve(mgr, host, port, tick=30):
    mgr.store.recover()          # crash recovery before anything else
    srv = make_server(mgr, host, port)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    # Analytics/metrics/learning run in their own thread: a slow or hanging Google call can never delay publishing.
    def side():
        while True:
            if mgr.store.get("stopped") != "1":
                _safe("maintenance", lambda: maintenance(mgr))
            time.sleep(60)
    threading.Thread(target=side, daemon=True).start()
    print(f"dashboard on http://{host}:{port}", flush=True)
    while True:
        mgr.store.put("last_tick", time.time())
        if mgr.store.get("stopped") != "1":
            _safe("tick", mgr.tick)
            _safe("jobs", mgr.run_jobs)
        time.sleep(tick)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="shorts")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve"); s.add_argument("--host", default="127.0.0.1"); s.add_argument("--port", type=int, default=8080)
    a = sub.add_parser("add-source", help="register a source you own / have permission for")
    a.add_argument("url"); a.add_argument("--license", required=True); a.add_argument("--owner", required=True)
    a.add_argument("--title"); a.add_argument("--attribution"); a.add_argument("--evidence", required=True)
    sub.add_parser("status")
    c = sub.add_parser("control"); c.add_argument("action", choices=["start", "stop", "pause", "resume", "retry"])
    sub.add_parser("tick-once")
    args = ap.parse_args(argv)
    mgr = build()
    if args.cmd == "serve":
        serve(mgr, args.host, args.port)
    elif args.cmd == "add-source":
        mgr.store.add_source(args.url, license=args.license, owner=args.owner, title=args.title,
                             attribution=args.attribution, evidence=args.evidence, status="approved")
        print("added (approved): rights evidence recorded")
    elif args.cmd == "status":
        print(json.dumps(mgr.status(), indent=1))
    elif args.cmd == "control":
        print(control(mgr, {"action": args.action}))
    elif args.cmd == "tick-once":
        mgr.store.recover(); mgr.tick(); print(mgr.run_jobs(), "jobs run")


if __name__ == "__main__":
    main()
