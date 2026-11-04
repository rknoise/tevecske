"""
Fájl a TV-re – helyi videófájl lejátszása DLNA-képes TV-n (Philips 58PUS7805 tesztelve).

A program egy kis HTTP szervert futtat a gépen (6881-es port), és DLNA-n
(UPnP AVTransport) megmondja a TV-nek, hogy onnan játssza le a fájlt.

Módok:
  - Eredeti fájl:  a fájl változtatás nélkül megy át (MP4 / MKV / TS, H.264 vagy H.265).
  - Hang átalakítás: a kép marad, a hang AAC lesz (pl. DTS hangú MKV-hoz, AVI-hoz H.264-gyel).
  - Teljes átalakítás: ffmpeg H.264 + AAC MPEG-TS-t készít menet közben (régi AVI, XviD stb.).
Az "Automatikus" mód ffprobe-bal megnézi a fájlt, és ezek közül választ.

Csak a Python standard könyvtárát használja. Az átalakításhoz ffmpeg/ffprobe kell a PATH-on.
"""
import http.server
import json
import os
import re
import select
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape

PORT = 6881
NO_WINDOW = 0x08000000  # CREATE_NO_WINDOW: ne villanjon fel konzolablak az ffmpeg-nél
FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
SETTINGS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fajl_a_tv_re.json")
FFMPEG_LOG = os.path.join(tempfile.gettempdir(), "fajl_a_tv_re_ffmpeg.log")

SSDP_ADDR = ("239.255.255.250", 1900)
RENDERER = "urn:schemas-upnp-org:device:MediaRenderer:1"
DLNA_FLAGS = "DLNA.ORG_FLAGS=01700000000000000000000000000000"
FILE_FEATURES = "DLNA.ORG_OP=01;DLNA.ORG_CI=0;" + DLNA_FLAGS
STREAM_FEATURES = "DLNA.ORG_OP=00;DLNA.ORG_CI=0;" + DLNA_FLAGS

MIME = {
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".mkv": "video/x-matroska",
    ".ts": "video/mp2t", ".m2ts": "video/mp2t", ".mts": "video/mp2t",
}
DIRECT_EXT = set(MIME)
AUDIO_OK = {"aac", "ac3", "eac3", "mp3", "mp2"}
VIDEO_EXT = "*.mp4 *.m4v *.mkv *.avi *.mov *.ts *.m2ts *.mts *.wmv *.webm *.mpg *.mpeg *.flv *.divx"

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # LAN-on nincs proxy


# --------------------------------------------------------------------------- DLNA
class Device:
    def __init__(self, name, maker, avt_type, control_url, host):
        self.name, self.maker, self.avt_type, self.control_url, self.host = name, maker, avt_type, control_url, host

    @property
    def label(self):
        return f"{self.name}  ({self.host})"


def _local_ips():
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    ips.discard("127.0.0.1")
    return ips or {"0.0.0.0"}


def _parse_device(location):
    data = OPENER.open(location, timeout=4).read()
    root = ET.fromstring(data)
    for el in root.iter():
        el.tag = el.tag.split("}")[-1]
    base = root.findtext("URLBase") or location
    for dev in root.iter("device"):
        if "MediaRenderer" not in (dev.findtext("deviceType") or ""):
            continue
        for svc in dev.iter("service"):
            stype = svc.findtext("serviceType") or ""
            if "AVTransport" in stype:
                ctrl = urllib.parse.urljoin(base, (svc.findtext("controlURL") or "").strip())
                return Device((dev.findtext("friendlyName") or "TV").strip(),
                              (dev.findtext("manufacturer") or "").strip(),
                              stype, ctrl, urllib.parse.urlparse(location).hostname)
    return None


def discover(timeout=3.0):
    """DLNA lejátszók (MediaRenderer) keresése SSDP-vel, minden helyi hálózati kártyán."""
    msg = ("M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: \"ssdp:discover\"\r\n"
           f"MX: 2\r\nST: {RENDERER}\r\n\r\n").encode()
    socks = []
    for ip in _local_ips():
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
            if ip != "0.0.0.0":
                s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip))
                s.bind((ip, 0))
            s.setblocking(False)
            for _ in range(2):
                s.sendto(msg, SSDP_ADDR)
            socks.append(s)
        except OSError:
            pass
    locations = set()
    end = time.time() + timeout
    while socks and time.time() < end:
        ready, _, _ = select.select(socks, [], [], 0.3)
        for s in ready:
            try:
                data, _ = s.recvfrom(65507)
            except OSError:
                continue
            m = re.search(rb"(?im)^location:\s*(\S+)", data)
            if m:
                locations.add(m.group(1).decode("ascii", "replace"))
    for s in socks:
        s.close()
    found = {}
    for loc in sorted(locations):
        try:
            d = _parse_device(loc)
        except Exception:
            d = None
        if d:
            found[d.control_url] = d
    return list(found.values())


