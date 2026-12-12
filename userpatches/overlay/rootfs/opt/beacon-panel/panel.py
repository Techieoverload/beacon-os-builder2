#!/usr/bin/env python3
"""Beacon Panel: separate control-panel app for Beacon OS (links, modems, LAN, Wi-Fi).

Talks to the core only through files: reads /run/beacon/*.json, writes /etc/beacon/links.json
({"disabled": ["wwan1", ...]}), which the bonding transport re-reads every couple of seconds.
Uses ModemManager (mmcli) and NetworkManager (nmcli). Stdlib only. Owns first-run setup: the first visitor
creates the admin password (stored as a PBKDF2 hash in /etc/beacon/admin.hash, shared with the settings UI).
"""
import base64, hashlib, hmac, json, os, re, secrets, subprocess, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

RUN = os.environ.get("BEACON_RUN", "/run/beacon")
ETC = os.environ.get("BEACON_ETC", "/etc/beacon")
LINKS = os.environ.get("BEACON_LINKS", f"{ETC}/links.json")
HASHFILE = os.path.join(ETC, "admin.hash")
CONFIG = os.environ.get("BEACON_CONFIG", f"{ETC}/config.json")
MARKER = os.path.join(ETC, "default-password")  # present while the factory admin/admin password is unchanged
HERE = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("BEACON_PANEL_PORT", "80"))
SKIP = ("lo", "docker", "veth", "br-", "virbr", "tun", "tap", "wg", "dummy", "sit", "ip6")
USB_DRIVERS = {"rndis_host", "cdc_ether", "cdc_ncm", "ipheth"}


def sh(cmd, timeout=6):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.stdout, r.stderr, r.returncode
    except (OSError, subprocess.TimeoutExpired):
        return "", "command unavailable", 127


def jload(text):
    try:
        return json.loads(text)
    except ValueError:
        return {}


def read_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


_ok = {}  # sha256(Authorization header) -> expiry


def have_password():
    return os.path.exists(HASHFILE)


def pw_hash(pw, iters=100_000):
    salt = secrets.token_bytes(16)
    return f"{iters}${salt.hex()}${hashlib.pbkdf2_hmac('sha256', pw.encode(), salt, iters).hex()}"


def pw_check(pw, stored):
    try:
        it, salt, h = stored.split("$")
        d = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), int(it))
        return hmac.compare_digest(d.hex(), h)
    except (ValueError, TypeError):
        return False


