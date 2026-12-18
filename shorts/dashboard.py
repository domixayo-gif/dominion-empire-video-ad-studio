"""Token-protected control dashboard (stdlib http.server). Binds to 127.0.0.1 unless told otherwise."""
import hmac
import json
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import learning, oauth
from .publishers.base import Tokens

PAGE = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>Shorts Control</title><style>body{font:14px system-ui;margin:20px;max-width:1100px}
.g{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:8px}.c{border:1px solid #ccc;border-radius:8px;padding:8px}
.c b{font-size:22px;display:block}button{margin:2px;padding:6px 10px}table{border-collapse:collapse;width:100%}td,th{border-bottom:1px solid #ddd;padding:4px;text-align:left}
.bad{color:#b00}.ok{color:#080}</style>
<h2>Christian Shorts — Control</h2><div id=ctl></div><h3>Today</h3><div class=g id=s></div>
<h3>Platforms</h3><table id=p></table><h3>Health</h3><pre id=h></pre>
<h3>Sources &amp; permissions</h3><table id=src></table><h3>Recent videos</h3><table id=vid></table>
<h3>Analytics (min sample size enforced)</h3><pre id=an></pre><h3>Alerts</h3><pre id=nt></pre>
<script>
let T=sessionStorage.t||(sessionStorage.t=prompt('Dashboard token')); document.cookie='t='+T+';path=/;SameSite=Strict';
const H={'X-Token':T};const get=u=>fetch(u,{headers:H}).then(r=>r.json());
const post=(a,x={})=>fetch('/api/control',{method:'POST',headers:H,body:JSON.stringify({action:a,...x})}).then(load);
function esc(s){return String(s??'').replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]))}
async function load(){const s=await get('/api/status');
ctl.innerHTML=['start','stop','pause','resume','retry'].map(a=>`<button onclick="post('${a}')">${a}</button>`).join('')+
` target <input id=tg size=4 value=${s.target}><button onclick="post('set_target',{value:+tg.value})">set</button> ${s.stopped?'<b class=bad>STOPPED</b>':s.paused?'<b class=bad>PAUSED</b>':'<b class=ok>RUNNING</b>'}`;
const k={sources_discovered:'Sources',sources_pending_approval:'Pending approval',generated_today:'Generated today',approved_today:'Approved today',published_today:'Published today',queue_waiting:'Waiting',failed_jobs:'Failed'};
s_=Object.entries(k).map(([a,b])=>`<div class=c>${b}<b>${s[a]}</b></div>`).join('')+`<div class=c>Progress<b>${s.approved_today}/${s.target}</b></div>`;document.getElementById('s').innerHTML=s_;
p.innerHTML='<tr><th>Platform<th>Account<th>Analytics<th>Scheduled<th>Published<th>Failed<th>Reconnect<th></tr>'+Object.entries(s.platforms).map(([n,v])=>
`<tr><td>${n}<td class=${v.connected?'ok':'bad'}>${v.connected?'connected':'not connected'}<td>${s.analytics[n].available?'available':'unavailable'}<td>${v.scheduled}<td>${v.published}<td>${v.failed}<td>${v.needs_reconnect}<td>`+
(v.connected?`<button onclick="post('disconnect',{platform:'${n}'})">disconnect</button>`:`<a href="/oauth/start/${n=='facebook'||n=='instagram'?'meta':n}">connect</a>`)).join('');
h.textContent=JSON.stringify(await get('/api/health'),null,1);
const so=await get('/api/sources');src.innerHTML='<tr><th>Title<th>Licence<th>Owner<th>Status<th>Evidence<th></tr>'+so.map(r=>`<tr><td><a href="${esc(r.url)}" target=_blank>${esc(r.title||r.url)}</a><td>${esc(r.license)}<td>${esc(r.owner)}<td>${r.status}${r.error?' <span class=bad>'+esc(r.error)+'</span>':''}<td>${esc(r.evidence)}<td>`+
(r.status=='pending'?`<button onclick="post('approve_source',{id:${r.id}})">approve</button><button onclick="post('reject_source',{id:${r.id}})">reject</button>`:'')).join('');
const v=await get('/api/videos');vid.innerHTML='<tr><th>#<th>Hook<th>Cat<th>Dur<th>State<th>QA</tr>'+v.map(r=>`<tr><td>${r.id}<td>${esc(r.hook)}<td>${r.category}<td>${(r.duration||0).toFixed(0)}s<td>${r.state}<td>${esc(r.qa_notes)}`).join('');
an.textContent=JSON.stringify(await get('/api/analytics'),null,1);nt.textContent=(await get('/api/notifications')).map(n=>new Date(n.created*1e3).toISOString()+' '+n.message).join('\\n')}
load();setInterval(load,15000);
</script>"""


def make_server(manager, host="127.0.0.1", port=8080, token=None, base_url=None):
    token = token or os.environ.get("SHORTS_DASH_TOKEN")
    if not token or len(token) < 16:
        raise RuntimeError("Set SHORTS_DASH_TOKEN (>=16 chars) to protect the dashboard")
    store = manager.store

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _authed(self):
            cookie = dict(c.strip().split("=", 1) for c in self.headers.get("Cookie", "").split(";") if "=" in c)
            given = self.headers.get("X-Token") or cookie.get("t", "")
            return hmac.compare_digest(given, token)

        def _send(self, code, body, ctype="application/json"):
            data = body if isinstance(body, bytes) else (body if isinstance(body, str) else json.dumps(body, default=str)).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            u = urlparse(self.path)
            if u.path == "/":
                return self._send(200, PAGE, "text/html; charset=utf-8")
            if u.path == "/health":  # unauthenticated liveness for process supervisors
                return self._send(200, {"ok": True})
            if not self._authed():
                return self._send(401, {"error": "unauthorized"})
            if u.path == "/api/status":
                return self._send(200, manager.status())
            if u.path == "/api/health":
                return self._send(200, manager.health())
            if u.path == "/api/sources":
                return self._send(200, store.all("SELECT * FROM sources ORDER BY id DESC LIMIT 200"))
            if u.path == "/api/videos":
                return self._send(200, store.all("SELECT id,hook,category,duration,state,qa_notes FROM videos ORDER BY id DESC LIMIT 100"))
            if u.path == "/api/analytics":
                ev = learning.evaluate(store)
                return self._send(200, {"learning_ready": ev["ready"], "blocked_reasons": ev["reasons"][:20],
                                        "report": ev["report"], "platform_analytics": ev["platforms"],
                                        "youtube": manager.status()["analytics"]["youtube_status"]})
            if u.path == "/api/notifications":
                return self._send(200, store.all("SELECT * FROM notifications ORDER BY id DESC LIMIT 50"))
            if u.path.startswith("/oauth/start/"):
                prov = u.path.rsplit("/", 1)[1]
                if prov not in oauth.PROVIDERS:
                    return self._send(404, {"error": "unknown provider"})
                self.send_response(302)
                self.send_header("Location", oauth.start_url(prov, (base_url or f"http://{host}:{port}") + "/oauth/callback"))
                self.end_headers()
                return
            if u.path == "/oauth/callback":
                q = parse_qs(u.query)
                try:
                    prov = oauth.finish(q["state"][0], q["code"][0], (base_url or f"http://{host}:{port}") + "/oauth/callback")
                except Exception as e:  # noqa: BLE001
                    return self._send(400, {"error": str(e)})
                return self._send(200, f"<p>{prov} connected. <a href=/>Back</a>", "text/html")
            self._send(404, {"error": "not found"})

        def do_POST(self):
            if not self._authed():
                return self._send(401, {"error": "unauthorized"})
            if urlparse(self.path).path != "/api/control":
                return self._send(404, {"error": "not found"})
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0)) or 0) or b"{}")
            ok, msg = control(manager, body)
            self._send(200 if ok else 400, {"ok": ok, "message": msg})

    return ThreadingHTTPServer((host, port), H)


def control(manager, body):
    s, a = manager.store, body.get("action")
    if a == "start":
        s.put("stopped", 0); s.put("paused", 0)
    elif a == "stop":
        s.put("stopped", 1)
    elif a == "pause":
        s.put("paused", 1)
    elif a == "resume":
        s.put("paused", 0)
    elif a == "retry":
        s.retry_failed()
    elif a == "set_target":
        v = int(body["value"])
        if not 0 <= v <= 1000:
            return False, "target must be 0-1000"
        s.set_config({"daily_target": v}, "dashboard: daily target")
    elif a in ("approve_source", "reject_source"):
        s.q("UPDATE sources SET status=? WHERE id=?", ("approved" if a == "approve_source" else "rejected", int(body["id"])))
    elif a == "disconnect":
        Tokens(body["platform"]).delete()
    else:
        return False, f"unknown action {a}"
    return True, "ok"
