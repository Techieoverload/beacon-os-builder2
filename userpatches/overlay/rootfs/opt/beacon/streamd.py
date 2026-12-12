#!/usr/bin/env python3
"""beacon encoder daemon: capture -> hardware encode -> MPEG-TS -> SRT, with adaptive bitrate."""
import json, os, signal, sys, time, urllib.parse
import gi
gi.require_version("Gst", "1.0")
from gi.repository import Gst, GLib

CFG = os.environ.get("BEACON_CONFIG", "/etc/beacon/config.json")
RUN = os.environ.get("BEACON_RUN", "/run/beacon")


def write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


def read_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def build_pipeline(cfg, start_kbps):
    v, a, s, b = cfg["video"], cfg["audio"], cfg["server"], cfg["bonding"]
    w, h, fps = int(v["width"]), int(v["height"]), int(v["fps"])
    gop = max(1, int(fps * float(v.get("gop_seconds", 2))))
    if v["input"] == "test":
        src = f"videotestsrc is-live=true pattern=ball ! video/x-raw,width={w},height={h},framerate={fps}/1"
    elif v["input"] == "mjpeg":
        src = f"v4l2src device={v['source']} ! image/jpeg,width={w},height={h},framerate={fps}/1 ! jpegdec"
    else:
        src = f"v4l2src device={v['source']}"
    conv = (f"videoconvert ! videoscale ! videorate ! "
            f"video/x-raw,format=NV12,width={w},height={h},framerate={fps}/1")
    use_h265 = v.get("codec") == "h265" and bool(v.get("allow_h265", False))  # H.265 is opt-in (codec licensing)
    enc_name = "mpph265enc" if use_h265 else "mpph264enc"
    parse = "h265parse" if use_h265 else "h264parse"
    if v["encoder"] == "x264":  # development fallback, software
        enc = f"x264enc name=venc tune=zerolatency speed-preset=veryfast bitrate={start_kbps} key-int-max={gop}"
    else:
        enc = (f"{enc_name} name=venc rc-mode=cbr bps={start_kbps * 1000} "
               f"bps-max={int(v['max_kbps']) * 1000} bps-min={int(v['min_kbps']) * 1000} "
               f"gop={gop} header-mode=each-idr")
    if b.get("enabled"):
        host, port = "127.0.0.1", int(b["local_port"])
    else:
        host, port = s["host"], int(s["srt_port"])
    q = {"mode": "caller", "latency": str(int(s["srt_latency_ms"]))}
    if s.get("streamid"):
        q["streamid"] = s["streamid"]
    uri = f"srt://{host}:{port}?{urllib.parse.urlencode(q)}"
    desc = (f"{src} ! {conv} ! queue max-size-time=500000000 leaky=downstream ! {enc} ! "
            f"{parse} config-interval=-1 ! queue ! mux. ")
    if a.get("enabled"):
        asrc = "audiotestsrc is-live=true wave=silence" if a["device"] == "test" else f"alsasrc device={a['device']}"
        desc += (f"{asrc} ! audioconvert ! audioresample ! audio/x-raw,rate=48000,channels=2 ! queue ! "
                 f"avenc_aac bitrate={int(a['kbps']) * 1000} ! aacparse ! queue ! mux. ")
    desc += f"mpegtsmux name=mux alignment=7 ! queue ! srtsink name=sink uri=\"{uri}\" sync=false"
    return desc