def create_password(pw):
    if have_password():
        raise PermissionError("already set up")
    if len(pw) < 8:
        raise ValueError("Password must be at least 8 characters")
    os.makedirs(ETC, exist_ok=True)
    fd = os.open(HASHFILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(pw_hash(pw) + "\n")


def change_password(current, new, also_system):
    if not pw_check(current, open(HASHFILE).read().strip()):
        raise ValueError("Current password is wrong")
    if len(new) < 8:
        raise ValueError("New password must be at least 8 characters")
    if "\n" in new or "\r" in new:
        raise ValueError("Password cannot contain line breaks")
    tmp = HASHFILE + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(pw_hash(new) + "\n")
    os.replace(tmp, HASHFILE)
    try:
        os.remove(MARKER)
    except OSError:
        pass
    _ok.clear()
    if also_system:
        r = subprocess.run(["chpasswd"], input=f"admin:{new}\n", text=True, capture_output=True)
        if r.returncode != 0:
            raise ValueError("Panel password changed, but the device login could not be updated: " + r.stderr.strip())


# ---------------------------------------------------------------- modems
_mcache = {"t": 0.0, "data": {}}
_mlock = threading.Lock()


def modems():
    with _mlock:
        if time.time() - _mcache["t"] < 4:
            return _mcache["data"]
        out = {}
        for path in jload(sh(["mmcli", "-L", "-J"])[0]).get("modem-list", []):
            idx = path.rsplit("/", 1)[-1]
            m = jload(sh(["mmcli", "-m", idx, "-J"])[0]).get("modem", {})
            g, t = m.get("generic", {}), m.get("3gpp", {})
            net = next((p.split()[0] for p in g.get("ports", []) if "(net)" in p), None)
            try:
                sig = int(g.get("signal-quality", {}).get("value"))
            except (TypeError, ValueError):
                sig = None
            techs = g.get("access-technologies") or []
            key = net or f"modem{idx}"
            apn = sh(["nmcli", "-g", "gsm.apn", "connection", "show", f"beacon-{key}"])[0].strip()
            out[key] = {
                "model": " ".join(x for x in (g.get("manufacturer"), g.get("model")) if x),
                "state": g.get("state"), "signal": sig,
                "tech": "/".join(techs) if isinstance(techs, list) else str(techs),
                "operator": t.get("operator-name") or None,
                "registration": t.get("registration-state") or None,
                "port": g.get("primary-port"), "sim": (g.get("sim") or "").rsplit("/", 1)[-1] or None,
                "unlock": g.get("unlock-required") if g.get("unlock-required") not in (None, "--", "none") else None,
                "apn": apn or None}
        _mcache.update(t=time.time(), data=out)
        return out


# ------------------------------------------------------------ interfaces
def kind_of(name, modem_nets):
    if name in modem_nets or name.startswith("wwan"):
        return "modem"
    if os.path.isdir(f"/sys/class/net/{name}/wireless"):
        return "wifi"
    drv = os.path.basename(os.path.realpath(f"/sys/class/net/{name}/device/driver"))
    return "usb" if drv in USB_DRIVERS else "lan"


def ipv4_map():
    out = {}
    for line in sh(["ip", "-4", "-o", "addr", "show"])[0].splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[2] == "inet":
            out.setdefault(parts[1], parts[3])
    return out


def disabled_set():
    return set(read_json(LINKS).get("disabled", []))


def link_list():
    mdm, ips, dis = modems(), ipv4_map(), disabled_set()
    bond = {l["name"]: l for l in read_json(f"{RUN}/bond.json").get("links", [])}
    items = []
    for name in sorted(os.listdir("/sys/class/net")):
        if name == "lo" or name.startswith(SKIP):
            continue
        try:
            state = open(f"/sys/class/net/{name}/operstate").read().strip()
        except OSError:
            state = "unknown"
        b = bond.get(name, {})
        items.append({
            "name": name, "kind": kind_of(name, mdm), "state": state, "ip": ips.get(name),
            "enabled": name not in dis, "modem": mdm.get(name),
            "alive": b.get("alive"), "rtt_ms": b.get("rtt_ms"),
            "tx_kbps": b.get("tx_kbps"), "ack_kbps": b.get("ack_kbps"), "lost": b.get("lost")})
    order = {"lan": 0, "modem": 1, "usb": 2, "wifi": 3}
    items.sort(key=lambda i: (order.get(i["kind"], 9), i["name"]))
    return items


def set_link(name, enabled):
    if name not in os.listdir("/sys/class/net"):
        raise ValueError("unknown interface")
    dis = disabled_set()
    (dis.discard if enabled else dis.add)(name)
    os.makedirs(os.path.dirname(LINKS), exist_ok=True)
    tmp = LINKS + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"disabled": sorted(dis)}, f)
    os.replace(tmp, LINKS)


# ------------------------------------------------------- modem settings
def modem_for(name):
    m = modems().get(name)
    if not m:
        raise ValueError("unknown modem")
    return m


def set_apn(name, apn, user, pw):
    m = modem_for(name)
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,63}", apn):
        raise ValueError("APN may only contain letters, digits, dot, dash and underscore")
    if len(user) > 64 or len(pw) > 64:
        raise ValueError("Username/password too long")
    if not m.get("port"):
        raise ValueError("Modem control port not found")
    con = f"beacon-{name}"
    names = sh(["nmcli", "-t", "-f", "NAME", "connection", "show"])[0].split("\n")
    if con in names:
        cmd = ["nmcli", "connection", "modify", con, "gsm.apn", apn, "gsm.username", user, "gsm.password", pw]
    else:
        cmd = ["nmcli", "connection", "add", "type", "gsm", "ifname", m["port"], "con-name", con,
               "apn", apn, "connection.autoconnect", "yes"]
        if user:
            cmd += ["gsm.username", user]
        if pw:
            cmd += ["gsm.password", pw]
    out, err, rc = sh(cmd, timeout=20)
    if rc != 0:
        raise ValueError((err or out).strip() or "could not save APN")
    out, err, rc = sh(["nmcli", "connection", "up", con], timeout=60)
    _mcache["t"] = 0
    if rc != 0:
        raise ValueError("APN saved, but the modem did not connect: " + ((err or out).strip() or "unknown error"))