def soap(dev, action, args, timeout=8):
    inner = "".join(f"<{k}>{escape(str(v))}</{k}>" for k, v in args)
    body = ('<?xml version="1.0" encoding="utf-8"?>'
            '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
            f'<u:{action} xmlns:u="{dev.avt_type}">{inner}</u:{action}>'
            '</s:Body></s:Envelope>').encode("utf-8")
    req = urllib.request.Request(dev.control_url, data=body, method="POST", headers={
        "Content-Type": 'text/xml; charset="utf-8"',
        "SOAPAction": f'"{dev.avt_type}#{action}"',
    })
    try:
        with OPENER.open(req, timeout=timeout) as r:
            return r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        txt = e.read().decode("utf-8", "replace")
        m = re.search(r"<errorDescription>(.*?)</errorDescription>", txt, re.S)
        code = re.search(r"<errorCode>(.*?)</errorCode>", txt, re.S)
        raise RuntimeError(f"{action}: {m.group(1) if m else ''} {code.group(1) if code else e.code}".strip())


def _tag(txt, name):
    m = re.search(rf"<{name}>(.*?)</{name}>", txt or "", re.S)
    return m.group(1).strip() if m else ""


def local_ip_for(host):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((host, 9))
        return s.getsockname()[0]
    finally:
        s.close()


# --------------------------------------------------------------------------- média
def hms_to_s(t):
    try:
        parts = [float(x) for x in (t or "").split(":")]
    except ValueError:
        return 0.0
    s = 0.0
    for p in parts:
        s = s * 60 + p
    return s


def s_to_hms(s):
    s = max(0, int(s))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


class Media:
    def __init__(self, path, mode, vcodec, acodec, encoder, duration=0.0, offset=0.0):
        self.path, self.mode, self.vcodec, self.acodec, self.encoder = path, mode, vcodec, acodec, encoder
        self.duration, self.offset = duration, offset  # offset: átalakított streamnél innen indul az ffmpeg
        self.title = os.path.basename(path)
        ext = os.path.splitext(path)[1].lower()
        token = uuid.uuid4().hex[:12]
        if mode == "direct":
            self.mime, self.features = MIME.get(ext, "video/mp4"), FILE_FEATURES
            self.url_path = f"/m/{token}{ext}"
            self.size = os.path.getsize(path)
        else:
            self.mime, self.features = "video/mp2t", STREAM_FEATURES
            self.url_path = f"/m/{token}.ts"
            self.size = None

    def at(self, offset):
        """Ugyanez a fájl, de átalakított streamnél az adott másodperctől indítva (új URL-lel)."""
        return Media(self.path, self.mode, self.vcodec, self.acodec, self.encoder, self.duration, offset)

    def ffmpeg_cmd(self):
        seek = ["-ss", f"{self.offset:.2f}"] if self.offset > 0 else []
        cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin", "-fflags", "+genpts",
               *seek, "-i", self.path, "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn"]
        if self.mode == "remux":
            cmd += ["-c:v", "copy"]
        else:
            if self.encoder == "nvenc":
                cmd += ["-c:v", "h264_nvenc", "-preset", "p4", "-rc", "vbr", "-cq", "21", "-b:v", "0",
                        "-maxrate", "25M", "-bufsize", "25M", "-profile:v", "high"]
            else:
                cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-profile:v", "high"]
            cmd += ["-vf", "scale='min(1920,iw)':-2,format=yuv420p", "-g", "50"]
        if self.mode == "remux" and self.acodec in AUDIO_OK:
            cmd += ["-c:a", "copy"]
        else:
            cmd += ["-c:a", "aac", "-b:a", "192k", "-ac", "2"]
        return cmd + ["-f", "mpegts", "-muxdelay", "0", "pipe:1"]


MODE_TEXT = {"direct": "eredeti fájl", "remux": "kép marad, hang átalakítva", "transcode": "teljes átalakítás"}


