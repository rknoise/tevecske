"""
TéVécske – videók, zenék és fotók a gépről a TV-re, DLNA-n keresztül.

- A gépen futó kis szerver adja a fájlt, a TV-nek DLNA-n (UPnP AVTransport) szólunk, hogy játssza le.
- Telefonos távirányító és könyvtár: http://<gép IP-címe>:6881  (a PC-s ablakban QR-kód is van hozzá).
- Ha a TV nem tudja lejátszani a fájlt, ffmpeg-gel menet közben átalakítja (NVIDIA-n NVENC-cel).
- Felirat (külső .srt vagy a fájlba épített), hangsáv-választás, folytatás ott, ahol abbahagytad,
  automatikus következő rész, zene, fotó-diavetítés, feltöltés telefonról.

Csak a Python standard könyvtárát használja. Az átalakításhoz ffmpeg/ffprobe kell a PATH-on.
"""
import hashlib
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
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape

APP = "TéVécske"
VERSION = "1.0"
PORT = 6881
HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, ".cache")
THUMBS = os.path.join(CACHE, "thumbs")
SETTINGS_FILE = os.path.join(HERE, "tevecske.json")
WEB_FILE = os.path.join(HERE, "tevecske_web.html")
FFMPEG_LOG = os.path.join(CACHE, "ffmpeg.log")
UPLOAD_DIR = os.path.join(os.path.expanduser("~"), "Videos", APP)
NO_WINDOW = 0x08000000  # CREATE_NO_WINDOW
FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")

VIDEO_EXT = {".mp4", ".m4v", ".mkv", ".avi", ".mov", ".ts", ".m2ts", ".mts", ".wmv", ".webm",
             ".mpg", ".mpeg", ".flv", ".divx", ".3gp", ".ogv"}
