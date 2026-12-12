#!/usr/bin/env python3
"""beacon bonding transport (original design).

Spreads one UDP flow (e.g. SRT) across several network links.
  sender:   bond.py send --config /etc/beacon/config.json
  receiver: bond.py recv --listen-port 5000 --dest 127.0.0.1:4001

Wire format (big endian): magic u16 'LC', version u8, type u8, session u32, seq u32, payload
  DATA  sender->receiver  seq = 31-bit packet counter
  KEEP  sender->receiver  seq = 0x80000000 | probe counter (liveness + RTT probe)
  ACK   receiver->sender  payload = list of u32 seqs (DATA and KEEP) seen on this path
  REV   receiver->sender  reverse-direction datagrams (SRT ACK/NAK), sent on all live paths
"""
import argparse, collections, json, os, random, select, socket, struct, subprocess, sys, time

MAGIC, VER = 0x4C43, 1
T_DATA, T_ACK, T_KEEP, T_REV = 0, 1, 2, 3
HDR = struct.Struct("!HBBII")
SEQ_MASK = 0x7FFFFFFF
KEEP_FLAG = 0x80000000
SO_BINDTODEVICE = 25
RUN = os.environ.get("BEACON_RUN", "/run/beacon")
LINKS_STATE = os.environ.get("BEACON_LINKS", "/etc/beacon/links.json")  # written by the panel app
mono = time.monotonic


def write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


def pack(t, session, seq, payload=b""):
    return HDR.pack(MAGIC, VER, t, session, seq & 0xFFFFFFFF) + payload


def unpack(buf):
    if len(buf) < HDR.size:
        return None
    m, v, t, sess, seq = HDR.unpack_from(buf)
    if m != MAGIC or v != VER:
        return None
    return t, sess, seq, buf[HDR.size:]


# ----------------------------------------------------------------- sender
class Link:
    def __init__(self, name, iface, bind_ip, remote):
        self.name, self.iface, self.bind_ip, self.remote = name, iface, bind_ip, remote
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setblocking(False)
        if iface:
            self.sock.setsockopt(socket.SOL_SOCKET, SO_BINDTODEVICE, iface.encode())
        if bind_ip:
            self.sock.bind((bind_ip, 0))
        self.rtt = None
        self.window = 32.0
        self.inflight = 0
        self.last_rx = -1e9
        self.sent = self.lost = self.acked = 0
        self.tx_bytes = self.ack_bytes = 0

    @property
    def alive(self):
        return mono() - self.last_rx < 3.0

    def send(self, data):
        try:
            self.sock.sendto(data, self.remote)
            return True
        except OSError:
            return False

    def close(self):
        self.sock.close()


def read_disabled():
    try:
        with open(LINKS_STATE) as f:
            return set(json.load(f).get("disabled", []))
    except (OSError, ValueError):
        return set()


def detect_ifaces():
    out = []
    for name in sorted(os.listdir("/sys/class/net")):
        if name == "lo" or name.startswith(("docker", "veth", "br-", "virbr", "tun", "tap", "wg", "dummy", "sit", "ip6")):
            continue
        try:
            state = open(f"/sys/class/net/{name}/operstate").read().strip()
        except OSError:
            continue
        if state not in ("up", "unknown"):
            continue
        r = subprocess.run(["ip", "-4", "-o", "addr", "show", "dev", name], capture_output=True, text=True)
        if "inet " in r.stdout:
            out.append(name)
    return out