def probe(path):
    if not FFPROBE:
        return None, None, 0.0
    r = subprocess.run([FFPROBE, "-v", "error", "-print_format", "json", "-show_streams", "-show_format", path],
                       capture_output=True, text=True, encoding="utf-8", errors="replace",
                       creationflags=NO_WINDOW, timeout=60)
    info = json.loads(r.stdout or "{}")
    streams = info.get("streams", [])
    try:
        duration = float(info.get("format", {}).get("duration") or 0)
    except ValueError:
        duration = 0.0
    v = next((s for s in streams if s.get("codec_type") == "video"
              and not s.get("disposition", {}).get("attached_pic")), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if v is None and r.returncode != 0:
        raise RuntimeError("Az ffprobe nem tudja megnyitni a fájlt.")
    return v, a, duration


def prepare(path, wanted, encoder):
    """wanted: auto / direct / transcode"""
    v, a, duration = probe(path)
    if FFPROBE and v is None:
        raise RuntimeError("Nem találok videósávot a fájlban.")
    vc = v.get("codec_name") if v else None
    pf = (v.get("pix_fmt") or "") if v else ""
    ac = a.get("codec_name") if a else None
    ext = os.path.splitext(path)[1].lower()
    video_ok = vc == "hevc" or vc == "mpeg2video" or (vc == "h264" and not re.search(r"10|12|422|444", pf))
    audio_ok = ac is None or ac in AUDIO_OK
    if not FFMPEG or wanted == "direct" or vc is None:
        mode = "direct"
    elif wanted == "transcode":
        mode = "transcode"
    elif video_ok and audio_ok and ext in DIRECT_EXT:
        mode = "direct"
    elif video_ok:
        mode = "remux"
    else:
        mode = "transcode"
    return Media(path, mode, vc, ac, encoder, duration)


def seek(dev, media, target):
    """Ugrás a target másodpercre. Eredeti fájlnál a TV ugrik (DLNA Seek), átalakított
    streamnél újraindítjuk az ffmpeg-et onnan. Visszaadja az aktuális Media-t."""
    target = max(0.0, min(target, (media.duration or target + 1) - 1))
    if media.mode == "direct":
        soap(dev, "Seek", [("InstanceID", 0), ("Unit", "REL_TIME"), ("Target", s_to_hms(target))])
        return media
    new = media.at(target)
    kill_streams()
    STATE["media"] = new
    cast(dev, new)
    return new


# --------------------------------------------------------------------------- HTTP szerver
STATE = {"media": None, "procs": set(), "lock": threading.Lock(), "log": print}


def kill_streams():
    with STATE["lock"]:
        procs = list(STATE["procs"])
        STATE["procs"].clear()
    for p in procs:
        try:
            p.kill()
        except OSError:
            pass


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, fmt, *args):  # pythonw alatt nincs stderr
        pass

    def _media(self):
        m = STATE["media"]
        if m and self.path.split("?")[0] == m.url_path:
            return m
        self.send_error(404)
        return None

    def do_HEAD(self):
        m = self._media()
        if m:
            self._file(m, True) if m.mode == "direct" else self._stream(m, True)

    def do_GET(self):
        m = self._media()
        if m:
            self._file(m, False) if m.mode == "direct" else self._stream(m, False)

    def _common_headers(self, m):
        self.send_header("Content-Type", m.mime)
        self.send_header("transferMode.dlna.org", "Streaming")
        self.send_header("contentFeatures.dlna.org", m.features)
        self.send_header("Connection", "close")

    def _file(self, m, head):
        size = os.path.getsize(m.path)
        start, end, partial = 0, size - 1, False
        rng = re.match(r"\s*bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
        if rng and (rng.group(1) or rng.group(2)):
            if rng.group(1):
                start = int(rng.group(1))
                if rng.group(2):
                    end = min(int(rng.group(2)), size - 1)
            else:
                start = max(0, size - int(rng.group(2)))
            if start >= size:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            partial = True
        self.send_response(206 if partial else 200)
        self._common_headers(m)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if head:
            return
        remaining = end - start + 1
        try:
            with open(m.path, "rb") as f:
                f.seek(start)
                while remaining > 0:
                    chunk = f.read(min(256 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, OSError):
            pass

    def _stream(self, m, head):
        self.send_response(200)
        self._common_headers(m)
        self.send_header("Accept-Ranges", "none")
        self.end_headers()
        if head:
            return
        with open(FFMPEG_LOG, "ab") as log:
            p = subprocess.Popen(m.ffmpeg_cmd(), stdout=subprocess.PIPE, stdin=subprocess.DEVNULL,
                                 stderr=log, creationflags=NO_WINDOW)
        with STATE["lock"]:
            STATE["procs"].add(p)
        sent = 0
        try:
            while True:
                chunk = p.stdout.read(188 * 700)
                if not chunk:
                    break
                self.wfile.write(chunk)
                sent += len(chunk)
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, OSError):
            pass
        finally:
            try:
                p.kill()
            except OSError:
                pass
            with STATE["lock"]:
                STATE["procs"].discard(p)
            if sent == 0 and p.wait() not in (0, None) and STATE["media"] is m:
                STATE["log"](f"Az ffmpeg hibát adott, részletek: {FFMPEG_LOG}")


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = False  # második példány ne foglalhassa le ugyanazt a portot


def start_server():
    srv = Server(("0.0.0.0", PORT), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def detect_encoder():
    if not FFMPEG:
        return "none"
    try:
        r = subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                            "color=s=256x144:d=0.2", "-c:v", "h264_nvenc", "-f", "null", "-"],
                           capture_output=True, creationflags=NO_WINDOW, timeout=20)
        return "nvenc" if r.returncode == 0 else "x264"
    except Exception:
        return "x264"