AUDIO_EXT = {".mp3", ".m4a", ".aac", ".flac", ".wav", ".ogg", ".opus", ".wma"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"}
SUB_EXT = {".srt", ".ass", ".ssa", ".vtt"}
VIDEO_DIRECT_EXT = {".mp4", ".m4v", ".mkv", ".ts", ".m2ts", ".mts"}
AUDIO_DIRECT_EXT = {".mp3", ".m4a", ".aac", ".flac", ".wav"}
AUDIO_OK = {"aac", "ac3", "eac3", "mp3", "mp2"}
TEXT_SUBS = {"subrip", "ass", "ssa", "mov_text", "webvtt", "text"}
MIME = {
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".mkv": "video/x-matroska",
    ".ts": "video/mp2t", ".m2ts": "video/mp2t", ".mts": "video/mp2t",
    ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".aac": "audio/aac", ".flac": "audio/flac", ".wav": "audio/wav",
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
}
DLNA_FLAGS = "DLNA.ORG_FLAGS=01700000000000000000000000000000"
FILE_FEATURES = "DLNA.ORG_OP=01;DLNA.ORG_CI=0;" + DLNA_FLAGS
STREAM_FEATURES = "DLNA.ORG_OP=00;DLNA.ORG_CI=0;" + DLNA_FLAGS
IMAGE_FEATURES = "DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=00F00000000000000000000000000000"
SSDP_ADDR = ("239.255.255.250", 1900)
RENDERER = "urn:schemas-upnp-org:device:MediaRenderer:1"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # LAN-on nincs proxy

os.makedirs(THUMBS, exist_ok=True)


def kind_of(path):
    ext = os.path.splitext(path)[1].lower()
    if ext in VIDEO_EXT:
        return "video"
    if ext in AUDIO_EXT:
        return "audio"
    if ext in IMAGE_EXT:
        return "image"
    return None


def natural_key(s):
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", s.lower())]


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


def log_line(msg):
    try:
        with open(os.path.join(CACHE, "tevecske.log"), "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
    except OSError:
        pass


# =========================================================================== beállítások
class Store:
    DEFAULTS = {"tv": "", "favorites": [], "autoplay": True, "slideshow": 8, "mode": "auto",
                "resume": {}, "last_dir": "", "sub_auto": True}

    def __init__(self):
        self.lock = threading.RLock()
        self.data = dict(self.DEFAULTS)
        try:
            with open(SETTINGS_FILE, encoding="utf-8") as f:
                self.data.update(json.load(f))
        except Exception:
            pass
        if not self.data["favorites"]:
            vids = os.path.join(os.path.expanduser("~"), "Videos")
            if os.path.isdir(vids):
                self.data["favorites"] = [vids]

    def get(self, k):
        with self.lock:
            return self.data.get(k, self.DEFAULTS.get(k))

    def set(self, k, v):
        with self.lock:
            self.data[k] = v
            self.save()

    def save(self):
        with self.lock:
            tmp = SETTINGS_FILE + ".tmp"
            try:
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(self.data, f, ensure_ascii=False, indent=1)
                os.replace(tmp, SETTINGS_FILE)
            except OSError:
                pass

    def favorites(self):
        favs = [p for p in self.get("favorites") if os.path.isdir(p)]
        if os.path.isdir(UPLOAD_DIR) and UPLOAD_DIR not in favs:
            favs.append(UPLOAD_DIR)
        return favs

    def add_favorite(self, path):
        path = os.path.normpath(path)
        with self.lock:
            favs = self.data["favorites"]
            if os.path.isdir(path) and path not in favs:
                favs.append(path)
                self.save()

    def remove_favorite(self, path):
        with self.lock:
            self.data["favorites"] = [p for p in self.data["favorites"] if os.path.normpath(p) != os.path.normpath(path)]
            self.save()

    def resume_of(self, path):
        with self.lock:
            return self.data["resume"].get(path)

    def save_resume(self, path, pos, dur):
        with self.lock:
            r = self.data["resume"]
            if pos < 30 or (dur and pos > dur - 60):
                r.pop(path, None)
            else:
                r[path] = {"pos": round(pos, 1), "dur": round(dur, 1), "ts": int(time.time())}
                if len(r) > 300:
                    for k in sorted(r, key=lambda k: r[k]["ts"])[:len(r) - 300]:
                        del r[k]
            self.save()

    def clear_resume(self, path):
        with self.lock:
            if self.data["resume"].pop(path, None) is not None:
                self.save()


STORE = Store()


def allowed(path):
    """Csak a könyvtárba felvett mappák (és a feltöltések) alatti fájlokhoz enged hozzá a hálózatról."""
    try:
        p = os.path.normcase(os.path.realpath(path))
    except (OSError, ValueError):
        return False
    for root in STORE.favorites():
        r = os.path.normcase(os.path.realpath(root))
        try:
            if os.path.commonpath([p, r]) == r:
                return True
        except ValueError:
            pass
    return False


# =========================================================================== DLNA
class Device:
    def __init__(self, name, maker, avt_type, avt_url, rc_type, rc_url, host):
        self.name, self.maker, self.host = name, maker, host
        self.avt_type, self.avt_url, self.rc_type, self.rc_url = avt_type, avt_url, rc_type, rc_url

    @property
    def label(self):
        return f"{self.name} ({self.host})"


def _local_ips():
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    ips.discard("127.0.0.1")
    return ips


def _parse_device(location):
    root = ET.fromstring(OPENER.open(location, timeout=4).read())
    for el in root.iter():
        el.tag = el.tag.split("}")[-1]
    base = root.findtext("URLBase") or location
    for dev in root.iter("device"):
        if "MediaRenderer" not in (dev.findtext("deviceType") or ""):
            continue
        avt = rc = None
        for svc in dev.iter("service"):
            st = svc.findtext("serviceType") or ""
            url = urllib.parse.urljoin(base, (svc.findtext("controlURL") or "").strip())
            if "AVTransport" in st:
                avt = (st, url)
            elif "RenderingControl" in st:
                rc = (st, url)
        if avt:
            return Device((dev.findtext("friendlyName") or "TV").strip(), (dev.findtext("manufacturer") or "").strip(),
                          avt[0], avt[1], rc[0] if rc else None, rc[1] if rc else None,
                          urllib.parse.urlparse(location).hostname)
    return None


def discover(timeout=3.0):
    msg = ("M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: \"ssdp:discover\"\r\n"
           f"MX: 2\r\nST: {RENDERER}\r\n\r\n").encode()
    socks = []
    for ip in (_local_ips() or {"0.0.0.0"}):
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
            found[d.avt_url] = d
    return list(found.values())


def soap(dev, action, args, timeout=8, service="avt"):
    stype, url = (dev.avt_type, dev.avt_url) if service == "avt" else (dev.rc_type, dev.rc_url)
    if not url:
        raise RuntimeError("A TV nem támogatja ezt a funkciót.")
    inner = "".join(f"<{k}>{escape(str(v))}</{k}>" for k, v in args)
    body = ('<?xml version="1.0" encoding="utf-8"?>'
            '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
            f'<u:{action} xmlns:u="{stype}">{inner}</u:{action}></s:Body></s:Envelope>').encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": 'text/xml; charset="utf-8"', "SOAPAction": f'"{stype}#{action}"'})
    try:
        with OPENER.open(req, timeout=timeout) as r:
            return r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        txt = e.read().decode("utf-8", "replace")
        desc = re.search(r"<errorDescription>(.*?)</errorDescription>", txt, re.S)
        code = re.search(r"<errorCode>(.*?)</errorCode>", txt, re.S)
        raise RuntimeError(f"{action}: {desc.group(1) if desc else ''} {code.group(1) if code else e.code}".strip())


def _tag(txt, name):
    m = re.search(rf"<{name}>(.*?)</{name}>", txt or "", re.S)
    return m.group(1).strip() if m else ""


def local_ip_for(host=None):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((host or "192.168.0.1", 9))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def tv_status(dev):
    st = _tag(soap(dev, "GetTransportInfo", [("InstanceID", 0)], timeout=4), "CurrentTransportState")
    try:
        pos = soap(dev, "GetPositionInfo", [("InstanceID", 0)], timeout=4)
        rel, dur = _tag(pos, "RelTime"), _tag(pos, "TrackDuration")
    except Exception:
        rel = dur = ""
    return st, rel, dur


# =========================================================================== fájlok vizsgálata
_PROBE_CACHE = {}


def probe(path):
    key = (path, os.path.getmtime(path))
    if key in _PROBE_CACHE:
        return _PROBE_CACHE[key]
    info = {"duration": 0.0, "video": None, "audios": [], "subs": [], "ext_subs": []}
    if FFPROBE:
        r = subprocess.run([FFPROBE, "-v", "error", "-print_format", "json", "-show_streams", "-show_format", path],
                           capture_output=True, text=True, encoding="utf-8", errors="replace",
                           creationflags=NO_WINDOW, timeout=60)
        j = json.loads(r.stdout or "{}")
        try:
            info["duration"] = float(j.get("format", {}).get("duration") or 0)
        except ValueError:
            pass
        for s in j.get("streams", []):
            t, tags = s.get("codec_type"), s.get("tags", {})
            lang, title = tags.get("language", ""), tags.get("title", "")
            if t == "video" and not s.get("disposition", {}).get("attached_pic") and info["video"] is None:
                info["video"] = {"codec": s.get("codec_name"), "pix_fmt": s.get("pix_fmt") or "",
                                 "width": s.get("width"), "height": s.get("height")}
            elif t == "audio":
                info["audios"].append({"codec": s.get("codec_name"), "lang": lang, "title": title,
                                       "ch": s.get("channels")})
            elif t == "subtitle":
                info["subs"].append({"codec": s.get("codec_name"), "lang": lang, "title": title,
                                     "text": s.get("codec_name") in TEXT_SUBS})
    if kind_of(path) == "video":
        folder, stem = os.path.split(path)
        stem_l = os.path.splitext(stem)[0].lower()
        try:
            for name in sorted(os.listdir(folder), key=natural_key):
                b, e = os.path.splitext(name)
                if e.lower() in SUB_EXT and (b.lower() == stem_l or b.lower().startswith(stem_l + ".")):
                    info["ext_subs"].append(os.path.join(folder, name))
        except OSError:
            pass
    _PROBE_CACHE[key] = info
    return info


def sub_options(info):
    """A választható feliratok listája: (azonosító, felirat)."""
    opts = [("none", "Nincs felirat")]
    for i, p in enumerate(info["ext_subs"]):
        rest = os.path.basename(p)
        opts.append((f"ext:{i}", f"Külső: {rest}"))
    for i, s in enumerate(info["subs"]):
        name = " ".join(x for x in (s["lang"], s["title"]) if x) or f"{i + 1}. sáv"
        opts.append((f"int:{i}", f"Beépített: {name}" + ("" if s["text"] else " (képes, nem támogatott)")))
    return opts


def audio_options(info):
    opts = []
    for i, a in enumerate(info["audios"]):
        name = " ".join(x for x in (a["lang"], a["title"]) if x) or f"{i + 1}. hangsáv"
        opts.append((i, f"{name} ({a['codec']}{', ' + str(a['ch']) + ' csat.' if a.get('ch') else ''})"))
    return opts


def default_sub(info):
    """Ha van a videó mellett felirat, azt választjuk (magyart előnyben)."""
    if not STORE.get("sub_auto"):
        return "none"
    for i, p in enumerate(info["ext_subs"]):
        if re.search(r"\.(hu|hun|magyar|hungarian)\.", os.path.basename(p).lower() + "."):
            return f"ext:{i}"
    if info["ext_subs"]:
        return "ext:0"
    return "none"


def _decode_text(raw):
    for enc in ("utf-8-sig", "cp1250", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


_TS = re.compile(r"(\d+):(\d{2}):(\d{2})[,.](\d{1,3})")


def shift_srt(text, shift):
    out, n = [], 0
    for block in re.split(r"\r?\n\s*\r?\n", text.strip()):
        lines = block.strip().splitlines()
        idx = next((i for i, l in enumerate(lines) if "-->" in l), None)
        if idx is None:
            continue
        times = _TS.findall(lines[idx])
        if len(times) < 2:
            continue
        a, b = [int(h) * 3600 + int(m) * 60 + int(s) + int(ms.ljust(3, "0")) / 1000 + shift for h, m, s, ms in times[:2]]
        if b <= 0:
            continue
        a = max(a, 0)
        f = lambda t: f"{int(t // 3600):02d}:{int(t % 3600 // 60):02d}:{int(t % 60):02d},{int(round((t % 1) * 1000)) % 1000:03d}"
        n += 1
        out.append(f"{n}\n{f(a)} --> {f(b)}\n" + "\n".join(lines[idx + 1:]))
    return "\n\n".join(out) + "\n"


# =========================================================================== média
class Media:
    def __init__(self, path, kind, mode, info, encoder, audio=0, sub="none", sub_delay=0.0, offset=0.0, serve_path=None):
        self.path, self.kind, self.mode, self.info, self.encoder = path, kind, mode, info, encoder
        self.audio, self.sub, self.sub_delay, self.offset = audio, sub, sub_delay, offset
        self.serve_path = serve_path or path
        self.duration = info.get("duration") or 0.0
        self.title = os.path.splitext(os.path.basename(path))[0]
        self.token = uuid.uuid4().hex[:12]
        self.sub_file = None
        if mode == "direct":
            ext = os.path.splitext(self.serve_path)[1].lower()
            self.mime = MIME.get(ext, "video/mp4" if kind == "video" else "application/octet-stream")
            self.features = IMAGE_FEATURES if kind == "image" else FILE_FEATURES
            self.url_path = f"/m/{self.token}{ext}"
            self.size = os.path.getsize(self.serve_path)
        elif kind == "audio":
            self.mime, self.features, self.url_path, self.size = "audio/mpeg", STREAM_FEATURES, f"/m/{self.token}.mp3", None
        else:
            self.mime, self.features, self.url_path, self.size = "video/mp2t", STREAM_FEATURES, f"/m/{self.token}.ts", None

    @property
    def upnp_class(self):
        return {"video": "object.item.videoItem", "audio": "object.item.audioItem.musicTrack",
                "image": "object.item.imageItem.photo"}[self.kind]

    def ffmpeg_cmd(self):
        cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin", "-fflags", "+genpts"]
        if self.offset > 0:
            cmd += ["-ss", f"{self.offset:.2f}"]
        cmd += ["-i", self.path]
        if self.kind == "audio":
            return cmd + ["-map", "0:a:0", "-vn", "-c:a", "libmp3lame", "-b:a", "256k", "-f", "mp3", "pipe:1"]
        cmd += ["-map", "0:v:0", "-map", f"0:a:{self.audio}?", "-sn", "-dn"]
        if self.mode == "remux":
            cmd += ["-c:v", "copy"]
        else:
            vf = "scale='min(1920,iw)':-2"
            if self.sub_file:
                p = self.sub_file.replace("\\", "/").replace(":", "\\:")
                vf += (f",subtitles=filename='{p}':charenc=UTF-8:"
                       "force_style='FontName=Arial,FontSize=20,Outline=2,Shadow=1,MarginV=24'")
            vf += ",format=yuv420p"
            if self.encoder == "nvenc":
                cmd += ["-c:v", "h264_nvenc", "-preset", "p4", "-rc", "vbr", "-cq", "21", "-b:v", "0",
                        "-maxrate", "25M", "-bufsize", "25M", "-profile:v", "high"]
            else:
                cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-profile:v", "high"]
            cmd += ["-vf", vf, "-g", "50"]
        acodec = self.info["audios"][self.audio]["codec"] if self.info["audios"] else None
        if self.mode == "remux" and acodec in AUDIO_OK:
            cmd += ["-c:a", "copy"]
        else:
            cmd += ["-c:a", "aac", "-b:a", "192k", "-ac", "2"]
        return cmd + ["-f", "mpegts", "-muxdelay", "0", "pipe:1"]


def _cache_name(path, suffix):
    h = hashlib.sha1(f"{path}|{os.path.getmtime(path)}".encode("utf-8", "replace")).hexdigest()[:20]
    return os.path.join(THUMBS if suffix.startswith(".t") else CACHE, h + suffix)


def convert_image(path):
    """Fotó TV-barát JPEG-gé (max. 3840×2160, elforgatás kezelve)."""
    if not FFMPEG:
        return path
    out = _cache_name(path, ".photo.jpg")
    if not os.path.exists(out):
        r = subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-i", path, "-frames:v", "1",
                            "-vf", "scale='min(3840,iw)':'min(2160,ih)':force_original_aspect_ratio=decrease",
                            "-q:v", "3", out], capture_output=True, creationflags=NO_WINDOW, timeout=60)
        if r.returncode != 0 or not os.path.exists(out):
            return path
    return out


def make_sub_file(m):
    kind, _, n = m.sub.partition(":")
    n = int(n or 0)
    text = None
    if kind == "ext":
        src = m.info["ext_subs"][n]
        if src.lower().endswith(".srt"):
            with open(src, "rb") as f:
                text = _decode_text(f.read())
        elif FFMPEG:
            r = subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-i", src, "-f", "srt", "pipe:1"],
                               capture_output=True, creationflags=NO_WINDOW, timeout=60)
            text = _decode_text(r.stdout)
    elif kind == "int" and FFMPEG and m.info["subs"][n]["text"]:
        r = subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-i", m.path, "-map", f"0:s:{n}",
                            "-f", "srt", "pipe:1"], capture_output=True, creationflags=NO_WINDOW, timeout=180)
        text = _decode_text(r.stdout)
    if not text or "-->" not in text:
        return None
    out = os.path.join(CACHE, f"sub_{m.token}.srt")
    for old in os.listdir(CACHE):
        if old.startswith("sub_") and old.endswith(".srt"):
            try:
                os.remove(os.path.join(CACHE, old))
            except OSError:
                pass
    with open(out, "w", encoding="utf-8") as f:
        f.write(shift_srt(text, m.sub_delay - m.offset))
    return out