class Streamer:
    def __init__(self, cfg):
        Gst.init(None)
        self.cfg = cfg
        v = cfg["video"]
        self.min, self.max = int(v["min_kbps"]), int(v["max_kbps"])
        self.cur = int(v["start_kbps"])
        self.clean = 0
        self.hold_until = 0.0
        self.prev = {"sent": 0, "retr": 0, "lost": 0, "bsent": 0}
        self.t0 = time.time()
        self.pipe = Gst.parse_launch(build_pipeline(cfg, self.cur))
        self.venc = self.pipe.get_by_name("venc")
        self.sink = self.pipe.get_by_name("sink")
        bus = self.pipe.get_bus()
        bus.add_signal_watch()
        bus.connect("message::error", self.on_error)
        bus.connect("message::eos", lambda *_: self.quit(1))
        self.loop = GLib.MainLoop()
        self.rc = 0
        self.error = None

    def on_error(self, _bus, msg):
        err, dbg = msg.parse_error()
        self.error = f"{err.message} ({dbg})"
        print("pipeline error:", self.error, file=sys.stderr, flush=True)
        self.quit(1)

    def quit(self, rc=0):
        self.rc = rc
        self.loop.quit()

    def set_bitrate(self, kbps):
        kbps = max(self.min, min(self.max, int(kbps)))
        if kbps == self.cur:
            return
        self.cur = kbps
        enc = self.cfg["video"]["encoder"]
        try:
            if enc == "x264":
                self.venc.set_property("bitrate", kbps)
            else:
                self.venc.set_property("bps", kbps * 1000)
        except Exception as e:  # property not mutable at runtime on this plugin build
            print("bitrate update failed:", e, file=sys.stderr, flush=True)

    def srt_stats(self):
        st = self.sink.get_property("stats")
        out = {}
        if st is None:
            return out
        for k in ("packets-sent", "packets-retransmitted", "packets-sent-lost", "rtt-ms"):
            try:
                val = st.get_value(k)
            except Exception:
                val = None
            if val is not None:
                out[k] = val
        return out

    def tick(self):
        now = time.time()
        srt = self.srt_stats()
        bond = read_json(f"{RUN}/bond.json", {}) or {}
        d_sent = max(0, srt.get("packets-sent", 0) - self.prev["sent"])
        d_retr = max(0, srt.get("packets-retransmitted", 0) - self.prev["retr"])
        d_blost = max(0, bond.get("total_lost", 0) - self.prev["lost"])
        d_bsent = max(0, bond.get("total_sent", 0) - self.prev["bsent"])
        self.prev.update(sent=srt.get("packets-sent", 0), retr=srt.get("packets-retransmitted", 0),
                         lost=bond.get("total_lost", 0), bsent=bond.get("total_sent", 0))
        retr = d_retr / d_sent if d_sent else 0.0
        blost = d_blost / d_bsent if d_bsent else 0.0
        loss = max(retr, blost)
        rtt = srt.get("rtt-ms", 0)
        no_links = self.cfg["bonding"].get("enabled") and bond.get("alive_links", 1) == 0
        if no_links:
            self.set_bitrate(self.min); self.clean = 0; self.hold_until = now + 5
        elif loss > 0.04 or rtt > float(self.cfg["server"]["srt_latency_ms"]) * 0.8:
            self.set_bitrate(self.cur * 0.7); self.clean = 0; self.hold_until = now + 5
        elif loss > 0.015:
            self.set_bitrate(self.cur * 0.92); self.clean = 0; self.hold_until = now + 3
        else:
            self.clean += 1
            if self.clean >= 3 and now > self.hold_until:
                self.set_bitrate(self.cur * 1.06 + 50)
        write_json(f"{RUN}/stream.json", {
            "state": "streaming", "bitrate_kbps": self.cur, "loss_pct": round(loss * 100, 2),
            "codec": "h265" if (self.cfg["video"].get("codec") == "h265" and self.cfg["video"].get("allow_h265")) else "h264",
            "rtt_ms": rtt, "uptime_s": int(now - self.t0), "error": self.error,
            "alive_links": bond.get("alive_links")})
        return True

    def run(self):
        self.pipe.set_state(Gst.State.PLAYING)
        GLib.timeout_add_seconds(1, self.tick)
        for sig in (signal.SIGTERM, signal.SIGINT):
            GLib.unix_signal_add(GLib.PRIORITY_HIGH, sig, self.quit)
        try:
            self.loop.run()
        finally:
            self.pipe.set_state(Gst.State.NULL)
        write_json(f"{RUN}/stream.json", {"state": "stopped", "error": self.error})
        return self.rc


def main():
    while True:  # idle until configured
        cfg = read_json(CFG)
        if cfg and cfg["server"].get("host"):
            break
        write_json(f"{RUN}/stream.json", {"state": "unconfigured"})
        time.sleep(3)
    sys.exit(Streamer(cfg).run())


if __name__ == "__main__":
    main()