def cast(dev, media):
    url = f"http://{local_ip_for(dev.host)}:{PORT}{media.url_path}"
    proto = f"http-get:*:{media.mime}:{media.features}"
    size = f' size="{media.size}"' if media.size else ""
    didl = ('<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
            'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
            f'<item id="0" parentID="-1" restricted="1"><dc:title>{escape(media.title)}</dc:title>'
            '<upnp:class>object.item.videoItem</upnp:class>'
            f'<res protocolInfo="{escape(proto)}"{size}>{escape(url)}</res></item></DIDL-Lite>')
    try:
        soap(dev, "Stop", [("InstanceID", 0)])
    except Exception:
        pass
    # Ha még az előző fájl ment, a TV egy darabig "Transport locked" (705) hibát ad: megvárjuk.
    for _ in range(20):
        try:
            st = _tag(soap(dev, "GetTransportInfo", [("InstanceID", 0)], timeout=4), "CurrentTransportState")
        except Exception:
            break
        if st not in ("PLAYING", "TRANSITIONING", "PAUSED_PLAYBACK"):
            break
        time.sleep(0.5)
    for attempt in range(8):
        try:
            soap(dev, "SetAVTransportURI", [("InstanceID", 0), ("CurrentURI", url), ("CurrentURIMetaData", didl)])
            break
        except RuntimeError as e:
            if "705" not in str(e) or attempt == 7:
                raise
            time.sleep(1)
    try:
        soap(dev, "Play", [("InstanceID", 0), ("Speed", 1)])
    except Exception:
        pass  # néhány TV hibát ad a Play-re, de közben elindítja
    return url


def tv_status(dev):
    st = _tag(soap(dev, "GetTransportInfo", [("InstanceID", 0)], timeout=4), "CurrentTransportState")
    try:
        pos = soap(dev, "GetPositionInfo", [("InstanceID", 0)], timeout=4)
        rel, dur = _tag(pos, "RelTime"), _tag(pos, "TrackDuration")
    except Exception:
        rel = dur = ""
    return st, rel, dur