def prepare(path, encoder, audio=0, sub=None, sub_delay=0.0, start=0.0):
    kind = kind_of(path)
    if not kind:
        raise RuntimeError("Ezt a fájltípust nem tudom lejátszani.")
    info = probe(path)
    pref = STORE.get("mode")
    ext = os.path.splitext(path)[1].lower()
    if kind == "image":
        return Media(path, "image", "direct", info, encoder, serve_path=convert_image(path))
    if kind == "audio":
        direct = not FFMPEG or pref == "direct" or (pref != "transcode" and ext in AUDIO_DIRECT_EXT)
        mode = "direct" if direct else "transcode"
        return Media(path, "audio", mode, info, encoder, offset=0.0 if direct else start)
    if FFPROBE and info["video"] is None:
        raise RuntimeError("Nem találok videósávot a fájlban.")
    if sub is None:
        sub = default_sub(info)
    try:
        if sub.startswith("int:") and not info["subs"][int(sub[4:])]["text"]:
            sub = "none"
        if sub.startswith("ext:"):
            info["ext_subs"][int(sub[4:])]
    except (IndexError, ValueError):
        sub = "none"
    audio = max(0, min(audio, len(info["audios"]) - 1)) if info["audios"] else 0
    v = info["video"] or {}
    vc, pf = v.get("codec"), v.get("pix_fmt", "")
    ac = info["audios"][audio]["codec"] if info["audios"] else None
    video_ok = vc in ("hevc", "mpeg2video") or (vc == "h264" and not re.search(r"10|12|422|444", pf))
    audio_ok = ac is None or ac in AUDIO_OK
    if not FFMPEG or vc is None or pref == "direct":
        mode, sub = "direct", "none"
    elif pref == "transcode" or sub != "none":
        mode = "transcode"
    elif video_ok and audio_ok and ext in VIDEO_DIRECT_EXT and audio == 0:
        mode = "direct"
    elif video_ok:
        mode = "remux"
    else:
        mode = "transcode"
    m = Media(path, "video", mode, info, encoder, audio=audio, sub=sub, sub_delay=sub_delay,
              offset=0.0 if mode == "direct" else start)
    if sub != "none":
        m.sub_file = make_sub_file(m)
        if not m.sub_file:
            m.sub = "none"
    return m


MODE_TEXT = {"direct": "eredeti fájl", "remux": "kép marad, hang átalakítva", "transcode": "átalakítva"}


# =========================================================================== HTTP: média kiszolgálás
STREAMS = {"media": None, "procs": set(), "lock": threading.Lock()}


def kill_streams():
    with STREAMS["lock"]:
        procs = list(STREAMS["procs"])
        STREAMS["procs"].clear()
    for p in procs:
        try:
            p.kill()
        except OSError:
            pass


def cast(dev, media):
    ip = local_ip_for(dev.host)
    url = f"http://{ip}:{PORT}{media.url_path}"
    proto = f"http-get:*:{media.mime}:{media.features}"
    size = f' size="{media.size}"' if media.size else ""
    dur = f' duration="{s_to_hms(media.duration)}.000"' if media.duration and media.mode == "direct" else ""
    art = (f"<upnp:albumArtURI>{escape(f'http://{ip}:{PORT}/c/{media.token}.jpg')}</upnp:albumArtURI>"
           if media.kind == "audio" else "")
    didl = ('<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
            'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
            f'<item id="0" parentID="-1" restricted="1"><dc:title>{escape(media.title)}</dc:title>'
            f'<upnp:class>{media.upnp_class}</upnp:class>{art}'
            f'<res protocolInfo="{escape(proto)}"{size}{dur}>{escape(url)}</res></item></DIDL-Lite>')
    try:
        soap(dev, "Stop", [("InstanceID", 0)])
    except Exception:
        pass
    for _ in range(20):  # amíg az előző megy, a TV "Transport locked" (705) hibát ad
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
        pass
    return url


THUMB_SEM = threading.Semaphore(2)


