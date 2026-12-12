#!/usr/bin/env python3
"""beacon web UI: status + settings. Stdlib only. HTTP Basic auth, user 'admin'."""
import base64, hashlib, hmac, json, os, subprocess, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CFG = os.environ.get("BEACON_CONFIG", "/etc/beacon/config.json")
RUN = os.environ.get("BEACON_RUN", "/run/beacon")
HASHFILE = os.path.join(os.path.dirname(CFG), "admin.hash")  # created by the panel's first-run setup
CHOICES = {"video.codec": {"h264", "h265"}, "video.input": {"raw", "mjpeg", "test"}}
_ok = {}  # sha256(Authorization header) -> expiry, avoids re-hashing on every poll
FIELDS = {  # dotted key -> label
    "server.host": "Server host", "server.bond_port": "Bonding port", "server.srt_port": "SRT port (no bonding)",
    "server.srt_latency_ms": "SRT latency (ms)", "server.streamid": "SRT stream ID",
    "bonding.enabled": "Bonding enabled",
    "video.input": "Input (raw / mjpeg / test)", "video.source": "Video device",
    "video.width": "Width", "video.height": "Height", "video.fps": "FPS", "video.codec": "Codec (h264 / h265)", "video.allow_h265": "Allow H.265 (check codec licensing first)",
    "video.min_kbps": "Min bitrate (kbps)", "video.max_kbps": "Max bitrate (kbps)", "video.start_kbps": "Start bitrate (kbps)",
    "audio.enabled": "Audio enabled", "audio.device": "Audio device", "audio.kbps": "Audio kbps"}


def load():
    with open(CFG) as f:
        return json.load(f)


def save(cfg):
    tmp = CFG + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cfg, f, indent=2)
    os.replace(tmp, CFG)


def pw_check(pw, stored):
    try:
        it, salt, h = stored.split("$")
        d = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), int(it))
        return hmac.compare_digest(d.hex(), h)
    except (ValueError, TypeError):
        return False


def jread(name):
    try:
        return json.load(open(os.path.join(RUN, name)))
    except (OSError, ValueError):
        return {}


def coerce(old, new):
    if isinstance(old, bool):
        return new in (True, "true", "1", 1, "on")
    if isinstance(old, int):
        return int(new)
    return str(new)


PAGE = """<!doctype html><meta name=viewport content="width=device-width,initial-scale=1"><title>Beacon OS</title>
<style>body{font:15px system-ui;margin:1rem auto;max-width:640px;padding:0 1rem}fieldset{margin:1rem 0}
label{display:block;margin:.4rem 0}input{width:100%;padding:.4rem;box-sizing:border-box}
input[type=checkbox]{width:auto}table{width:100%;border-collapse:collapse}td,th{padding:.2rem .4rem;text-align:left}
button{padding:.5rem 1rem;margin-right:.5rem}.ok{color:#0a0}.bad{color:#c00}</style>
<h2>Beacon OS · Stream settings</h2><p><a id=panel href="#">← Control panel</a></p><div id=st>loading…</div><form id=f><fieldset><legend>Settings</legend><div id=fields></div></fieldset>
<button type=submit>Save &amp; restart stream</button><button type=button onclick="act('restart')">Restart</button></form>
<script>
const F=%FIELDS%;let cfg={};
const g=(o,k)=>k.split('.').reduce((a,b)=>a&&a[b],o);
async function loadCfg(){cfg=await (await fetch('/api/config')).json();
 document.getElementById('fields').innerHTML=Object.entries(F).map(([k,l])=>{const v=g(cfg,k);
 return typeof v==='boolean'?`<label><input type=checkbox name="${k}" ${v?'checked':''}> ${l}</label>`
 :`<label>${l}<input name="${k}" value="${String(v).replace(/"/g,'&quot;')}"></label>`}).join('')}
async function poll(){const s=await (await fetch('/api/status')).json();const t=s.stream||{},b=s.bond||{};
 document.getElementById('st').innerHTML=`<p>State: <b class=${t.state==='streaming'?'ok':'bad'}>${t.state||'?'}</b>
 · ${t.bitrate_kbps||0} kbps · loss ${t.loss_pct||0}% · RTT ${t.rtt_ms||0} ms · up ${t.uptime_s||0}s</p>
 ${t.error?`<p class=bad>${t.error}</p>`:''}
 <table><tr><th>Link<th>Up<th>RTT<th>Send kbps<th>Acked kbps<th>Lost</tr>
 ${(b.links||[]).map(l=>`<tr><td>${l.name}<td class=${l.alive?'ok':'bad'}>${l.alive?'●':'○'}<td>${l.rtt_ms??'-'}<td>${l.tx_kbps}<td>${l.ack_kbps}<td>${l.lost}</tr>`).join('')}</table>`}
document.getElementById('f').onsubmit=async e=>{e.preventDefault();const d={};
 for(const el of document.querySelectorAll('#fields input'))d[el.name]=el.type==='checkbox'?el.checked:el.value;
 const r=await fetch('/api/config',{method:'POST',body:JSON.stringify(d)});alert(r.ok?'Saved':'Error: '+await r.text())};
async function act(a){await fetch('/api/'+a,{method:'POST'})}
document.getElementById('panel').href=location.protocol+'//'+location.hostname+'/';loadCfg();poll();setInterval(poll,2000);
</script>"""


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def authed(self):
        if not os.path.exists(HASHFILE):
            self.send(503, "<p>Setup not finished. Open the Beacon control panel (port 80) and create the admin password first.</p>", "text/html")
            return False
        h = self.headers.get("Authorization", "")
        key = hashlib.sha256(h.encode()).hexdigest()
        if _ok.get(key, 0) > time.time():
            return True
        if h.startswith("Basic "):
            try:
                user, _, pw = base64.b64decode(h[6:]).decode().partition(":")
                if user == "admin" and pw_check(pw, open(HASHFILE).read().strip()):
                    _ok[key] = time.time() + 60
                    return True
            except Exception:
                pass
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="Beacon OS"')
        self.end_headers()
        return False

    def send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self.authed():
            return
        if self.path == "/":
            self.send(200, PAGE.replace("%FIELDS%", json.dumps(FIELDS)), "text/html")
        elif self.path == "/api/status":
            self.send(200, json.dumps({"stream": jread("stream.json"), "bond": jread("bond.json")}))
        elif self.path == "/api/config":
            self.send(200, json.dumps(load()))
        else:
            self.send(404, "not found", "text/plain")

    def do_POST(self):
        if not self.authed():
            return
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b""
        if self.path == "/api/config":
            try:
                cfg, new = load(), json.loads(body)
                for k, val in new.items():
                    if k not in FIELDS:
                        continue
                    if k in CHOICES and val not in CHOICES[k]:
                        raise ValueError(f"{k} must be one of {sorted(CHOICES[k])}")
                    sec, key = k.split(".")
                    cfg[sec][key] = coerce(cfg[sec][key], val)
                save(cfg)
            except Exception as e:
                return self.send(400, str(e), "text/plain")
            subprocess.Popen(["systemctl", "restart", "beacon-bond", "beacon-stream"])
            self.send(200, "{}")
        elif self.path == "/api/restart":
            subprocess.Popen(["systemctl", "restart", "beacon-bond", "beacon-stream"])
            self.send(200, "{}")
        else:
            self.send(404, "not found", "text/plain")


def main():
    srv = ThreadingHTTPServer(("0.0.0.0", int(load()["ui"]["port"])), H)
    srv.serve_forever()


if __name__ == "__main__":
    main()