# --------------------------------------------------------------------------- felület
def run_gui(initial_file):
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox

    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # éles betűk nagy felbontáson
    except Exception:
        pass

    root = tk.Tk()
    root.title("Fájl a TV-re")
    root.minsize(560, 360)

    try:
        start_server()
    except OSError:
        messagebox.showerror("Fájl a TV-re", f"A {PORT}-es port foglalt. Lehet, hogy már fut a program egy másik ablakban.")
        root.destroy()
        return

    settings = {}
    try:
        with open(SETTINGS, encoding="utf-8") as f:
            settings = json.load(f)
    except Exception:
        pass

    devices = []
    ui = {"encoder": "x264", "state": "", "polling": False, "busy": False,
          "pos": 0.0, "dur": 0.0, "drag": False, "seeking": False}

    frm = ttk.Frame(root, padding=14)
    frm.pack(fill="both", expand=True)
    frm.columnconfigure(1, weight=1)
    frm.rowconfigure(6, weight=1)

    ttk.Label(frm, text="Videófájl:").grid(row=0, column=0, sticky="w", pady=4)
    file_var = tk.StringVar(value=initial_file or "")
    ttk.Entry(frm, textvariable=file_var).grid(row=0, column=1, sticky="ew", padx=8)

    def browse():
        start_dir = os.path.dirname(file_var.get()) or settings.get("last_dir") or os.path.expanduser("~")
        p = filedialog.askopenfilename(title="Videófájl kiválasztása", initialdir=start_dir,
                                       filetypes=[("Videók", VIDEO_EXT), ("Minden fájl", "*.*")])
        if p:
            file_var.set(os.path.normpath(p))

    ttk.Button(frm, text="Tallózás…", command=browse).grid(row=0, column=2, sticky="ew")

    ttk.Label(frm, text="TV:").grid(row=1, column=0, sticky="w", pady=4)
    tv_var = tk.StringVar()
    tv_box = ttk.Combobox(frm, textvariable=tv_var, state="readonly")
    tv_box.grid(row=1, column=1, sticky="ew", padx=8)
    search_btn = ttk.Button(frm, text="Keresés")
    search_btn.grid(row=1, column=2, sticky="ew")

    ttk.Label(frm, text="Mód:").grid(row=2, column=0, sticky="w", pady=4)
    modes = [("Automatikus (ajánlott)", "auto"), ("Eredeti fájl, átalakítás nélkül", "direct"),
             ("Átalakítás ffmpeg-gel (ha nem indul vagy nincs hang)", "transcode")]
    mode_box = ttk.Combobox(frm, values=[m[0] for m in modes], state="readonly")
    mode_box.current(0)
    mode_box.grid(row=2, column=1, columnspan=2, sticky="ew", padx=(8, 0))

    btns = ttk.Frame(frm)
    btns.grid(row=3, column=0, columnspan=3, sticky="ew", pady=(10, 6))
    for i in range(3):
        btns.columnconfigure(i, weight=1)
    play_btn = ttk.Button(btns, text="▶  Lejátszás a TV-n")
    pause_btn = ttk.Button(btns, text="⏯  Szünet / Folytatás")
    stop_btn = ttk.Button(btns, text="■  Leállítás")
    play_btn.grid(row=0, column=0, sticky="ew", padx=(0, 4), ipady=4)
    pause_btn.grid(row=0, column=1, sticky="ew", padx=4, ipady=4)
    stop_btn.grid(row=0, column=2, sticky="ew", padx=(4, 0), ipady=4)

    # --- idősáv: kattints vagy húzd, elengedéskor ugrik a TV ---
    bar = ttk.Frame(frm)
    bar.grid(row=4, column=0, columnspan=3, sticky="ew", pady=(4, 2))
    bar.columnconfigure(1, weight=1)
    back_btn = ttk.Button(bar, text="⏪ 30 mp", width=9)
    fwd_btn = ttk.Button(bar, text="30 mp ⏩", width=9)
    pos_var = tk.DoubleVar(value=0)
    scale = ttk.Scale(bar, from_=0, to=1, orient="horizontal", variable=pos_var)
    time_var = tk.StringVar(value="0:00:00 / 0:00:00")
    back_btn.grid(row=0, column=0, padx=(0, 6))
    scale.grid(row=0, column=1, sticky="ew")
    fwd_btn.grid(row=0, column=2, padx=6)
    ttk.Label(bar, textvariable=time_var, width=18, anchor="e").grid(row=0, column=3)

    status_var = tk.StringVar(value="Indulás…")
    ttk.Label(frm, textvariable=status_var, font=("Segoe UI", 10, "bold")).grid(row=5, column=0, columnspan=3, sticky="w", pady=(4, 4))

    log_box = tk.Text(frm, height=8, wrap="word", state="disabled", relief="flat", background="#f4f4f4", font=("Segoe UI", 9))
    log_box.grid(row=6, column=0, columnspan=3, sticky="nsew")

    def log(msg):
        def _do():
            log_box.configure(state="normal")
            log_box.insert("end", time.strftime("%H:%M:%S  ") + msg + "\n")
            log_box.see("end")
            log_box.configure(state="disabled")
        root.after(0, _do)

    STATE["log"] = log

    def bg(fn, done=None, err=None):
        def worker():
            try:
                res = fn()
            except Exception as e:
                if err:
                    root.after(0, lambda e=e: err(e))
                else:
                    log(f"Hiba: {e}")
                return
            if done:
                root.after(0, lambda: done(res))
        threading.Thread(target=worker, daemon=True).start()

    def current_tv():
        i = tv_box.current()
        return devices[i] if 0 <= i < len(devices) else None

    def save_settings():
        tv = current_tv()
        if tv:
            settings["tv"] = tv.name
        if file_var.get():
            settings["last_dir"] = os.path.dirname(file_var.get())
        try:
            with open(SETTINGS, "w", encoding="utf-8") as f:
                json.dump(settings, f, ensure_ascii=False, indent=1)
        except OSError:
            pass

    def search():
        search_btn.state(["disabled"])
        status_var.set("TV keresése a hálózaton…")

        def done(found):
            search_btn.state(["!disabled"])
            devices[:] = found
            tv_box["values"] = [d.label for d in found]
            if not found:
                status_var.set("Nem találtam TV-t. Be van kapcsolva? Utána nyomd meg a Keresés gombot.")
                return
            pick = next((i for i, d in enumerate(found) if d.name == settings.get("tv")), None)
            if pick is None:
                pick = next((i for i, d in enumerate(found) if "philips" in (d.maker + d.name).lower() or "PUS" in d.name), 0)
            tv_box.current(pick)
            status_var.set("Kész. Válassz fájlt, és nyomd meg a Lejátszás gombot.")
            log("Talált TV: " + ", ".join(d.label for d in found))

        def err(e):
            search_btn.state(["!disabled"])
            status_var.set(f"Hiba a keresésnél: {e}")

        bg(discover, done, err)

    search_btn.configure(command=search)

    def poll():
        tv = current_tv()
        if not ui["polling"] or not tv:
            return

        def done(res):
            st, rel, dur = res
            ui["state"] = st
            names = {"PLAYING": "Lejátszás", "PAUSED_PLAYBACK": "Szünet", "STOPPED": "Leállítva",
                     "TRANSITIONING": "Töltés…", "NO_MEDIA_PRESENT": "Nincs lejátszás"}
            m = STATE["media"]
            if m and not ui["seeking"]:
                total = m.duration or hms_to_s(dur)
                now = time.time()
                if m.mode == "direct" or hms_to_s(rel) > 0:
                    pos = m.offset + hms_to_s(rel)
                else:
                    # átalakított streamnél a TV nem mondja meg az időt: magunk számoljuk
                    if ui.get("est_media") is not m:
                        ui["est_media"], ui["est_pos"] = m, m.offset
                    elif st == "PLAYING":
                        ui["est_pos"] += now - ui["est_t"]
                    pos = min(ui["est_pos"], total) if total else ui["est_pos"]
                ui["est_t"] = now
                ui["pos"], ui["dur"] = pos, total
                if total > 0:
                    scale.configure(to=total)
                if not ui["drag"]:
                    pos_var.set(pos)
                    time_var.set(f"{s_to_hms(pos)} / {s_to_hms(total)}")
            status_var.set(f"TV: {names.get(st, st)}")
            if st in ("STOPPED", "NO_MEDIA_PRESENT") and not ui["busy"]:
                ui["polling"] = False
                return
            root.after(2000, poll)

        def err(e):
            root.after(4000, poll)

        bg(lambda: tv_status(tv), done, err)

    def play():
        path = file_var.get().strip().strip('"')
        tv = current_tv()
        if not path or not os.path.isfile(path):
            messagebox.showwarning("Fájl a TV-re", "Válassz egy létező videófájlt.")
            return
        if not tv:
            messagebox.showwarning("Fájl a TV-re", "Nincs kiválasztott TV. Kapcsold be, és nyomd meg a Keresés gombot.")
            return
        wanted = modes[mode_box.current()][1]
        save_settings()
        play_btn.state(["disabled"])
        ui["busy"] = True
        status_var.set("Fájl vizsgálata…")

        def job():
            media = prepare(path, wanted, ui["encoder"])
            kill_streams()
            STATE["media"] = media
            log(f"{media.title}: {media.vcodec or '?'} / {media.acodec or 'nincs hang'} → {MODE_TEXT[media.mode]}")
            cast(tv, media)
            return media

        def done(media):
            play_btn.state(["!disabled"])
            ui["pos"], ui["dur"] = 0.0, media.duration
            scale.configure(to=max(media.duration, 1))
            pos_var.set(0)
            time_var.set(f"0:00:00 / {s_to_hms(media.duration)}")
            status_var.set("Elküldve a TV-re, pár másodperc múlva indul…")
            log(f"Elküldve: {tv.name}")
            root.after(8000, lambda: ui.update(busy=False))
            if not ui["polling"]:
                ui["polling"] = True
                root.after(1500, poll)

        def err(e):
            ui["busy"] = False
            play_btn.state(["!disabled"])
            status_var.set("Nem sikerült elindítani.")
            log(f"Hiba: {e}")

        bg(job, done, err)

    def pause():
        tv = current_tv()
        if not tv or not STATE["media"]:
            return
        action = "Pause" if ui["state"] == "PLAYING" else "Play"
        args = [("InstanceID", 0)] + ([("Speed", 1)] if action == "Play" else [])
        bg(lambda: soap(tv, action, args), lambda _: None)
        if not ui["polling"]:
            ui["polling"] = True
            root.after(800, poll)

    def stop():
        tv = current_tv()
        STATE["media"] = None
        kill_streams()
        if tv:
            bg(lambda: soap(tv, "Stop", [("InstanceID", 0)]),
               lambda _: (status_var.set("Leállítva."), log("Leállítva.")))

    def do_seek(target):
        tv, m = current_tv(), STATE["media"]
        if not tv or not m or ui["seeking"]:
            return
        if m.duration:
            target = max(0.0, min(target, m.duration - 1))
        ui["seeking"] = True
        ui["busy"] = True
        pos_var.set(target)
        time_var.set(f"{s_to_hms(target)} / {s_to_hms(m.duration)}")
        status_var.set(f"Ugrás ide: {s_to_hms(target)}…")

        def done(new):
            ui["seeking"] = False
            root.after(6000, lambda: ui.update(busy=False))
            log(f"Ugrás: {s_to_hms(target)}" + ("" if new.mode == "direct" else " (átalakítás újraindítva)"))
            if not ui["polling"]:
                ui["polling"] = True
                root.after(1500, poll)

        def err(e):
            ui["seeking"] = False
            ui["busy"] = False
            log(f"Nem sikerült az ugrás: {e}")

        bg(lambda: seek(tv, m, target), done, err)

    def scale_value(event):
        w = max(scale.winfo_width(), 1)
        return max(0.0, min(1.0, event.x / w)) * float(scale.cget("to"))

    def on_press(event):
        if not STATE["media"]:
            return "break"
        ui["drag"] = True
        v = scale_value(event)
        pos_var.set(v)
        time_var.set(f"{s_to_hms(v)} / {s_to_hms(ui['dur'])}")
        return "break"

    def on_motion(event):
        if ui["drag"]:
            v = scale_value(event)
            pos_var.set(v)
            time_var.set(f"{s_to_hms(v)} / {s_to_hms(ui['dur'])}")
        return "break"

    def on_release(event):
        if ui["drag"]:
            ui["drag"] = False
            do_seek(scale_value(event))
        return "break"

    scale.bind("<ButtonPress-1>", on_press)
    scale.bind("<B1-Motion>", on_motion)
    scale.bind("<ButtonRelease-1>", on_release)
    back_btn.configure(command=lambda: do_seek(ui["pos"] - 30))
    fwd_btn.configure(command=lambda: do_seek(ui["pos"] + 30))

    play_btn.configure(command=play)
    pause_btn.configure(command=pause)
    stop_btn.configure(command=stop)

    def on_close():
        tv = current_tv()
        if STATE["media"] and tv:
            try:
                soap(tv, "Stop", [("InstanceID", 0)], timeout=2)
            except Exception:
                pass
        kill_streams()
        save_settings()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)

    def enc_done(enc):
        ui["encoder"] = enc
        if enc == "none":
            log("Nincs ffmpeg a gépen: csak az eredeti fájl mód működik.")
        else:
            log("Átalakítás: " + ("NVIDIA videókártyával (NVENC)" if enc == "nvenc" else "processzorral (x264)"))

    bg(detect_encoder, enc_done)
    search()
    root.mainloop()


if __name__ == "__main__":
    run_gui(sys.argv[1] if len(sys.argv) > 1 else None)