def thumbnail(path, size=360):
    """Kis előnézeti kép (videóból képkocka, zenéből borító, fotóból kicsinyítés). None, ha nincs."""
    if not FFMPEG:
        return None
    out = _cache_name(path, f".t{size}.jpg")
    none = out + ".none"
    if os.path.exists(out):
        return out
    if os.path.exists(none):
        return None
    k = kind_of(path)
    with THUMB_SEM:
        if os.path.exists(out):
            return out
        tries = []
        if k == "video":
            tries = [["-ss", "60"], ["-ss", "5"], []]
        elif k in ("audio", "image"):
            tries = [[]]
        for pre in tries:
            cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-y", *pre, "-i", path]
            if k == "audio":
                cmd += ["-an", "-map", "0:v:0"]
            cmd += ["-frames:v", "1", "-vf", f"scale={size}:-2", "-q:v", "5", out]
            try:
                r = subprocess.run(cmd, capture_output=True, creationflags=NO_WINDOW, timeout=40)
            except subprocess.TimeoutExpired:
                continue
            if r.returncode == 0 and os.path.exists(out) and os.path.getsize(out) > 0:
                return out
        open(none, "w").close()
        return None


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    server_version = "TeVecske/" + VERSION

    def log_message(self, fmt, *args):
        pass

    # ----------------------------------------------------------- segédek
    def _local(self):
        a = self.client_address[0]
        return a in ("127.0.0.1", "::1") or a in _local_ips()

    def _json(self, obj, code=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _bytes(self, data, ctype, cache=False):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "max-age=86400" if cache else "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    def _query(self):
        return urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)

    # ----------------------------------------------------------- útvonalak
    def do_HEAD(self):
        if self.path.startswith("/m/"):
            self._media(True)
        else:
            self.send_response(200)
            self.end_headers()

    def do_GET(self):
        route = urllib.parse.urlparse(self.path).path
        try:
            if route.startswith("/m/"):
                return self._media(False)
            if route.startswith("/c/"):
                m = STREAMS["media"]
                t = thumbnail(m.path, 600) if m and route.startswith(f"/c/{m.token}") else None
                if not t:
                    return self.send_error(404)
                with open(t, "rb") as f:
                    return self._bytes(f.read(), "image/jpeg")
            if route in ("/", "/index.html"):
                with open(WEB_FILE, "rb") as f:
                    return self._bytes(f.read(), "text/html; charset=utf-8")
            if route == "/api/state":
                return self._json(PLAYER.state(local=self._local()))
            if route == "/api/browse":
                return self._json(browse((self._query().get("path") or [""])[0], self._local()))
            if route == "/api/thumb":
                p = (self._query().get("path") or [""])[0]
                if not (allowed(p) or self._local()) or not os.path.isfile(p):
                    return self.send_error(404)
                t = thumbnail(p)
                if not t:
                    return self.send_error(404)
                with open(t, "rb") as f:
                    return self._bytes(f.read(), "image/jpeg", cache=True)
            if route == "/api/qr.svg":
                return self._bytes(qr_svg(phone_url()).encode(), "image/svg+xml")
            if route == "/favicon.ico":
                return self.send_error(404)
            self.send_error(404)
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
            pass

    def do_POST(self):
        route = urllib.parse.urlparse(self.path).path
        try:
            if route == "/api/upload":
                return self._upload()
            body = self._body()
            if route == "/api/play":
                p = body.get("path", "")
                if not os.path.isfile(p) or not (allowed(p) or self._local()):
                    return self._json({"ok": False, "error": "Ehhez a fájlhoz nincs hozzáférés."}, 403)
                PLAYER.play_async(p, start=float(body.get("start") or 0))
                return self._json({"ok": True})
            if route == "/api/cmd":
                ok, err = PLAYER.command(body.get("cmd", ""), body.get("value"))
                return self._json({"ok": ok, "error": err})
            if route == "/api/settings":
                for k in ("autoplay", "slideshow", "mode", "sub_auto"):
                    if k in body:
                        STORE.set(k, body[k])
                if "tv" in body:
                    PLAYER.select_tv(body["tv"])
                return self._json({"ok": True})
            if route == "/api/tv/search":
                PLAYER.search_async()
                return self._json({"ok": True})
            if route == "/api/favorites":
                if not self._local():
                    return self._json({"ok": False, "error": "Mappát csak a számítógépen lehet hozzáadni."}, 403)
                if body.get("add"):
                    if not os.path.isdir(body["add"]):
                        return self._json({"ok": False, "error": "Nincs ilyen mappa."}, 400)
                    STORE.add_favorite(body["add"])
                if body.get("remove"):
                    STORE.remove_favorite(body["remove"])
                return self._json({"ok": True})
            self.send_error(404)
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
            pass

    # ----------------------------------------------------------- feltöltés telefonról
    def _upload(self):
        name = urllib.parse.unquote(self.headers.get("X-Filename", "")).strip()
        name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", os.path.basename(name))[:180] or "feltoltes"
        if not kind_of(name) and os.path.splitext(name)[1].lower() not in SUB_EXT:
            return self._json({"ok": False, "error": "Csak videót, zenét, fotót vagy feliratot lehet feltölteni."}, 400)
        n = int(self.headers.get("Content-Length") or 0)
        os.makedirs(UPLOAD_DIR, exist_ok=True)
        base, ext = os.path.splitext(name)
        dest, i = os.path.join(UPLOAD_DIR, name), 1
        while os.path.exists(dest):
            dest, i = os.path.join(UPLOAD_DIR, f"{base} ({i}){ext}"), i + 1
        tmp = dest + ".part"
        left = n
        try:
            with open(tmp, "wb") as f:
                while left > 0:
                    chunk = self.rfile.read(min(1 << 20, left))
                    if not chunk:
                        break
                    f.write(chunk)
                    left -= len(chunk)
        except OSError:
            left = 1
        if left > 0:
            try:
                os.remove(tmp)
            except OSError:
                pass
            return self._json({"ok": False, "error": "Megszakadt a feltöltés."}, 400)
        os.replace(tmp, dest)
        PLAYER.note(f"Feltöltve: {os.path.basename(dest)}")
        return self._json({"ok": True, "path": dest, "folder": UPLOAD_DIR})

    # ----------------------------------------------------------- média a TV-nek
    def _media(self, head):
        m = STREAMS["media"]
        if not m or urllib.parse.urlparse(self.path).path != m.url_path:
            return self.send_error(404)
        if m.mode == "direct":
            return self._file(m, head)
        return self._stream(m, head)

    def _common(self, m):
        self.send_header("Content-Type", m.mime)
        self.send_header("transferMode.dlna.org", "Interactive" if m.kind == "image" else "Streaming")
        self.send_header("contentFeatures.dlna.org", m.features)
        self.send_header("Connection", "close")

    def _file(self, m, head):
        size = os.path.getsize(m.serve_path)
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
        self._common(m)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if head:
            return
        left = end - start + 1
        try:
            with open(m.serve_path, "rb") as f:
                f.seek(start)
                while left > 0:
                    chunk = f.read(min(256 * 1024, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except OSError:
            pass

    def _stream(self, m, head):
        self.send_response(200)
        self._common(m)
        self.send_header("Accept-Ranges", "none")
        self.end_headers()
        if head:
            return
        with open(FFMPEG_LOG, "ab") as logf:
            p = subprocess.Popen(m.ffmpeg_cmd(), stdout=subprocess.PIPE, stdin=subprocess.DEVNULL,
                                 stderr=logf, creationflags=NO_WINDOW)
        with STREAMS["lock"]:
            STREAMS["procs"].add(p)
        sent = 0
        try:
            while True:
                chunk = p.stdout.read(188 * 700)
                if not chunk:
                    break
                self.wfile.write(chunk)
                sent += len(chunk)
        except OSError:
            pass
        finally:
            try:
                p.kill()
            except OSError:
                pass
            with STREAMS["lock"]:
                STREAMS["procs"].discard(p)
            if sent == 0 and p.wait() not in (0, None) and STREAMS["media"] is m:
                PLAYER.note(f"Az átalakítás nem sikerült. Részletek: {FFMPEG_LOG}")


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = False


def browse(path, local):
    favs = STORE.favorites()
    if not path:
        return {"path": "", "name": "Könyvtár", "parent": None, "favorites": favs,
                "dirs": [{"name": os.path.basename(p.rstrip("\\/")) or p, "path": p} for p in favs], "files": []}
    if not os.path.isdir(path) or not (allowed(path) or local):
        return {"error": "Ehhez a mappához nincs hozzáférés.", "path": "", "dirs": [], "files": [], "favorites": favs}
    path = os.path.normpath(path)
    dirs, files = [], []
    try:
        entries = sorted(os.scandir(path), key=lambda e: natural_key(e.name))
    except OSError as e:
        return {"error": str(e), "path": path, "dirs": [], "files": [], "favorites": favs}
    resume = STORE.get("resume")
    for e in entries:
        if e.name.startswith((".", "$")):
            continue
        try:
            if e.is_dir():
                dirs.append({"name": e.name, "path": e.path})
            elif kind_of(e.name):
                r = resume.get(e.path)
                files.append({"name": e.name, "path": e.path, "kind": kind_of(e.name),
                              "size": e.stat().st_size, "resume": r})
        except OSError:
            continue
    parent = os.path.dirname(path)
    is_root = any(os.path.normcase(path) == os.path.normcase(os.path.normpath(f)) for f in favs)
    if is_root or parent == path or not (allowed(parent) or local):
        parent = ""
    return {"path": path, "name": os.path.basename(path) or path, "parent": parent, "favorites": favs,
            "dirs": dirs, "files": files}


# =========================================================================== lejátszó (a TV vezérlése)
class Player:
    def __init__(self):
        self.lock = threading.RLock()
        self.devices, self.device = [], None
        self.media, self.playlist, self.index = None, [], -1
        self.tv_state, self.pos, self.dur, self.volume = "", 0.0, 0.0, None
        self.user_stopped, self.busy_until, self.searching = True, 0.0, False
        self.est_media, self.est_pos, self.est_t = None, 0.0, 0.0
        self.last_save, self.slide_t, self.slide_paused, self.last_vol = 0.0, 0.0, False, 0.0
        self.encoder, self.fails = "x264", 0
        self.log = []
        self.job = None

    # ----------------------------------------------------------- napló
    def note(self, msg):
        with self.lock:
            self.log.append((time.strftime("%H:%M:%S"), msg))
            self.log = self.log[-40:]
        log_line(msg)

    # ----------------------------------------------------------- TV
    def search_async(self):
        if self.searching:
            return
        self.searching = True

        def run():
            try:
                found = discover()
                with self.lock:
                    self.devices = found
                    want = STORE.get("tv")
                    pick = next((d for d in found if d.name == want), None) or \
                        (self.device if self.device and any(d.avt_url == self.device.avt_url for d in found) else None) or \
                        (found[0] if found else None)
                    self.device = pick
                if found:
                    self.note("Talált TV: " + ", ".join(d.label for d in found))
                    self._read_volume()
                else:
                    self.note("Nem találtam TV-t. Be van kapcsolva, és ugyanazon a hálózaton van?")
            finally:
                self.searching = False

        threading.Thread(target=run, daemon=True).start()

    def select_tv(self, name):
        with self.lock:
            d = next((d for d in self.devices if d.name == name or d.label == name), None)
            if d:
                self.device = d
                STORE.set("tv", d.name)

    def _read_volume(self):
        dev = self.device
        if not dev or not dev.rc_url:
            return
        try:
            self.volume = int(_tag(soap(dev, "GetVolume", [("InstanceID", 0), ("Channel", "Master")], timeout=3,
                                        service="rc"), "CurrentVolume") or 0)
        except Exception:
            pass

    # ----------------------------------------------------------- lejátszás
    def _playlist_for(self, path):
        folder, k = os.path.dirname(path), kind_of(path)
        try:
            names = sorted((n for n in os.listdir(folder) if kind_of(n) == k), key=natural_key)
        except OSError:
            names = [os.path.basename(path)]
        lst = [os.path.join(folder, n) for n in names]
        if path not in lst:
            lst = [path]
        return lst, lst.index(path)

    def play_async(self, path, start=0.0, **kw):
        threading.Thread(target=self._play_safe, args=(path, start), kwargs=kw, daemon=True).start()

    def _play_safe(self, path, start, **kw):
        try:
            self.play(path, start, **kw)
        except Exception as e:
            self.note(f"Hiba: {e}")
            with self.lock:
                self.busy_until = 0

    def play(self, path, start=0.0, audio=0, sub=None, sub_delay=0.0, keep_playlist=False):
        with self.lock:
            dev = self.device
            if not dev:
                raise RuntimeError("Nincs kiválasztott TV. Kapcsold be, és keresd meg újra.")
            self._save_resume()
            self.busy_until = time.time() + 15
            if not keep_playlist:
                self.playlist, self.index = self._playlist_for(path)
            self.note(f"Indítás: {os.path.basename(path)}…")
            m = prepare(path, self.encoder, audio=audio, sub=sub, sub_delay=sub_delay, start=start)
            kill_streams()
            STREAMS["media"] = m
            self.media = m
            self.user_stopped = False
            self.pos, self.dur, self.tv_state = start, m.duration, "TRANSITIONING"
            self.est_media = None
            cast(dev, m)
            self.slide_t, self.slide_paused = time.time(), False
            STORE.set("last_dir", os.path.dirname(path))
            extra = ""
            if m.sub != "none":
                extra = ", felirattal"
            self.note(f"A TV-n: {m.title} ({MODE_TEXT[m.mode]}{extra})")
            self.busy_until = time.time() + (1 if m.kind == "image" else 8)
            self.slide_t = time.time()
        if m.mode == "direct" and start > 3 and m.kind != "image":
            self._seek_when_playing(dev, m, start)

    def _seek_when_playing(self, dev, m, target):
        for _ in range(30):
            time.sleep(0.5)
            if self.media is not m:
                return
            try:
                if _tag(soap(dev, "GetTransportInfo", [("InstanceID", 0)], timeout=3), "CurrentTransportState") == "PLAYING":
                    break
            except Exception:
                pass
        try:
            time.sleep(0.8)
            soap(dev, "Seek", [("InstanceID", 0), ("Unit", "REL_TIME"), ("Target", s_to_hms(target))])
            self.note(f"Folytatás innen: {s_to_hms(target)}")
        except Exception as e:
            self.note(f"Nem sikerült odaugrani: {e}")

    def _restart_at(self, pos, **changes):
        m = self.media
        if not m:
            return
        opts = dict(audio=m.audio, sub=m.sub, sub_delay=m.sub_delay)
        opts.update(changes)
        self.play(m.path, start=pos, keep_playlist=True, **opts)

    def _save_resume(self):
        m = self.media
        if m and m.kind == "video" and self.pos > 0:
            STORE.save_resume(m.path, self.pos, self.dur or m.duration)

    def step(self, delta, auto=False):
        with self.lock:
            if not self.playlist:
                return False
            i = self.index + delta
            if not 0 <= i < len(self.playlist):
                return False
            self.index = i
            path = self.playlist[i]
        r = STORE.resume_of(path) if kind_of(path) == "video" else None
        self.play(path, start=r["pos"] if r else 0.0, keep_playlist=True)
        if auto:
            self.note("Automatikusan a következő: " + os.path.basename(path))
        return True

    def command(self, cmd, value=None):
        dev, m = self.device, self.media
        try:
            if cmd == "stop":
                with self.lock:
                    self._save_resume()
                    self.user_stopped = True
                    STREAMS["media"] = None
                    kill_streams()
                if dev:
                    soap(dev, "Stop", [("InstanceID", 0)])
                self.tv_state = "STOPPED"
                self.note("Leállítva.")
                return True, None
            if not dev:
                return False, "Nincs kiválasztott TV."
            if cmd == "volume":
                v = max(0, min(100, int(value)))
                soap(dev, "SetVolume", [("InstanceID", 0), ("Channel", "Master"), ("DesiredVolume", v)], service="rc")
                self.volume = v
                return True, None
            if cmd == "mute":
                soap(dev, "SetMute", [("InstanceID", 0), ("Channel", "Master"), ("DesiredMute", 1 if value else 0)],
                     service="rc")
                return True, None
            if not m:
                return False, "Nincs mit vezérelni, előbb indíts el valamit."
            if cmd in ("toggle", "pause", "resume"):
                playing = self.tv_state == "PLAYING"
                if m.kind == "image":
                    self.slide_paused = not self.slide_paused if cmd == "toggle" else cmd == "pause"
                    self.slide_t = time.time()
                    self.note("Diavetítés szünetel." if self.slide_paused else "Diavetítés megy tovább.")
                    return True, None
                if cmd == "pause" or (cmd == "toggle" and playing):
                    soap(dev, "Pause", [("InstanceID", 0)])
                    self.tv_state = "PAUSED_PLAYBACK"
                else:
                    soap(dev, "Play", [("InstanceID", 0), ("Speed", 1)])
                    self.tv_state = "PLAYING"
                return True, None
            if cmd in ("next", "prev"):
                i = self.index + (1 if cmd == "next" else -1)
                if not 0 <= i < len(self.playlist):
                    return False, "Nincs több fájl ebben a mappában."
                self._in_thread(lambda: self.step(1 if cmd == "next" else -1))
                return True, None
            if cmd in ("seek", "skip"):
                if m.kind == "image":
                    return False, "Fotónál nincs tekerés."
                target = float(value) if cmd == "seek" else self.pos + float(value)
                total = self.dur or m.duration
                target = max(0.0, min(target, total - 2 if total else target))
                self.pos = target
                self.est_media, self.est_pos, self.est_t = m, target, time.time()
                self.busy_until = time.time() + 6
                if m.mode == "direct":
                    soap(dev, "Seek", [("InstanceID", 0), ("Unit", "REL_TIME"), ("Target", s_to_hms(target))])
                else:
                    self._in_thread(lambda: self._restart_at(target))
                return True, None
            if cmd == "audio":
                pos = self.pos
                self._in_thread(lambda: self._restart_at(pos, audio=int(value)))
                return True, None
            if cmd == "sub":
                pos = self.pos
                self._in_thread(lambda: self._restart_at(pos, sub=str(value)))
                return True, None
            if cmd == "subdelay":
                if m.sub == "none":
                    return False, "Nincs bekapcsolt felirat."
                pos, d = self.pos, round(m.sub_delay + float(value), 1)
                self._in_thread(lambda: self._restart_at(pos, sub_delay=d))
                self.note(f"Felirat eltolása: {d:+.1f} mp")
                return True, None
            return False, "Ismeretlen parancs."
        except Exception as e:
            self.note(f"Hiba: {e}")
            return False, str(e)

    def _in_thread(self, fn):
        def run():
            try:
                fn()
            except Exception as e:
                self.note(f"Hiba: {e}")
        threading.Thread(target=run, daemon=True).start()
        return True

    # ----------------------------------------------------------- figyelés
    def monitor(self):
        while True:
            time.sleep(1.0)
            dev, m = self.device, self.media
            if not dev:
                continue
            now = time.time()
            if now - self.last_vol > 10:
                self.last_vol = now
                self._read_volume()
            if not m or self.user_stopped:
                continue
            try:
                st, rel, dur = tv_status(dev)
                self.fails = 0
            except Exception:
                self.fails += 1
                if self.fails == 5:
                    self.note("A TV nem válaszol. Lehet, hogy kikapcsolták.")
                continue
            if self.media is not m:
                continue
            prev = self.tv_state
            self.tv_state = st
            if m.kind == "image":
                secs = max(2, int(STORE.get("slideshow") or 8))
                if not self.slide_paused and now > self.busy_until and now - self.slide_t >= secs:
                    if not self.step(1, auto=False):
                        self.slide_paused = True
                continue
            rel_s = hms_to_s(rel)
            total = m.duration or hms_to_s(dur)
            stopped = st in ("STOPPED", "NO_MEDIA_PRESENT")
            if not stopped:
                if m.mode == "direct" or rel_s > 0:
                    pos = m.offset + rel_s
                else:  # átalakított streamnél a TV nem mondja meg az időt, magunk számoljuk
                    if self.est_media is not m:
                        self.est_media, self.est_pos = m, m.offset
                    elif st == "PLAYING":
                        self.est_pos += now - self.est_t
                    pos = self.est_pos
                self.est_t = now
                if now > self.busy_until or pos > 0:
                    self.pos = min(pos, total) if total else pos
            self.dur = total
            if st == "PLAYING" and now - self.last_save > 10:
                self.last_save = now
                self._save_resume()
            if stopped and prev in ("PLAYING", "TRANSITIONING", "PAUSED_PLAYBACK") and now > self.busy_until:
                if total and self.pos >= total - 25:
                    if m.kind == "video":
                        STORE.clear_resume(m.path)
                    if STORE.get("autoplay") and self.step(1, auto=True):
                        continue
                    self.note("Vége.")
                self.user_stopped = True
                self._save_resume()

    # ----------------------------------------------------------- állapot a felületeknek
    def state(self, local=False):
        m, dev = self.media, self.device
        playing = None
        if m:
            playing = {
                "title": m.title, "path": m.path, "kind": m.kind, "mode": m.mode, "mode_text": MODE_TEXT[m.mode],
                "state": self.tv_state, "pos": round(self.pos, 1), "dur": round(self.dur or m.duration, 1),
                "audio": m.audio, "audios": audio_options(m.info) if m.kind == "video" else [],
                "sub": m.sub, "subs": sub_options(m.info) if m.kind == "video" else [],
                "sub_delay": m.sub_delay, "stopped": self.user_stopped,
                "has_next": self.index + 1 < len(self.playlist), "has_prev": self.index > 0,
                "index": self.index + 1, "count": len(self.playlist),
                "folder": os.path.dirname(m.path), "slide_paused": self.slide_paused,
                "can_seek": m.kind != "image",
                "next": os.path.basename(self.playlist[self.index + 1]) if self.index + 1 < len(self.playlist) else None,
            }
        return {
            "app": APP, "version": VERSION, "local": local, "url": phone_url(),
            "tv": {"name": dev.name, "label": dev.label, "volume": self.volume, "has_volume": bool(dev.rc_url)} if dev else None,
            "tvs": [d.label for d in self.devices], "searching": self.searching,
            "playing": playing,
            "settings": {k: STORE.get(k) for k in ("autoplay", "slideshow", "mode", "sub_auto")},
            "log": [f"{t}  {msg}" for t, msg in self.log[-8:]],
            "ffmpeg": bool(FFMPEG), "encoder": self.encoder,
        }


PLAYER = Player()


def phone_url():
    dev = PLAYER.device
    return f"http://{local_ip_for(dev.host if dev else None)}:{PORT}/"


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


# =========================================================================== QR-kód (a telefonos címhez)
def _gf_mul(x, y):
    z = 0
    for i in range(7, -1, -1):
        z = (z << 1) ^ ((z >> 7) * 0x11D)
        z ^= ((y >> i) & 1) * x
    return z


def _rs_divisor(degree):
    result = [0] * (degree - 1) + [1]
    root = 1
    for _ in range(degree):
        for j in range(degree):
            result[j] = _gf_mul(result[j], root)
            if j + 1 < degree:
                result[j] ^= result[j + 1]
        root = _gf_mul(root, 0x02)
    return result


def _rs_remainder(data, divisor):
    result = [0] * len(divisor)
    for b in data:
        factor = b ^ result.pop(0)
        result.append(0)
        for i, coef in enumerate(divisor):
            result[i] ^= _gf_mul(coef, factor)
    return result


_ECC_L = [0, 7, 10, 15, 20, 26, 18, 20, 24, 30, 18]
_BLK_L = [0, 1, 1, 1, 1, 1, 2, 2, 2, 2, 4]


def _raw_modules(ver):
    r = (16 * ver + 128) * ver + 64
    if ver >= 2:
        na = ver // 7 + 2
        r -= (25 * na - 10) * na - 55
        if ver >= 7:
            r -= 36
    return r


def qr_matrix(text):
    """Egyszerű QR-kód (bájt mód, L hibajavítás, 1–10. verzió)."""
    data = text.encode("utf-8")
    for ver in range(1, 11):
        cap = _raw_modules(ver) // 8 - _ECC_L[ver] * _BLK_L[ver]
        ccbits = 8 if ver <= 9 else 16
        if 4 + ccbits + 8 * len(data) <= cap * 8:
            break
    else:
        raise ValueError("túl hosszú szöveg a QR-kódhoz")
    bits = []

    def put(val, n):
        bits.extend((val >> i) & 1 for i in range(n - 1, -1, -1))

    put(4, 4)
    put(len(data), ccbits)
    for b in data:
        put(b, 8)
    put(0, min(4, cap * 8 - len(bits)))
    put(0, (-len(bits)) % 8)
    pad = 0xEC
    while len(bits) < cap * 8:
        put(pad, 8)
        pad ^= 0xEC ^ 0x11
    words = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]
    nb, ecl, raw = _BLK_L[ver], _ECC_L[ver], _raw_modules(ver) // 8
    nshort, shortlen = nb - raw % nb, raw // nb
    div = _rs_divisor(ecl)
    blocks, k = [], 0
    for i in range(nb):
        dl = shortlen - ecl + (0 if i < nshort else 1)
        dat = words[k:k + dl]
        k += dl
        ecc = _rs_remainder(dat, div)
        if i < nshort:
            dat = dat + [0]
        blocks.append(dat + ecc)
    final = []
    for i in range(len(blocks[0])):
        for j, blk in enumerate(blocks):
            if i != shortlen - ecl or j >= nshort:
                final.append(blk[i])

    size = ver * 4 + 17
    mod = [[False] * size for _ in range(size)]
    fn = [[False] * size for _ in range(size)]

    def setf(x, y, dark):
        mod[y][x] = dark
        fn[y][x] = True

    for i in range(size):
        setf(6, i, i % 2 == 0)
        setf(i, 6, i % 2 == 0)
    for cx, cy in ((3, 3), (size - 4, 3), (3, size - 4)):
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                x, y = cx + dx, cy + dy
                if 0 <= x < size and 0 <= y < size:
                    setf(x, y, max(abs(dx), abs(dy)) not in (2, 4))
    if ver > 1:
        na = ver // 7 + 2
        step = (ver * 8 + na * 3 + 5) // (na * 4 - 4) * 2
        pos = [6] + [size - 7 - i * step for i in range(na - 1)][::-1]
        for i, ax in enumerate(pos):
            for j, ay in enumerate(pos):
                if (i == 0 and j == 0) or (i == 0 and j == na - 1) or (i == na - 1 and j == 0):
                    continue
                for dy in range(-2, 3):
                    for dx in range(-2, 3):
                        setf(ax + dx, ay + dy, max(abs(dx), abs(dy)) != 1)
    mask = 0

    def draw_format():
        d = (1 << 3) | mask  # L szint = 01
        rem = d
        for _ in range(10):
            rem = (rem << 1) ^ ((rem >> 9) * 0x537)
        b = ((d << 10) | rem) ^ 0x5412
        bit = lambda i: (b >> i) & 1 == 1
        for i in range(6):
            setf(8, i, bit(i))
        setf(8, 7, bit(6))
        setf(8, 8, bit(7))
        setf(7, 8, bit(8))
        for i in range(9, 15):
            setf(14 - i, 8, bit(i))
        for i in range(8):
            setf(size - 1 - i, 8, bit(i))
        for i in range(8, 15):
            setf(8, size - 15 + i, bit(i))
        setf(8, size - 8, True)

    draw_format()
    if ver >= 7:
        rem = ver
        for _ in range(12):
            rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
        b = (ver << 12) | rem
        for i in range(18):
            dark = (b >> i) & 1 == 1
            a, c = size - 11 + i % 3, i // 3
            setf(a, c, dark)
            setf(c, a, dark)
    i, right = 0, size - 1
    while right >= 1:
        if right == 6:
            right = 5
        for vert in range(size):
            for j in range(2):
                x = right - j
                y = size - 1 - vert if ((right + 1) & 2) == 0 else vert
                if not fn[y][x] and i < len(final) * 8:
                    mod[y][x] = (final[i >> 3] >> (7 - (i & 7))) & 1 == 1
                    i += 1
        right -= 2
    for y in range(size):
        for x in range(size):
            if not fn[y][x] and (x + y) % 2 == 0:
                mod[y][x] = not mod[y][x]
    draw_format()
    return mod


def qr_svg(text, scale=8, border=3):
    m = qr_matrix(text)
    n = len(m) + border * 2
    rects = "".join(f'<rect x="{x + border}" y="{y + border}" width="1" height="1"/>'
                    for y, row in enumerate(m) for x, v in enumerate(row) if v)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {n} {n}" width="{n * scale}" height="{n * scale}" '
            f'shape-rendering="crispEdges"><rect width="{n}" height="{n}" fill="#fff"/><g fill="#000">{rects}</g></svg>')