def sim_unlock(name, pin):
    m = modem_for(name)
    if not re.fullmatch(r"\d{4,8}", pin):
        raise ValueError("PIN must be 4 to 8 digits")
    if not m.get("sim"):
        raise ValueError("No SIM detected")
    out, err, rc = sh(["mmcli", "-i", m["sim"], f"--pin={pin}"])
    _mcache["t"] = 0
    if rc != 0:
        raise ValueError((err or out).strip() or "PIN rejected")


# ----------------------------------------------------------------- wi-fi
def wifi_list():
    out = sh(["nmcli", "-t", "-f", "IN-USE,SSID,SIGNAL,SECURITY", "dev", "wifi", "list"])[0]
    nets, seen = [], set()
    for line in out.splitlines():
        f = [x.replace("\\:", ":") for x in re.split(r"(?<!\\):", line)]
        if len(f) < 4 or not f[1] or f[1] in seen:
            continue
        seen.add(f[1])
        nets.append({"ssid": f[1], "signal": int(f[2] or 0), "secured": f[3] not in ("", "--"),
                     "active": f[0] == "*"})
    return sorted(nets, key=lambda n: (not n["active"], -n["signal"]))


def wifi_connect(ssid, password):
    if not 1 <= len(ssid) <= 32:
        raise ValueError("SSID must be 1-32 characters")
    cmd = ["nmcli", "dev", "wifi", "connect", ssid]
    if password:
        cmd += ["password", password]
    out, err, rc = sh(cmd, timeout=40)
    if rc != 0:
        raise ValueError((err or out).strip() or "connection failed")


# ------------------------------------------------------------------ http
class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def authed(self):
        if not have_password():
            self.send(403, json.dumps({"error": "setup required"}))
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
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/" and not have_password():  # first run: no login yet, show setup page
            return self.send(200, open(os.path.join(HERE, "setup.html"), "rb").read(), "text/html; charset=utf-8")
        if not self.authed():
            return
        if self.path == "/":
            self.send(200, open(os.path.join(HERE, "index.html"), "rb").read(), "text/html; charset=utf-8")
        elif self.path == "/api/links":
            bond = read_json(f"{RUN}/bond.json")
            self.send(200, json.dumps({"stream": read_json(f"{RUN}/stream.json"),
                                       "alive_links": bond.get("alive_links"), "links": link_list(),
                                       "settings_port": read_json(CONFIG).get("ui", {}).get("port", 8080),
                                       "default_password": os.path.exists(MARKER)}))
        elif self.path == "/api/wifi":
            self.send(200, json.dumps(wifi_list()))
        else:
            self.send(404, "not found", "text/plain")

    def do_POST(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
            if self.path == "/api/setup":  # only works until the first password exists
                create_password(str(body.get("password", "")))
                return self.send(200, "{}")
            if not self.authed():
                return
            if self.path == "/api/link":
                set_link(str(body["name"]), bool(body["enabled"]))
            elif self.path == "/api/password":
                change_password(str(body["current"]), str(body["new"]), bool(body.get("system", False)))
            elif self.path == "/api/modem/apn":
                set_apn(str(body["name"]), str(body["apn"]), str(body.get("user", "")), str(body.get("password", "")))
            elif self.path == "/api/modem/pin":
                sim_unlock(str(body["name"]), str(body["pin"]))
            elif self.path == "/api/wifi/scan":
                sh(["nmcli", "dev", "wifi", "rescan"])
            elif self.path == "/api/wifi/connect":
                wifi_connect(str(body["ssid"]), str(body.get("password", "")))
            else:
                return self.send(404, "not found", "text/plain")
            self.send(200, "{}")
        except PermissionError as e:
            self.send(403, json.dumps({"error": str(e)}))
        except (ValueError, KeyError) as e:
            self.send(400, json.dumps({"error": str(e)}))


def main():
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), H)
    srv.serve_forever()


if __name__ == "__main__":
    main()