class Sender:
    def __init__(self, cfg):
        b, s = cfg["bonding"], cfg["server"]
        self.cfg = cfg
        self.remote = (socket.gethostbyname(s["host"]), int(s["bond_port"]))
        self.local = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.local.bind(("127.0.0.1", int(b["local_port"])))
        self.local.setblocking(False)
        self.client = None
        self.session = random.getrandbits(32)
        self.seq = 0
        self.probe = 0
        self.links = {}
        self.pending = {}  # raw seq -> (link, t_sent, size)
        self.rseen, self.rorder = set(), collections.deque()
        self.total_sent = self.total_lost = 0

    # -- link management
    def refresh_links(self):
        b = self.cfg["bonding"]
        wanted = {}
        for l in b.get("links") or []:
            wanted[l["name"]] = (l.get("iface"), l.get("bind_ip"))
        if not wanted and b.get("autodetect", True):
            for n in detect_ifaces():
                wanted[n] = (n, None)
        disabled = read_disabled()
        wanted = {n: v for n, v in wanted.items() if n not in disabled}
        for n in list(self.links):
            if n not in wanted:
                self.links.pop(n).close()
        for n, (iface, ip) in wanted.items():
            if n not in self.links:
                try:
                    self.links[n] = Link(n, iface, ip, self.remote)
                except OSError as e:
                    print(f"link {n}: {e}", file=sys.stderr)

    def pick(self):
        ls = list(self.links.values())
        alive = [l for l in ls if l.alive] or ls
        if not alive:
            return None
        return max(alive, key=lambda l: (l.window - l.inflight, -(l.rtt or 1.0)))

    def send_data(self, payload):
        seq = self.seq
        self.seq = (self.seq + 1) & SEQ_MASK
        pkt = pack(T_DATA, self.session, seq, payload)
        tried = set()
        while True:
            l = self.pick()
            if l is None or l.name in tried:
                return
            if l.send(pkt):
                break
            tried.add(l.name)
            l.last_rx = -1e9  # send failure: treat as down until it answers again
        l.sent += 1
        l.inflight += 1
        l.tx_bytes += len(pkt)
        self.total_sent += 1
        self.pending[seq] = (l, mono(), len(pkt))

    def send_keepalives(self):
        for l in self.links.values():
            seq = KEEP_FLAG | (self.probe & SEQ_MASK)
            self.probe += 1
            l.send(pack(T_KEEP, self.session, seq))
            self.pending[seq] = (l, mono(), 0)

    # -- receive paths
    def on_link_packet(self, l, buf):
        p = unpack(buf)
        if not p or p[1] != self.session and p[0] == T_ACK:
            return
        t, sess, seq, payload = p
        l.last_rx = mono()
        if t == T_ACK:
            for i in range(0, len(payload) - 3, 4):
                s = struct.unpack_from("!I", payload, i)[0]
                ent = self.pending.pop(s, None)
                if not ent:
                    continue
                lk, t0, size = ent
                rtt = mono() - t0
                lk.rtt = rtt if lk.rtt is None else 0.8 * lk.rtt + 0.2 * rtt
                lk.inflight = max(0, lk.inflight - 1)
                if size:
                    lk.acked += 1
                    lk.ack_bytes += size
                    if lk.inflight > lk.window * 0.5:  # only grow when actually using the window
                        lk.window = min(2000.0, lk.window + 1.0 / lk.window)
        elif t == T_REV and sess == self.session and self.client:
            if seq in self.rseen:
                return
            self.rseen.add(seq)
            self.rorder.append(seq)
            if len(self.rorder) > 4096:
                self.rseen.discard(self.rorder.popleft())
            self.local.sendto(payload, self.client)

    def expire(self):
        t = mono()
        for seq, (l, t0, size) in list(self.pending.items()):
            if t - t0 > max(1.0, 3 * (l.rtt or 0.3)):
                del self.pending[seq]
                l.inflight = max(0, l.inflight - 1)
                if size:
                    l.lost += 1
                    self.total_lost += 1
                    l.window = max(4.0, l.window * 0.85)

    def status(self, prev):
        t = mono()
        dt = max(t - prev["t"], 1e-3)
        links = []
        for l in self.links.values():
            links.append({
                "name": l.name, "alive": l.alive,
                "rtt_ms": None if l.rtt is None else round(l.rtt * 1000, 1),
                "window": round(l.window, 1), "inflight": l.inflight,
                "tx_kbps": round((l.tx_bytes - prev["tx"].get(l.name, 0)) * 8 / dt / 1000),
                "ack_kbps": round((l.ack_bytes - prev["ack"].get(l.name, 0)) * 8 / dt / 1000),
                "sent": l.sent, "lost": l.lost})
        prev.update(t=t, tx={l.name: l.tx_bytes for l in self.links.values()},
                    ack={l.name: l.ack_bytes for l in self.links.values()})
        write_json(f"{RUN}/bond.json", {
            "role": "sender", "alive_links": sum(1 for l in self.links.values() if l.alive),
            "total_sent": self.total_sent, "total_lost": self.total_lost, "links": links})

    def run(self):
        prev = {"t": mono(), "tx": {}, "ack": {}}
        nxt_refresh = nxt_keep = nxt_stat = nxt_exp = 0.0
        while True:
            t = mono()
            if t >= nxt_refresh:
                self.refresh_links(); nxt_refresh = t + 2
            if t >= nxt_keep:
                self.send_keepalives(); nxt_keep = t + 1
            if t >= nxt_exp:
                self.expire(); nxt_exp = t + 0.1
            if t >= nxt_stat:
                self.status(prev); nxt_stat = t + 1
            socks = [self.local] + [l.sock for l in self.links.values()]
            rd, _, _ = select.select(socks, [], [], 0.02)
            for s in rd:
                for _ in range(64):
                    try:
                        data, addr = s.recvfrom(65535)
                    except (BlockingIOError, OSError):
                        break
                    if s is self.local:
                        self.client = addr
                        self.send_data(data)
                    else:
                        l = next((x for x in self.links.values() if x.sock is s), None)
                        if l:
                            self.on_link_packet(l, data)