# =========================================================================== PC-s ablak
def run_gui(initial_file):
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox

    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass

    BG, CARD, FG, MUTED, ACCENT = "#14161c", "#1e2129", "#f2f3f5", "#9aa0ab", "#ff6b4a"
    root = tk.Tk()
    root.title(APP)
    root.configure(bg=BG)
    root.minsize(640, 520)
    icon = tk.PhotoImage(width=32, height=32)  # kis TV-ikon
    icon.put(ACCENT, to=(1, 5, 31, 26))
    icon.put("#1b1d24", to=(4, 8, 28, 23))
    icon.put("#ffd166", to=(9, 12, 13, 19))
    icon.put("#ffd166", to=(19, 12, 23, 19))
    icon.put(ACCENT, to=(10, 27, 22, 30))
    root.iconphoto(True, icon)

    st = ttk.Style()
    try:
        st.theme_use("clam")
    except tk.TclError:
        pass
    st.configure(".", background=BG, foreground=FG, fieldbackground=CARD, font=("Segoe UI", 10))
    st.configure("Card.TFrame", background=CARD)
    st.configure("TLabel", background=BG, foreground=FG)
    st.configure("Card.TLabel", background=CARD, foreground=FG)
    st.configure("Muted.TLabel", background=CARD, foreground=MUTED, font=("Segoe UI", 9))
    st.configure("Title.TLabel", background=BG, foreground=FG, font=("Segoe UI Semibold", 20))
    st.configure("Now.TLabel", background=CARD, foreground=FG, font=("Segoe UI Semibold", 13))
    st.configure("TButton", background=CARD, foreground=FG, borderwidth=0, padding=(10, 7), font=("Segoe UI", 10))
    st.map("TButton", background=[("active", "#2a2e38"), ("disabled", BG)], foreground=[("disabled", "#555")])
    st.configure("Accent.TButton", background=ACCENT, foreground="#fff", font=("Segoe UI Semibold", 11), padding=(14, 9))
    st.map("Accent.TButton", background=[("active", "#ff8466")])
    st.configure("Big.TButton", font=("Segoe UI Symbol", 14), padding=(10, 6))
    st.configure("TCheckbutton", background=BG, foreground=FG)
    st.map("TCheckbutton", background=[("active", BG)])
    st.configure("TCombobox", fieldbackground=CARD, background=CARD, foreground=FG, arrowcolor=FG, bordercolor=CARD)
    st.map("TCombobox", fieldbackground=[("readonly", CARD)], foreground=[("readonly", FG)],
           selectbackground=[("readonly", CARD)], selectforeground=[("readonly", FG)])
    root.option_add("*TCombobox*Listbox.background", CARD)
    root.option_add("*TCombobox*Listbox.foreground", FG)
    st.configure("Horizontal.TScale", background=CARD, troughcolor="#2a2e38")

    outer = ttk.Frame(root, padding=16)
    outer.pack(fill="both", expand=True)
    outer.columnconfigure(0, weight=1)

    head = ttk.Frame(outer)
    head.grid(row=0, column=0, columnspan=2, sticky="ew")
    head.columnconfigure(1, weight=1)
    ttk.Label(head, text=APP, style="Title.TLabel").grid(row=0, column=0, sticky="w")
    tv_var = tk.StringVar()
    tv_box = ttk.Combobox(head, textvariable=tv_var, state="readonly", width=32)
    tv_box.grid(row=0, column=2, sticky="e", padx=(8, 4))
    ttk.Button(head, text="Keresés", command=PLAYER.search_async).grid(row=0, column=3, sticky="e")
    tv_box.bind("<<ComboboxSelected>>", lambda e: PLAYER.select_tv(tv_var.get()))

    # --- most megy ---
    card = ttk.Frame(outer, style="Card.TFrame", padding=16)
    card.grid(row=1, column=0, sticky="nsew", pady=(14, 0))
    card.columnconfigure(0, weight=1)
    now_var = tk.StringVar(value="Semmi nem megy a TV-n")
    sub_var = tk.StringVar(value="Nyiss meg egy fájlt, vagy válassz a telefonon.")
    ttk.Label(card, textvariable=now_var, style="Now.TLabel", wraplength=420).grid(row=0, column=0, columnspan=2, sticky="w")
    ttk.Label(card, textvariable=sub_var, style="Muted.TLabel", wraplength=420).grid(row=1, column=0, columnspan=2, sticky="w", pady=(2, 10))

    pos_var = tk.DoubleVar(value=0)
    time_var = tk.StringVar(value="0:00:00 / 0:00:00")
    scale = ttk.Scale(card, from_=0, to=1, orient="horizontal", variable=pos_var)
    scale.grid(row=2, column=0, sticky="ew")
    ttk.Label(card, textvariable=time_var, style="Muted.TLabel", width=18, anchor="e").grid(row=2, column=1, padx=(8, 0))

    ctr = ttk.Frame(card, style="Card.TFrame")
    ctr.grid(row=3, column=0, columnspan=2, pady=(12, 4))
    ui = {"drag": False}

    def cmd(c, v=None):
        threading.Thread(target=lambda: PLAYER.command(c, v), daemon=True).start()

    for i, (txt, c, v) in enumerate([("⏮", "prev", None), ("⏪", "skip", -30), ("⏯", "toggle", None),
                                      ("⏩", "skip", 30), ("⏭", "next", None), ("⏹", "stop", None)]):
        ttk.Button(ctr, text=txt, style="Big.TButton", width=3, command=lambda c=c, v=v: cmd(c, v)).grid(row=0, column=i, padx=3)

    volf = ttk.Frame(card, style="Card.TFrame")
    volf.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(8, 0))
    volf.columnconfigure(1, weight=1)
    ttk.Label(volf, text="Hangerő", style="Card.TLabel").grid(row=0, column=0, padx=(0, 6))
    vol_var = tk.DoubleVar(value=0)
    vol = ttk.Scale(volf, from_=0, to=60, orient="horizontal", variable=vol_var)
    vol.grid(row=0, column=1, sticky="ew")
    vol_lbl = ttk.Label(volf, text="", style="Muted.TLabel", width=4)
    vol_lbl.grid(row=0, column=2, padx=(6, 0))
    vol.bind("<ButtonPress-1>", lambda e: ui.update(vol_drag=True))

    def vol_release(e):
        ui["vol_drag"] = False
        cmd("volume", int(vol_var.get()))

    vol.bind("<ButtonRelease-1>", vol_release)

    def scale_value(event):
        return max(0.0, min(1.0, event.x / max(scale.winfo_width(), 1))) * float(scale.cget("to"))

    def on_press(e):
        ui["drag"] = True
        pos_var.set(scale_value(e))
        return "break"

    def on_motion(e):
        if ui["drag"]:
            pos_var.set(scale_value(e))
            time_var.set(f"{s_to_hms(pos_var.get())} / {s_to_hms(float(scale.cget('to')))}")
        return "break"

    def on_release(e):
        if ui["drag"]:
            ui["drag"] = False
            cmd("seek", scale_value(e))
        return "break"

    scale.bind("<ButtonPress-1>", on_press)
    scale.bind("<B1-Motion>", on_motion)
    scale.bind("<ButtonRelease-1>", on_release)

    # --- jobb oldal: QR ---
    side = ttk.Frame(outer, style="Card.TFrame", padding=14)
    side.grid(row=1, column=1, sticky="ns", pady=(14, 0), padx=(14, 0))
    ttk.Label(side, text="Távirányító a telefonon", style="Card.TLabel", font=("Segoe UI Semibold", 10)).pack(anchor="w")
    qr_canvas = tk.Canvas(side, width=180, height=180, bg="#fff", highlightthickness=0)
    qr_canvas.pack(pady=(8, 6))
    url_var = tk.StringVar()
    ttk.Label(side, textvariable=url_var, style="Muted.TLabel").pack()
    ttk.Label(side, text="Olvasd be a telefon kamerájával.\nUgyanazon a Wi-Fin kell lennie.", style="Muted.TLabel",
              justify="center").pack(pady=(4, 0))
    qr_state = {"url": None}

    def draw_qr(url):
        qr_canvas.delete("all")
        try:
            m = qr_matrix(url)
        except ValueError:
            return
        n = len(m) + 4
        cell = 180 / n
        for y, row in enumerate(m):
            for x, v in enumerate(row):
                if v:
                    qr_canvas.create_rectangle((x + 2) * cell, (y + 2) * cell, (x + 3) * cell, (y + 3) * cell,
                                               fill="#000", width=0)

    # --- alsó gombok ---
    bottom = ttk.Frame(outer)
    bottom.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(14, 0))
    for i in range(3):
        bottom.columnconfigure(i, weight=1)

    def open_file():
        start = STORE.get("last_dir") or os.path.expanduser("~")
        exts = " ".join("*" + e for e in sorted(VIDEO_EXT | AUDIO_EXT | IMAGE_EXT))
        p = filedialog.askopenfilename(title="Mit játsszunk a TV-n?", initialdir=start,
                                       filetypes=[("Videó, zene, fotó", exts), ("Minden fájl", "*.*")])
        if p:
            start_file(os.path.normpath(p))

    def add_folder():
        p = filedialog.askdirectory(title="Mappa hozzáadása a könyvtárhoz", initialdir=STORE.get("last_dir") or "")
        if p:
            STORE.add_favorite(p)
            PLAYER.note(f"Könyvtárba felvéve: {os.path.normpath(p)}")

    ttk.Button(bottom, text="▶  Fájl megnyitása…", style="Accent.TButton", command=open_file).grid(row=0, column=0, sticky="ew", padx=(0, 6))
    ttk.Button(bottom, text="＋  Mappa a könyvtárba…", command=add_folder).grid(row=0, column=1, sticky="ew", padx=6)
    ttk.Button(bottom, text="☰  Könyvtár a böngészőben",
               command=lambda: webbrowser.open(f"http://127.0.0.1:{PORT}/")).grid(row=0, column=2, sticky="ew", padx=(6, 0))

    opts = ttk.Frame(outer)
    opts.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(10, 0))
    auto_var = tk.BooleanVar(value=STORE.get("autoplay"))
    ttk.Checkbutton(opts, text="Utána jöhet a következő rész / fájl", variable=auto_var,
                    command=lambda: STORE.set("autoplay", auto_var.get())).pack(side="left")
    subauto_var = tk.BooleanVar(value=STORE.get("sub_auto"))
    ttk.Checkbutton(opts, text="Felirat automatikusan, ha van", variable=subauto_var,
                    command=lambda: STORE.set("sub_auto", subauto_var.get())).pack(side="left", padx=(16, 0))

    log_var = tk.StringVar(value="")
    ttk.Label(outer, textvariable=log_var, foreground=MUTED, font=("Segoe UI", 9)).grid(row=4, column=0, columnspan=2, sticky="w", pady=(10, 0))

    def start_file(path):
        k = kind_of(path)
        if not k:
            messagebox.showwarning(APP, "Ezt a fájltípust nem tudom lejátszani.")
            return
        r = STORE.resume_of(path) if k == "video" else None
        start = 0.0
        if r:
            if messagebox.askyesno(APP, f"Legutóbb itt hagytad abba: {s_to_hms(r['pos'])}.\n\nFolytassuk innen?"):
                start = r["pos"]
        PLAYER.play_async(path, start=start)

    def refresh():
        s = PLAYER.state(local=True)
        labels = s["tvs"]
        if list(tv_box["values"]) != labels:
            tv_box["values"] = labels
        if s["tv"] and tv_var.get() != s["tv"]["label"]:
            tv_var.set(s["tv"]["label"])
        if not s["tv"]:
            tv_var.set("Keresem a TV-t…" if s["searching"] else "Nincs TV")
        p = s["playing"]
        if p:
            icon = {"video": "▶", "audio": "♫", "image": "▣"}[p["kind"]]
            now_var.set(f"{icon}  {p['title']}")
            names = {"PLAYING": "Megy", "PAUSED_PLAYBACK": "Szünet", "STOPPED": "Leállítva",
                     "TRANSITIONING": "Töltés…", "NO_MEDIA_PRESENT": "Leállítva"}
            bits = [names.get(p["state"], p["state"] or "…"), p["mode_text"]]
            if p["count"] > 1:
                bits.append(f"{p['index']}/{p['count']}")
            if p["next"] and s["settings"]["autoplay"] and p["kind"] != "image":
                bits.append("utána: " + p["next"])
            sub_var.set("  ·  ".join(bits))
            if p["dur"]:
                scale.configure(to=p["dur"])
            if not ui["drag"]:
                pos_var.set(p["pos"])
                time_var.set(f"{s_to_hms(p['pos'])} / {s_to_hms(p['dur'])}" if p["can_seek"] else "fotó")
        else:
            now_var.set("Semmi nem megy a TV-n")
            sub_var.set("Nyiss meg egy fájlt, vagy válassz a telefonon.")
        if s["tv"] and s["tv"]["volume"] is not None:
            vol_lbl.configure(text=str(s["tv"]["volume"]))
            if not ui.get("vol_drag"):
                vol_var.set(s["tv"]["volume"])
        if s["url"] != qr_state["url"]:
            qr_state["url"] = s["url"]
            url_var.set(s["url"])
            draw_qr(s["url"])
        log_var.set(s["log"][-1] if s["log"] else "")
        root.after(1000, refresh)

    def on_close():
        if PLAYER.media and not PLAYER.user_stopped:
            if not messagebox.askyesno(APP, "Ha bezárod a TéVécskét, a TV-n is leáll a lejátszás.\n\nBezárod?"):
                return
            PLAYER.command("stop")
        kill_streams()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    root.bind("<space>", lambda e: cmd("toggle"))
    root.bind("<Left>", lambda e: cmd("skip", -10))
    root.bind("<Right>", lambda e: cmd("skip", 10))
    refresh()
    if initial_file and os.path.isfile(initial_file):
        def wait_tv(n=0):
            if PLAYER.device:
                start_file(initial_file)
            elif n < 20:
                root.after(500, lambda: wait_tv(n + 1))
            else:
                messagebox.showwarning(APP, "Nem találom a TV-t. Kapcsold be, és nyomd meg a Keresés gombot.")
        root.after(600, wait_tv)
    root.mainloop()