# --------------------------------------------------------------- receiver
class Session:
    def __init__(self, dest):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setblocking(False)
        self.dest = dest
        self.peers = {}
        self.acks = collections.defaultdict(list)
        self.next = None
        self.buf = {}
        self.rseq = 0
        self.last = mono()


class Receiver:
    def __init__(self, port, dest, reorder_ms):
        self.listen = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.listen.bind(("0.0.0.0", port))
        self.listen.setblocking(False)
        self.dest, self.hold = dest, reorder_ms / 1000.0
        self.sessions = {}
        self.fwd = 0

    def deliver(self, s, seq, payload):
        if s.next is None:
            s.next = seq
        diff = (seq - s.next) & SEQ_MASK
        if diff >= 0x40000000:  # late packet, past the gap: forward anyway, SRT copes
            s.sock.sendto(payload, s.dest); self.fwd += 1
            return
        s.buf[seq] = (payload, mono())
        self.drain(s)

    def drain(self, s, force=False):
        while True:
            if s.next in s.buf:
                payload, _ = s.buf.pop(s.next)
                s.sock.sendto(payload, s.dest); self.fwd += 1
                s.next = (s.next + 1) & SEQ_MASK
            elif s.buf and (force or len(s.buf) > 2048 or
                            mono() - min(v[1] for v in s.buf.values()) > self.hold):
                s.next = min(s.buf, key=lambda q: (q - s.next) & SEQ_MASK)  # skip the gap
                force = False
            else:
                return

    def on_listen(self, data, addr):
        p = unpack(data)
        if not p:
            return
        t, sid, seq, payload = p
        if t not in (T_DATA, T_KEEP):
            return
        s = self.sessions.get(sid)
        if s is None:
            s = self.sessions[sid] = Session(self.dest)
            print(f"session {sid:08x} from {addr[0]}", flush=True)
        s.peers[addr] = s.last = mono()
        s.acks[addr].append(seq)
        if t == T_DATA:
            self.deliver(s, seq & SEQ_MASK, payload)

    def flush(self):
        for s in self.sessions.values():
            for addr, seqs in s.acks.items():
                for i in range(0, len(seqs), 300):
                    chunk = seqs[i:i + 300]
                    self.listen.sendto(pack(T_ACK, sid_of(self, s), 0, struct.pack(f"!{len(chunk)}I", *chunk)), addr)
            s.acks.clear()

    def run(self):
        nxt = 0.0
        while True:
            socks = [self.listen] + [s.sock for s in self.sessions.values()]
            rd, _, _ = select.select(socks, [], [], 0.01)
            for sk in rd:
                for _ in range(64):
                    try:
                        data, addr = sk.recvfrom(65535)
                    except (BlockingIOError, OSError):
                        break
                    if sk is self.listen:
                        self.on_listen(data, addr)
                    else:
                        for sid, s in self.sessions.items():
                            if s.sock is sk:
                                s.rseq = (s.rseq + 1) & 0xFFFFFFFF
                                pkt = pack(T_REV, sid, s.rseq, data)
                                for a, seen in s.peers.items():
                                    if mono() - seen < 5:
                                        self.listen.sendto(pkt, a)
            self.flush()
            t = mono()
            for s in self.sessions.values():
                self.drain(s)
            if t >= nxt:
                nxt = t + 1
                for sid in [k for k, s in self.sessions.items() if t - s.last > 30]:
                    self.sessions.pop(sid).sock.close()
                write_json(f"{RUN}/bond.json", {"role": "receiver", "sessions": len(self.sessions),
                                                 "forwarded": self.fwd})


def sid_of(rx, sess):
    for k, v in rx.sessions.items():
        if v is sess:
            return k
    return 0


def main():
    global RUN
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="mode", required=True)
    a = sub.add_parser("send"); a.add_argument("--config", default="/etc/beacon/config.json")
    b = sub.add_parser("recv")
    b.add_argument("--listen-port", type=int, default=5000)
    b.add_argument("--dest", default="127.0.0.1:4001")
    b.add_argument("--reorder-ms", type=int, default=40)
    b.add_argument("--run-dir", default=RUN)
    args = ap.parse_args()
    if args.mode == "send":
        while True:  # idle until configured and enabled
            cfg = json.load(open(args.config))
            if cfg["bonding"].get("enabled") and cfg["server"].get("host"):
                break
            write_json(f"{RUN}/bond.json", {"role": "sender", "idle": True, "links": []})
            time.sleep(3)
        Sender(cfg).run()
    else:
        RUN = args.run_dir
        h, p = args.dest.rsplit(":", 1)
        Receiver(args.listen_port, (h, int(p)), args.reorder_ms).run()


if __name__ == "__main__":
    main()