def main():
    initial = sys.argv[1] if len(sys.argv) > 1 else None
    try:
        srv = Server(("0.0.0.0", PORT), Handler)
    except OSError:
        # már fut egy példány: annak adjuk át a fájlt, és nem nyitunk új ablakot
        if initial and os.path.isfile(initial):
            try:
                req = urllib.request.Request(f"http://127.0.0.1:{PORT}/api/play",
                                             data=json.dumps({"path": os.path.abspath(initial)}).encode(),
                                             headers={"Content-Type": "application/json"}, method="POST")
                OPENER.open(req, timeout=5).read()
                return
            except Exception:
                pass
        webbrowser.open(f"http://127.0.0.1:{PORT}/")
        return
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    threading.Thread(target=PLAYER.monitor, daemon=True).start()

    def enc():
        PLAYER.encoder = detect_encoder()
        PLAYER.note({"nvenc": "Átalakítás NVIDIA videókártyával.", "x264": "Átalakítás processzorral.",
                     "none": "Nincs ffmpeg: csak az eredeti fájlok mennek."}[PLAYER.encoder])

    threading.Thread(target=enc, daemon=True).start()
    PLAYER.search_async()
    if "--headless" in sys.argv:
        print(f"{APP} fut: {phone_url()}", flush=True)
        while True:
            time.sleep(3600)
    run_gui(initial if initial and not initial.startswith("--") else None)


if __name__ == "__main__":
    main()
