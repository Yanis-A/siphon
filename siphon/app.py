"""Siphon — a local, private media downloader built on yt-dlp.

Runs a tiny web server on 127.0.0.1 and drives yt-dlp in subprocesses,
so engine updates apply to the next download without a restart.
"""
from __future__ import annotations

import array
import importlib.util
import json
import logging
import logging.handlers
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.request
import uuid
import zipfile
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, urlparse

APP = "Siphon"
VERSION = "1.2.0"

ROOT = Path(__file__).resolve().parent          # .../Siphon/siphon
BASE = ROOT.parent                              # .../Siphon
WEB = ROOT / "web"
DATA = BASE / "data"
TMP = DATA / "tmp"
CACHE = DATA / "cache"
CONFIG_FILE = DATA / "config.json"
ENGINE_FILE = DATA / "engine.json"
LOG_FILE = DATA / "siphon.log"
WINDOW_PROFILE = DATA / "window"     # browser profiles Siphon's own window runs in, one per browser

DEFAULT_PORT = 8790
MAX_PARALLEL = 3
# Combien de temps un telechargement prive reste dans la liste une fois fini :
# assez pour voir qu'il a abouti, pas assez pour s'y attarder.
PRIVATE_GRACE = 8
IDLE_EXIT_SECONDS = 10 * 60          # quit when no page has polled for this long and nothing runs
# Once Siphon's own window is closed, a much shorter wait. Still over a minute:
# a browser tab left in the background may only poll once a minute.
WINDOW_EXIT_SECONDS = 90
WINDOW_SIZE = (860, 900)             # first opening; after that the window keeps what you gave it
WINDOW_MIN = (480, 420)
WINDOW_MAX_W = 900                  # the page is a 760 px column: any wider is empty margin
OPEN_IN = ("window", "tab")
ENGINE_UPDATE_EVERY = 20 * 3600      # yt-dlp: check roughly daily
DENO_UPDATE_EVERY = 7 * 24 * 3600    # deno: weekly is plenty
INFO_TIMEOUT = 150
SEARCH_RESULTS = 8                   # songs shown for a search by words

IS_WIN = os.name == "nt"
IS_MAC = sys.platform == "darwin"
NO_WINDOW = 0x08000000 if IS_WIN else 0  # CREATE_NO_WINDOW

# Browsers yt-dlp can read a cookie store from. Off by default: borrowing your
# session is a thing to switch on deliberately, not something to inherit.
COOKIE_BROWSERS = ("firefox", "chrome", "edge", "brave", "chromium", "opera", "vivaldi", "safari")

AUDIO_FORMATS = {"mp3", "wav", "flac", "m4a"}
MP3_BITRATES = {320, 256, 192, 128}
COVER_FORMATS = {"mp3", "flac", "m4a"}
# Audio-only containers whose codec can be rewritten as itself without loss,
# so a cut in them can land on the exact sample (see _split)
LOSSLESS_SUFFIXES = {".wav", ".flac"}
VIDEO_HEIGHTS = [2160, 1440, 1080, 720, 480, 360]

MEDIA_TYPES = {".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".flac": "audio/flac", ".wav": "audio/wav",
               ".opus": "audio/ogg", ".ogg": "audio/ogg", ".mp4": "video/mp4", ".webm": "video/webm"}
RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)")
# Decode at full rate: resampling down to a few kHz would low-pass the signal
# and flatten everything bright — a hi-hat-heavy set would read as near silence.
# The envelope is reduced in the time domain instead, which is what a waveform is.
PEAK_RATE = 44100       # mono samples per second asked of FFmpeg
ENVELOPE_HZ = 20        # envelope points per second kept while streaming
PEAK_BUCKETS = 1800     # columns in the drawn waveform

log = logging.getLogger("siphon")


# ───────────────────────────── utilities ─────────────────────────────

def setup_logging() -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    if sys.stderr is not None:  # pythonw has no console
        log.addHandler(logging.StreamHandler())


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def write_json(path: Path, data) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def console_python() -> str:
    """python.exe next to pythonw.exe, so children have stdout and no window pops up."""
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        cand = exe.with_name("python.exe")
        if cand.exists():
            return str(cand)
    return str(exe)


def scripts_dir() -> Path:
    return Path(console_python()).parent


def child_env() -> dict:
    env = dict(os.environ)
    env.update(PYTHONUTF8="1", PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    env["PATH"] = str(scripts_dir()) + os.pathsep + env.get("PATH", "")
    return env


def run_quiet(args, timeout=60) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=timeout, env=child_env(), stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)


def default_download_dir() -> Path:
    base = None
    if IS_WIN:
        try:
            import ctypes
            from ctypes import wintypes

            class GUID(ctypes.Structure):
                _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                            ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]

            u = uuid.UUID("374DE290-123F-4565-9164-39C4925E467B")  # FOLDERID_Downloads
            guid = GUID(u.fields[0], u.fields[1], u.fields[2], (ctypes.c_ubyte * 8)(*u.bytes[8:]))
            out = ctypes.c_wchar_p()
            fn = ctypes.windll.shell32.SHGetKnownFolderPath
            fn.argtypes = [ctypes.POINTER(GUID), wintypes.DWORD, wintypes.HANDLE, ctypes.POINTER(ctypes.c_wchar_p)]
            if fn(ctypes.byref(guid), 0, None, ctypes.byref(out)) == 0 and out.value:
                base = Path(out.value)
                ctypes.windll.ole32.CoTaskMemFree(out)
        except Exception:
            base = None
    if base is None:
        base = Path.home() / "Downloads"
    return base / APP


def human_version(text: str) -> str:
    m = re.search(r"\d+(?:\.\d+)+", text or "")
    return m.group(0) if m else ""


# ───────────────────────────── presets ─────────────────────────────

def normalize_preset(mode, fmt, quality) -> dict | None:
    """Validate a mode/format/quality triple. None when it is unusable."""
    if mode == "audio":
        if fmt not in AUDIO_FORMATS:
            return None
        if fmt == "mp3":
            try:
                quality = int(quality)
            except (TypeError, ValueError):
                quality = 320
            if quality not in MP3_BITRATES:
                quality = 320
        else:
            quality = None
    elif mode == "video":
        if fmt != "mp4":
            return None
        if quality != "best":
            try:
                quality = int(quality)
            except (TypeError, ValueError):
                quality = "best"
            if quality not in VIDEO_HEIGHTS:
                quality = "best"
    else:
        return None
    return {"mode": mode, "format": fmt, "quality": quality}


# ───────────────────────────── tracklists ─────────────────────────────

# a timestamp, not part of a longer run of digits or colons
TS_RE = re.compile(r"(?<![\d:])(\d{1,3}:[0-5]?\d(?::[0-5]?\d)?)(?![\d:])")
LEAD_JUNK = re.compile(r"^[\s\-–—~•·:.,|)\]\['\"<>*=_]+")
TAIL_JUNK = re.compile(r"[\s\-–—~•·:.,|(\[<>*=_]+$")
GAP = re.compile(r"\s{2,}")
TRACK_NO = re.compile(r"^(?:\d{1,3}\s*[.)\-–]|\(\d{1,3}\))\s*")
MAX_MARKS = 300


def parse_clock(text: str) -> int:
    parts = [int(p) for p in text.split(":")]
    return parts[0] * 60 + parts[1] if len(parts) == 2 else parts[0] * 3600 + parts[1] * 60 + parts[2]


def parse_tracklist(text: str, duration: int = 0) -> list[dict]:
    """Pull `12:34 Artist - Title` lines out of a description or a comment.

    Most mixes never carry real chapter markers: the split points live in the
    description, or in whichever comment someone took the time to write. One
    stray timestamp in a sentence is not a tracklist, hence the floor of two
    and the requirement that they climb.
    """
    found: list[tuple[int, str]] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        m = TS_RE.search(line)
        if not m:
            continue
        # cutting the timestamp out of the middle leaves a gap and loose punctuation
        rest = GAP.sub(" ", f"{line[:m.start()]} {line[m.end():]}".strip())
        rest = TRACK_NO.sub("", LEAD_JUNK.sub("", rest))
        title = TAIL_JUNK.sub("", LEAD_JUNK.sub("", rest)).strip()
        found.append((parse_clock(m.group(1)), title[:150]))
        if len(found) > MAX_MARKS:
            break
    # keep the first title seen for a given second, in reading order
    seen: dict[int, str] = {}
    for start, title in found:
        seen.setdefault(start, title)
    starts = sorted(seen)
    if duration:
        starts = [s for s in starts if s < duration - 1]
    if len(starts) < 2:
        return []
    return close_marks([{"start": s, "title": seen[s]} for s in starts], duration)


def close_marks(marks: list[dict], duration: int = 0) -> list[dict]:
    """Give each mark an end: the next one's start, the last one the duration."""
    out = []
    for i, m in enumerate(marks):
        end = marks[i + 1]["start"] if i + 1 < len(marks) else (duration or 0)
        if end and end <= m["start"]:
            continue
        out.append({"start": int(m["start"]), "end": int(end), "title": str(m.get("title") or "").strip()[:150]})
    return out


def sources_from_info(d: dict, duration: int) -> list[dict]:
    """Every place a tracklist was found, most trustworthy first.

    They are kept side by side rather than collapsed into one: the site's
    markers and a listener's list often disagree, and only the person doing the
    split can say which is right. Replacing one with the other silently is how
    you lose the good one.
    """
    out = []
    chapters = [c for c in (d.get("chapters") or []) if isinstance(c, dict)]
    if len(chapters) > 1:
        marks = sorted(({"start": int(c.get("start_time") or 0), "title": str(c.get("title") or "")}
                        for c in chapters), key=lambda m: m["start"])
        closed = close_marks(marks, duration)
        if len(closed) > 1:
            out.append({"key": "chapters", "marks": closed})
    desc = parse_tracklist(d.get("description") or "", duration)
    if len(desc) > 1:
        out.append({"key": "description", "marks": desc})
    return out


class Destinations:
    """Named folders, each carrying the format it exists for.

    A sampling folder wants WAV, a music folder wants MP3 320: where a file goes
    and what it is are one decision, so they travel together and one click sets
    both. The format belongs to the destination, so changing it while a
    destination is selected redefines that destination.
    """

    MAX = 8

    def __init__(self, cfg: dict):
        raw = cfg.get("destinations")
        items = [self._clean(x) for x in raw if isinstance(x, dict)] if isinstance(raw, list) else []
        self.items = [d for d in items if d]
        if not self.items:
            # carries over the single folder kept by earlier versions
            self.items = [{"id": uuid.uuid4().hex[:8], "name": APP,
                           "folder": str(cfg.get("folder") or default_download_dir()),
                           "mode": "audio", "format": "mp3", "quality": 320}]
        self.active = cfg.get("active") if self._find(cfg.get("active")) else self.items[0]["id"]

    @staticmethod
    def _clean(d: dict) -> dict | None:
        folder = str(d.get("folder") or "").strip()
        preset = normalize_preset(d.get("mode"), d.get("format"), d.get("quality"))
        if not folder or not preset:
            return None
        return {"id": str(d.get("id") or uuid.uuid4().hex[:8])[:16],
                "name": str(d.get("name") or "").strip()[:40] or Path(folder).name,
                "folder": folder, **preset}

    def _find(self, dest_id) -> dict | None:
        return next((d for d in self.items if d["id"] == dest_id), None)

    def current(self) -> dict:
        return self._find(self.active) or self.items[0]

    def get(self, dest_id) -> dict:
        return self._find(dest_id) or self.current()

    def select(self, dest_id) -> bool:
        if not self._find(dest_id):
            return False
        self.active = dest_id
        return True

    def save(self, data: dict) -> dict | None:
        d = self._clean(data)
        if not d:
            return None
        existing = self._find(d["id"])
        if existing:
            existing.update(d)
            return existing
        if len(self.items) >= self.MAX:
            return None
        self.items.append(d)
        return d

    def remove(self, dest_id) -> bool:
        if len(self.items) <= 1:
            return False          # there is always somewhere to download to
        d = self._find(dest_id)
        if not d:
            return False
        self.items.remove(d)
        if self.active == dest_id:
            self.active = self.items[0]["id"]
        return True

    def public(self) -> dict:
        return {"items": self.items, "active": self.active}


# ───────────────────────────── engine ─────────────────────────────

class Engine:
    """Locates yt-dlp / FFmpeg / JS runtime and keeps them up to date."""

    def __init__(self):
        self.python = console_python()
        self.lock = threading.Lock()          # one update at a time
        self.cv = threading.Condition()       # guards `users` and `ready`
        self.users = 0                        # downloads / lookups currently using the engine
        self.ready = threading.Event()
        self.ready.set()
        self.status = "idle"          # idle | updating | error
        self.versions: dict = {}
        self.last_error = ""
        self.cookies_from = ""        # a browser name, or empty for no cookies at all

    def acquire(self, should_stop=lambda: False) -> bool:
        """Register a user of the engine; waits while an update is running."""
        while True:
            with self.cv:
                if self.ready.is_set():
                    self.users += 1
                    return True
            if should_stop():
                return False
            self.ready.wait(timeout=1)

    def release(self) -> None:
        with self.cv:
            self.users = max(0, self.users - 1)
            self.cv.notify_all()

    # paths are resolved per job: an upgrade can rename binaries
    def ffmpeg(self) -> str | None:
        env_exe = os.environ.get("IMAGEIO_FFMPEG_EXE")
        if env_exe and Path(env_exe).is_file():
            return env_exe
        spec = importlib.util.find_spec("imageio_ffmpeg")
        if spec and spec.origin:
            bins = Path(spec.origin).parent / "binaries"
            cands = sorted((p for p in bins.glob("ffmpeg*") if p.is_file() and p.suffix.lower() not in {".md", ".txt"}),
                           key=lambda p: p.stat().st_mtime, reverse=True)
            if cands:
                exe = cands[0]
                if not IS_WIN and not os.access(exe, os.X_OK):
                    try:
                        exe.chmod(exe.stat().st_mode | 0o111)
                    except OSError:
                        pass
                return str(exe)
        return shutil.which("ffmpeg")

    def deno(self) -> str | None:
        name = "deno.exe" if IS_WIN else "deno"
        local = scripts_dir() / name
        if local.is_file():
            return str(local)
        return shutil.which("deno")

    def node(self) -> str | None:
        node = shutil.which("node")
        if not node:
            return None
        try:
            out = run_quiet([node, "--version"], timeout=10).stdout
            if int(human_version(out).split(".")[0]) >= 22:
                return node
        except Exception:
            pass
        return None

    def js_runtime_args(self) -> list[str]:
        deno = self.deno()
        if deno:
            return ["--js-runtimes", f"deno:{deno}"]
        node = self.node()
        if node:
            return ["--js-runtimes", f"node:{node}"]
        return []

    def base_args(self) -> list[str]:
        args = [self.python, "-m", "yt_dlp", "--ignore-config", "--no-color", "--cache-dir", str(CACHE),
                "--socket-timeout", "30"]
        ff = self.ffmpeg()
        if ff:
            args += ["--ffmpeg-location", ff]
        if self.cookies_from:
            # read straight from the browser's own store: nothing to export, and
            # the session never leaves this machine
            args += ["--cookies-from-browser", self.cookies_from]
        return args + self.js_runtime_args()

    def refresh_versions(self) -> dict:
        code = ("import json,importlib.metadata as m\n"
                "def v(n):\n"
                "    try: return m.version(n)\n"
                "    except Exception: return ''\n"
                "print(json.dumps({'yt_dlp': v('yt-dlp'), 'ejs': v('yt-dlp-ejs'), 'imageio_ffmpeg': v('imageio-ffmpeg')}))")
        versions = {"yt_dlp": "", "ejs": "", "deno": "", "ffmpeg": ""}
        try:
            versions.update(json.loads(run_quiet([self.python, "-c", code], timeout=30).stdout.strip() or "{}"))
        except Exception as exc:
            log.warning("version probe failed: %s", exc)
        deno = self.deno()
        if deno:
            try:
                versions["deno"] = human_version(run_quiet([deno, "--version"], timeout=20).stdout.splitlines()[0])
            except Exception:
                pass
        elif self.node():
            versions["deno"] = ""
            versions["node"] = human_version(run_quiet([self.node(), "--version"], timeout=10).stdout)
        ff = self.ffmpeg()
        if ff:
            versions["ffmpeg"] = human_version(Path(ff).name) or "system"
        versions.pop("imageio_ffmpeg", None)
        self.versions = versions
        return versions

    def snapshot(self) -> dict:
        meta = read_json(ENGINE_FILE, {})
        return {"status": self.status, "versions": self.versions, "checked": meta.get("checked", 0),
                "error": self.last_error}

    def update(self, force: bool = False) -> bool:
        """pip-upgrade the engine. New downloads wait while this runs."""
        if not self.lock.acquire(blocking=False):
            return False
        try:
            meta = read_json(ENGINE_FILE, {})
            now = time.time()
            pkgs = []
            if force or now - meta.get("checked", 0) > ENGINE_UPDATE_EVERY:
                pkgs.append("yt-dlp[default]")
            if force or now - meta.get("deno_checked", 0) > DENO_UPDATE_EVERY:
                pkgs.append("deno")
            if not pkgs:
                return True
            # block new users, then let running downloads finish (binaries are locked on Windows)
            with self.cv:
                self.ready.clear()
                self.status = "updating"
                deadline = time.time() + 900
                while self.users and time.time() < deadline:
                    self.cv.wait(timeout=1)
            log.info("engine update: %s", pkgs)
            res = run_quiet([self.python, "-m", "pip", "install", "-U", "--disable-pip-version-check",
                             "--no-input", "-q", "--timeout", "15", "--retries", "2", *pkgs], timeout=900)
            if res.returncode == 0:
                meta["checked"] = now
                if "deno" in pkgs:
                    meta["deno_checked"] = now
                write_json(ENGINE_FILE, meta)
                self.status, self.last_error = "idle", ""
            else:
                tail = (res.stderr or res.stdout).strip().splitlines()[-3:]
                self.last_error = " ".join(tail)[:400]
                self.status = "error"
                log.warning("engine update failed: %s", self.last_error)
            return res.returncode == 0
        except Exception as exc:
            self.status, self.last_error = "error", str(exc)[:400]
            log.exception("engine update crashed")
            return False
        finally:
            self.refresh_versions()
            self.ready.set()
            self.lock.release()


# ───────────────────────────── errors ─────────────────────────────

ERROR_RULES = [
    (r"cookies database|could not (find|copy|read|decrypt).{0,40}cookie|unsupported browser|DPAPI|"
     r"could not find .* cookies|--cookies-from-browser", "cookies"),
    (r"locked behind the login|You need to log in|rate.?limit for accessing posts anonymously|"
     r"requires authentication|login required|Sign in to view", "login"),
    (r"Unsupported URL|is not a valid URL|No video formats found|Unable to extract", "unsupported"),
    (r"confirm you.?re not a bot|Sign in to confirm you", "bot"),
    (r"confirm your age|age.restricted|inappropriate for some users", "age"),
    (r"members.only|Join this channel|channel membership", "members"),
    (r"Private video|This video is private|privacy", "private"),
    (r"Premieres in|will begin in|is_upcoming|This live event", "upcoming"),
    (r"copyright|blocked it in your country|not available in your country|geo.?restrict", "blocked"),
    (r"Video unavailable|This video is unavailable|has been removed|does not exist|HTTP Error 404|not available", "unavailable"),
    (r"Requested format is not available|No suitable formats|format is not available", "format"),
    (r"HTTP Error 403|HTTP Error 429|Too Many Requests|n challenge|signature|nsig|JS runtime|EJS|PO Token", "blocked_engine"),
    (r"ffmpeg|ffprobe|Postprocessing|audio extraction|Conversion failed|Merger", "convert"),
    (r"getaddrinfo|Name or service not known|timed out|Connection|Network is unreachable|Unable to download webpage|SSL", "network"),
    (r"No module named|Traceback|ModuleNotFoundError", "engine"),
]


def classify_error(text: str) -> str:
    for pattern, code in ERROR_RULES:
        if re.search(pattern, text or "", re.I):
            return code
    return "generic"


def clean_error(lines: list[str]) -> str:
    msg = ""
    for line in lines:
        if line.startswith("ERROR:"):
            msg = line
    if not msg and lines:
        msg = lines[-1]
    msg = re.sub(r"^ERROR:\s*", "", msg)
    msg = re.sub(r"^\[[^\]]+\]\s*[\w-]*:\s*", "", msg)
    return msg.strip()[:500]


# ───────────────────────────── info ─────────────────────────────

def pick_thumbnail(d: dict) -> str:
    if d.get("thumbnail"):
        return d["thumbnail"]
    thumbs = [t for t in (d.get("thumbnails") or []) if t.get("url")]
    if thumbs:
        thumbs.sort(key=lambda t: (t.get("preference") or 0, (t.get("width") or 0) * (t.get("height") or 0)))
        return thumbs[-1]["url"]
    return ""


def short_side(f: dict) -> int:
    w, h = f.get("width") or 0, f.get("height") or 0
    return min(w, h) if w and h else h


def normalize_info(d: dict, url: str) -> dict:
    kind = d.get("_type") or "video"
    title = d.get("title") or d.get("fulltitle") or url
    uploader = d.get("uploader") or d.get("channel") or d.get("artist") or d.get("creator") or ""
    if uploader.endswith(" - Topic") and d.get("artist"):
        # YouTube's auto-made "Release - Topic" channels name no one: the song's artist does
        uploader = d["artist"]
    site = d.get("extractor_key") or d.get("ie_key") or ""
    if site in {"Generic", "HTML5MediaEmbed"}:
        site = urlparse(url).hostname or ""
    if kind in {"playlist", "multi_video"}:
        entries = [e for e in (d.get("entries") or []) if e]
        thumb = pick_thumbnail(d) or next((pick_thumbnail(e) for e in entries if pick_thumbnail(e)), "")
        return {"kind": "playlist", "title": title, "uploader": uploader, "site": site,
                "count": d.get("playlist_count") or len(entries), "thumbnail": thumb,
                "url": d.get("webpage_url") or url, "hasVideo": True, "hasAudio": True,
                "maxHeight": 0, "heights": VIDEO_HEIGHTS[:]}
    live = d.get("live_status")
    if d.get("is_live") or live == "is_live":
        raise InfoError("live", "")
    if live == "is_upcoming":
        raise InfoError("upcoming", "")
    formats = d.get("formats") or [d]
    has_video = any(f.get("vcodec") != "none" for f in formats)
    has_audio = any(f.get("acodec") != "none" for f in formats)
    sides = sorted({short_side(f) for f in formats if f.get("vcodec") not in (None, "none") and short_side(f)}, reverse=True)
    max_h = sides[0] if sides else 0
    heights = [h for h in VIDEO_HEIGHTS if max_h and h < max_h and h >= (sides[-1] if sides else 0) - 1]
    # every place this mix says where its tracks begin
    duration = int(d.get("duration") or 0)
    return {"kind": "video", "title": title, "uploader": uploader, "site": site,
            "duration": duration, "thumbnail": pick_thumbnail(d),
            "url": d.get("webpage_url") or url, "hasVideo": has_video, "hasAudio": has_audio,
            "maxHeight": max_h, "heights": heights,
            "sources": sources_from_info(d, duration)}


class InfoError(Exception):
    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code, self.detail = code, detail


def fetch_info(engine: Engine, url: str, private: bool = False) -> dict:
    engine.acquire()
    try:
        args = engine.base_args() + ["-J", "--flat-playlist", "--no-playlist", "--no-warnings", "--", url]
        res = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace",
                             timeout=INFO_TIMEOUT, env=child_env(), stdin=subprocess.DEVNULL,
                             creationflags=NO_WINDOW)
    except subprocess.TimeoutExpired:
        raise InfoError("timeout", "")
    finally:
        engine.release()
    if res.returncode != 0 or not res.stdout.strip():
        lines = [l for l in res.stderr.splitlines() if l.strip()]
        detail = clean_error(lines)
        log.info("info failed for %s: %s", "(prive)" if private else url, "" if private else detail)
        raise InfoError(classify_error(detail or res.stderr), detail)
    try:
        data = json.loads(res.stdout)
    except json.JSONDecodeError:
        raise InfoError("engine", "Invalid response from yt-dlp")
    return normalize_info(data, url)


COMMENT_TIMEOUT = 420
COMMENT_ARGS = "youtube:comment_sort=top;max_comments=150,all,0,0"


def fetch_comment_tracklist(engine: Engine, url: str, duration: int) -> dict:
    """Hunt for the comment somebody wrote the tracklist into.

    Under a long set there is nearly always one: a listener lists every ID with
    its timecode, and it floats to the top. Candidates are ranked by how many
    timestamps they carry rather than by likes, because the most-liked comment
    is usually applause. Replies are skipped: tracklists are top-level posts,
    and fetching them is what makes this slow.
    """
    engine.acquire()
    try:
        args = engine.base_args() + ["-J", "--no-playlist", "--no-warnings", "--write-comments",
                                     "--extractor-args", COMMENT_ARGS, "--", url]
        res = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace",
                             timeout=COMMENT_TIMEOUT, env=child_env(), stdin=subprocess.DEVNULL,
                             creationflags=NO_WINDOW)
    except subprocess.TimeoutExpired:
        raise InfoError("timeout", "")
    finally:
        engine.release()
    if res.returncode != 0 or not res.stdout.strip():
        detail = clean_error([l for l in res.stderr.splitlines() if l.strip()])
        raise InfoError(classify_error(detail or res.stderr), detail)
    try:
        data = json.loads(res.stdout)
    except json.JSONDecodeError:
        raise InfoError("engine", "Invalid response from yt-dlp")
    comments = data.get("comments") or []
    best = best_comment_tracklist(comments, duration)
    log.info("comment tracklist for %s: %s comments, best has %s marks",
             url, len(comments), len(best["marks"]))
    return best


def best_comment_tracklist(comments, duration: int) -> dict:
    """Of all the comments, the one carrying the most timestamps wins."""
    best: dict = {"marks": [], "author": "", "likes": 0, "scanned": 0}
    for c in comments if isinstance(comments, list) else []:
        if not isinstance(c, dict):
            continue
        best["scanned"] += 1
        found = parse_tracklist(c.get("text") or "", duration)
        if len(found) > len(best["marks"]):
            best.update(marks=found, author=str(c.get("author") or "")[:80],
                        likes=int(c.get("like_count") or 0))
    return best


# ───────────────────────────── spotify ─────────────────────────────
# Spotify's audio is DRM-protected and nothing here touches it. What Spotify
# does hand out is the track list: title, artists, and the duration to the
# millisecond. Each track is then looked up in the "songs" shelf of YouTube
# Music, which holds the files labels deliver themselves: the studio master.
# Plain YouTube search tends to put the music video first instead, with its
# intro, its cuts and its sound effects (Loser by Tame Impala: 223 s on
# Spotify and on YouTube Music, 268 s as the official video).

SPOTIFY_RE = re.compile(r"^https?://open\.spotify\.com/(?:intl-[a-z-]+/)?(?:embed/)?(track|album|playlist)/([A-Za-z0-9]{22})", re.I)
SPOTIFY_SHORT_RE = re.compile(r"^https?://(?:spotify\.link|spoti\.fi)/", re.I)
SPOTIFY_IMAGE = re.compile(r"^https://[\w.-]*(?:scdn\.co|spotifycdn\.com)/image/")
WEB_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:140.0) Gecko/20100101 Firefox/140.0"
# without an account, the embed page lists this many tracks of a playlist at most
SPOTIFY_PAGE = 100
# the "songs" filter of a YouTube Music search
YTM_SONGS = "EgWKAQIIAWoKEAkQBRAKEAMQBA%3D%3D"
YTM_CLIENT = {"clientName": "WEB_REMIX", "clientVersion": "1.20251020.01.00", "hl": "en", "gl": "FR"}
# Words that mark another take of a song. One in the YouTube Music title and not
# in the Spotify one means another version: the piano demo of a song can be the
# exact same length as the song.
VERSION_WORDS = {"live", "remix", "demo", "acoustic", "instrumental", "karaoke", "cover", "sped", "slowed",
                 "reverb", "nightcore", "edit", "extended", "piano", "unplugged", "session", "mashup",
                 "bootleg", "rework", "vip", "acapella", "cappella", "orchestral", "rehearsal", "8d"}
# YouTube Music shows durations to the second, rounded
SURE_GAP = 2.5
MAX_GAP = 15


def spotify_ref(url: str) -> tuple[str, str] | None:
    m = SPOTIFY_RE.match(url or "")
    return (m.group(1).lower(), m.group(2)) if m else None


def http_text(url: str, timeout: int = 15) -> tuple[str, str]:
    req = urllib.request.Request(url, headers={"User-Agent": WEB_UA, "Accept-Language": "en"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.geturl(), r.read().decode("utf-8", "replace")


def expand_spotify(url: str) -> str:
    """A spotify.link share link, followed to the open.spotify.com page it stands for."""
    if not SPOTIFY_SHORT_RE.match(url):
        return url
    try:
        final, text = http_text(url)
    except OSError:
        return url
    if spotify_ref(final):
        return final
    m = re.search(r"https://open\.spotify\.com/(?:track|album|playlist)/[A-Za-z0-9]{22}", text)
    return m.group(0) if m else url


def biggest_image(node) -> str:
    """The largest cover Spotify lists anywhere in an entity."""
    best, size = "", -1
    stack = [node]
    while stack:
        o = stack.pop()
        if isinstance(o, dict):
            u = o.get("url")
            if isinstance(u, str) and SPOTIFY_IMAGE.match(u):
                w = o.get("width") or o.get("maxWidth") or 0
                if isinstance(w, int) and w > size:
                    best, size = u, w
            stack.extend(o.values())
        elif isinstance(o, list):
            stack.extend(o)
    return best


def spotify_list(url: str) -> dict:
    """Read a track, an album or a public playlist from Spotify's embed page.

    It is the page Spotify serves to any site that embeds a player, so it
    needs no account. A private playlist is simply not served.
    """
    ref = spotify_ref(url)
    if not ref:
        raise InfoError("unsupported", "")
    kind, sid = ref
    try:
        _, page = http_text(f"https://open.spotify.com/embed/{kind}/{sid}")
    except urllib.error.HTTPError as exc:
        raise InfoError("spotify_private" if exc.code in (400, 401, 403, 404) else "network", "")
    except OSError:
        raise InfoError("network", "")
    m = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', page, re.S)
    try:
        entity = json.loads(m.group(1))["props"]["pageProps"]["state"]["data"]["entity"]
    except (AttributeError, KeyError, TypeError, json.JSONDecodeError):
        raise InfoError("spotify_private", "")
    if kind == "track":
        rows = [{"title": entity.get("title") or entity.get("name"),
                 "artist": ", ".join(a.get("name") or "" for a in entity.get("artists") or [] if isinstance(a, dict)),
                 "duration": entity.get("duration")}]
    else:
        # a playlist can hold podcast episodes too; only songs have a studio version
        rows = [{"title": t.get("title"), "artist": t.get("subtitle"), "duration": t.get("duration")}
                for t in entity.get("trackList") or []
                if isinstance(t, dict) and t.get("entityType", "track") == "track"]
    tracks = [{"title": str(r["title"])[:200], "artist": str(r["artist"] or "")[:200],
               "duration": (r["duration"] or 0) / 1000 if isinstance(r["duration"], (int, float)) else 0}
              for r in rows if r.get("title")]
    if not tracks:
        raise InfoError("spotify_private", "")
    authors = [a.get("name") for a in entity.get("authors") or [] if isinstance(a, dict) and a.get("name")]
    return {"kind": kind, "id": sid, "title": str(entity.get("title") or entity.get("name") or "Spotify")[:200],
            "uploader": tracks[0]["artist"] if kind == "track" else str(entity.get("subtitle") or (authors[0] if authors else "")),
            "thumbnail": biggest_image(entity.get("coverArt") or entity.get("visualIdentity") or entity),
            "tracks": tracks, "capped": kind == "playlist" and len(tracks) >= SPOTIFY_PAGE}


def ytmusic_songs(query: str) -> list[dict]:
    """The songs shelf of a YouTube Music search, in one request.

    It is the request the YouTube Music page itself makes. yt-dlp can run the
    same search, but it only gets durations by opening every result, about
    three seconds each, where this takes half a second for the whole shelf.
    """
    body = json.dumps({"context": {"client": YTM_CLIENT}, "query": query, "params": YTM_SONGS}).encode()
    req = urllib.request.Request("https://music.youtube.com/youtubei/v1/search?prettyPrint=false", data=body,
                                 headers={"Content-Type": "application/json", "User-Agent": WEB_UA,
                                          "Origin": "https://music.youtube.com"})
    with urllib.request.urlopen(req, timeout=15) as r:
        data = json.load(r)
    out, stack = [], [data]
    while stack:
        o = stack.pop()
        if isinstance(o, list):
            stack.extend(reversed(o))      # keep the page's order: it is the ranking
            continue
        if not isinstance(o, dict):
            continue
        item = o.get("musicResponsiveListItemRenderer")
        if not isinstance(item, dict):
            stack.extend(reversed(list(o.values())))
            continue
        vid = (item.get("playlistItemData") or {}).get("videoId")
        cols = ["".join(run.get("text", "") for run in
                        (((c.get("musicResponsiveListItemFlexColumnRenderer") or {}).get("text") or {}).get("runs") or []))
                for c in item.get("flexColumns") or []]
        if not vid or len(cols) < 2:
            continue
        # "Artist • Album • 3:44", sometimes led by the shelf name
        parts = [p.strip() for p in cols[1].split("•")]
        if parts and parts[0] in ("Song", "Video"):
            parts = parts[1:]
        clock = parts[-1] if parts and re.fullmatch(r"\d+(?::\d\d){1,2}", parts[-1]) else ""
        thumbs = (((item.get("thumbnail") or {}).get("musicThumbnailRenderer") or {})
                  .get("thumbnail") or {}).get("thumbnails") or []
        cover = str((thumbs[-1] if thumbs and isinstance(thumbs[-1], dict) else {}).get("url") or "")
        out.append({"id": vid, "title": cols[0], "artist": parts[0] if parts else "",
                    "album": parts[1] if len(parts) > 2 else "", "duration": parse_clock(clock) if clock else 0,
                    "thumbnail": cover if cover.startswith("https://") else ""})
    return out


def ytmusic_songs_slow(engine: Engine, query: str) -> list[dict]:
    """The same search through yt-dlp, for the day the direct request breaks."""
    url = "https://music.youtube.com/search?q=" + quote(query) + "#songs"
    engine.acquire()
    try:
        res = run_quiet(engine.base_args() + [
            "--playlist-end", "4", "--skip-download", "--no-warnings", "--print",
            "%(id)s\t%(title)s\t%(artists.0,artist,creator,uploader|)s\t%(album|)s\t%(duration|0)s", "--", url],
            timeout=INFO_TIMEOUT)
    except subprocess.TimeoutExpired:
        return []
    finally:
        engine.release()
    out = []
    for line in res.stdout.splitlines():
        f = line.split("\t")
        if len(f) == 5 and f[0]:
            out.append({"id": f[0], "title": f[1], "artist": f[2], "album": f[3],
                        "duration": int(float(f[4])) if re.fullmatch(r"[\d.]+", f[4]) else 0})
    return out


def fold(text: str) -> str:
    """Lowercase, accents and punctuation dropped: what two spellings share."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c)).lower().replace("&", " and ")
    return " ".join(re.findall(r"[^\W_]+", text))


def core_title(title: str) -> str:
    """A title without what only qualifies it: brackets, a " - " suffix, a feature."""
    t = re.sub(r"[(\[].*?[)\]]", " ", title or "")
    t = re.split(r"\s[-–—]\s", t)[0]
    t = re.split(r"\b(?:feat|ft|featuring)\b\.?", t, flags=re.I)[0]
    return fold(t) or fold(title)


def artist_matches(spotify: str, found: str) -> bool:
    found = f" {fold(found)} "
    names = [fold(n) for n in re.split(r",|&| x | feat\.? ", spotify or "", flags=re.I)]
    return any(n and f" {n} " in found for n in names) or (bool(fold(spotify)) and f" {fold(spotify)} " in found)


def match_track(engine: Engine, track: dict) -> dict | None:
    """The YouTube Music song that is this Spotify track, or the closest one.

    Sure means same title, same artist, no word announcing another version,
    and the same length within a rounding.
    """
    first_artist = re.split(r",", track["artist"])[0].strip()
    queries = [f"{first_artist} {track['title']}"]
    if core_title(track["title"]) != fold(track["title"]):
        queries.append(f"{first_artist} {core_title(track['title'])}")
    want_core, want_words = core_title(track["title"]), set(fold(track["title"]).split())
    best = None
    for query in queries:
        try:
            found = ytmusic_songs(query)
        except (OSError, ValueError) as exc:
            log.info("youtube music search failed (%s), falling back on yt-dlp", exc)
            found = []
        if not found:
            found = ytmusic_songs_slow(engine, query)
        for rank, c in enumerate(found[:8]):
            gap = abs(c["duration"] - track["duration"]) if c["duration"] and track["duration"] else MAX_GAP
            if gap > MAX_GAP:
                continue
            same = core_title(c["title"]) == want_core and artist_matches(track["artist"], c["artist"])
            other = (set(fold(c["title"]).split()) & VERSION_WORDS) - want_words
            sure = same and not other and gap <= SURE_GAP
            # among the sure ones the ranking decides, it puts the original first
            key = (sure, same, not other, -rank if sure else -gap)
            if best is None or key > best[0]:
                best = (key, {"id": c["id"], "url": f"https://music.youtube.com/watch?v={c['id']}",
                              "title": c["title"], "artist": c["artist"], "album": c["album"],
                              "duration": c["duration"], "gap": round(gap, 1), "sure": sure})
        if best and best[1]["sure"]:
            break
    return best[1] if best else None


def spotify_info(engine: Engine, url: str, private: bool = False) -> dict:
    """The preview of a Spotify link.

    A list is only read: matching a hundred tracks takes a minute, so that
    happens while downloading. A single track is matched now, so the page can
    say which file it found and how sure it is before anything is saved.
    """
    sp = spotify_list(url)
    if sp["kind"] != "track":
        return {"kind": "playlist", "title": sp["title"], "uploader": sp["uploader"], "site": "Spotify",
                "count": len(sp["tracks"]), "thumbnail": sp["thumbnail"], "url": url,
                "hasVideo": False, "hasAudio": True, "maxHeight": 0, "heights": [],
                "spotify": {"kind": sp["kind"], "capped": sp["capped"]}}
    track = sp["tracks"][0]
    m = match_track(engine, track)
    if not m:
        raise InfoError("spotify_missing", "")
    info = fetch_info(engine, m["url"], private)
    # a song has no video worth having, and no tracklist to split along
    info.update(hasVideo=False, sources=[], thumbnail=sp["thumbnail"] or info["thumbnail"],
                spotify={"kind": "track", "name": track_name(track), "duration": round(track["duration"]),
                         "found": f"{m['artist']} - {m['title']}", "album": m["album"],
                         "gap": m["gap"], "sure": m["sure"]})
    return info


def track_name(track: dict) -> str:
    """Artist - Title, without the artists the title already credits.

    Spotify lists every featured artist and often names them in the title
    too: "Daft Punk, Pharrell Williams, Nile Rodgers - Get Lucky (feat.
    Pharrell Williams and Nile Rodgers)" comes out as "Daft Punk - Get Lucky
    (feat. Pharrell Williams and Nile Rodgers)".
    """
    title = f" {fold(track['title'])} "
    names = [n.strip() for n in (track.get("artist") or "").split(",") if n.strip()]
    kept = [n for i, n in enumerate(names) if i == 0 or f" {fold(n)} " not in title]
    return f"{', '.join(kept)} - {track['title']}" if kept else track["title"]


# ───────────────────────────── jobs ─────────────────────────────

PP_STAGE = {
    "Merger": "merging", "FFmpegMerger": "merging",
    "ExtractAudio": "converting", "FFmpegExtractAudio": "converting",
    "VideoRemuxer": "converting", "VideoConvertor": "converting",
    "ThumbnailsConvertor": "cover", "EmbedThumbnail": "cover",
    "Metadata": "tagging", "FFmpegMetadata": "tagging",
    "MoveFiles": "finishing", "MoveFilesAfterDownload": "finishing",
}

# Windows forbids both sets; these ones carry meaning, so they become a separator
BAD_NAME = re.compile(r'[:/\\|?*\x00-\x1f]')
# these only ever wrap a title — YouTube's own "<Untitled Chapter 1>" among them
DROP_NAME = re.compile(r'[<>"]')


def safe_name(text: str, fallback: str) -> str:
    name = BAD_NAME.sub("_", DROP_NAME.sub("", text or "")).strip(" .")
    return name[:110] or fallback


def parse_range(header: str | None, size: int) -> tuple[int, int] | None:
    """The byte window a client asked for, or None to mean the whole file.

    Raises ValueError when the window falls outside the file, which is the one
    case that owes the client a 416 rather than the bytes it asked for.
    """
    if not header or not size:
        return None
    m = RANGE_RE.fullmatch(header.strip())
    if not m or not (m.group(1) or m.group(2)):
        return None
    if m.group(1):
        start = int(m.group(1))
        end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
    else:
        start, end = max(0, size - int(m.group(2))), size - 1     # bytes=-N : the tail
    if start >= size or start > end:
        raise ValueError("unsatisfiable")
    return start, end


def compute_peaks(ff: str, path: str, buckets: int = PEAK_BUCKETS,
                  offset: float = 0.0, span: float = 0.0) -> tuple[list[int], float]:
    """One amplitude per column of the waveform, 0-255.

    Decoding two hours of audio in the browser would cost gigabytes of memory;
    FFmpeg hands back a mono 1 kHz stream instead — a few megabytes, a few
    seconds — which is far more shape than a 1800-pixel drawing can show.
    """
    args = [ff, "-nostdin", "-loglevel", "error"]
    if offset > 0:
        args += ["-ss", f"{offset:.3f}"]        # ahead of -i, so the seek is cheap
    if span > 0:
        args += ["-t", f"{span:.3f}"]
    args += ["-i", path, "-map", "0:a:0", "-ac", "1", "-ar", str(PEAK_RATE), "-f", "s16le", "-"]
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            stdin=subprocess.DEVNULL, env=child_env(), creationflags=NO_WINDOW)
    # zoomed in, 20 points a second would be coarser than the pixels asking for
    # them, so the envelope follows the span it is being asked to describe
    env_hz = ENVELOPE_HZ
    if span > 0:
        env_hz = max(ENVELOPE_HZ, min(PEAK_RATE // 4, int(buckets / span * 2) + 1))
    window = max(1, PEAK_RATE // env_hz)
    envelope: list[int] = []
    residual, carry = array.array("h"), b""
    deadline = time.time() + 900
    try:
        while True:
            buf = proc.stdout.read(1 << 20)
            if not buf:
                break
            if time.time() > deadline:
                raise RuntimeError("timed out")
            buf = carry + buf
            usable = len(buf) - len(buf) % 2          # a read can split a sample in two
            carry = buf[usable:]
            block = array.array("h")
            block.frombytes(buf[:usable])
            if sys.byteorder == "big":
                block.byteswap()                      # FFmpeg writes little-endian
            residual.extend(block)
            i = 0
            while i + window <= len(residual):
                w = residual[i:i + window]
                envelope.append(max(max(w), -min(w)))
                i += window
            del residual[:i]                          # only a partial window is ever held
    finally:
        proc.stdout.close()
        err = proc.stderr.read() or b""
        proc.stderr.close()
        proc.wait()
    if len(residual):
        envelope.append(max(max(residual), -min(residual)))
    if proc.returncode != 0 and not envelope:
        raise RuntimeError(err.decode("utf-8", "replace").strip()[-200:] or "no audio stream")
    if not envelope:
        return [], 0.0
    out, step = [], len(envelope) / buckets
    for i in range(buckets):
        a, b = int(i * step), int((i + 1) * step)
        seg = envelope[a:max(b, a + 1)]
        out.append(min(255, max(seg) * 255 // 32768) if seg else 0)
    # the decoded sample count is the duration, and it beats whatever the site claimed
    return out, len(envelope) / env_hz


def clean_marks(raw) -> list[dict]:
    """Validate cut points coming from the page."""
    out = []
    for m in raw[:MAX_MARKS] if isinstance(raw, list) else []:
        if not isinstance(m, dict):
            continue
        try:
            start, end = max(0, int(float(m.get("start") or 0))), int(float(m.get("end") or 0))
        except (TypeError, ValueError):
            continue
        if end and end <= start:
            continue
        out.append({"start": start, "end": end, "title": str(m.get("title") or "")[:150]})
    out.sort(key=lambda m: m["start"])
    return out


class Job:
    def __init__(self, params: dict):
        self.id = uuid.uuid4().hex[:12]
        self.url = params["url"]
        self.title = params.get("title") or self.url
        self.thumbnail = params.get("thumbnail") or ""
        self.mode = params["mode"]                 # audio | video
        self.format = params["format"]             # mp3 wav flac m4a | mp4
        self.quality = params.get("quality")       # bitrate | height | "best"
        self.playlist = bool(params.get("playlist"))
        # Video sans le son : on retire la piste audio une fois le fichier la.
        self.mute = bool(params.get("mute")) and self.mode == "video"
        # Prive : ni dans le journal, ni dans le fichier, ni longtemps dans la liste.
        self.private = bool(params.get("private"))
        # Une playlist emballee dans un zip plutot que des fichiers en vrac.
        self.zip = bool(params.get("zip")) and self.playlist
        self.ended = 0.0                            # quand la tache s'est terminee
        self.marks = params.get("marks") or []      # cut points, when the file is to be split
        self.split = bool(self.marks)
        self.duration = int(params.get("duration") or 0)
        self.peaks: list[int] = []                  # waveform, computed on demand and kept
        self.count = int(params.get("count") or 0)
        # the file name to give, when the site's title is not the one to keep
        self.name = safe_name(params.get("name"), "") if params.get("name") else ""
        # a Spotify link: the tracks to look up on YouTube Music, one by one
        self.spotify: dict | None = params.get("spotify")
        self.missing: list[str] = []                # Spotify tracks with no sure match
        self.folder = params["folder"]
        self.status = "queued"                     # queued running done error canceled
        self.stage = "queued"
        self.percent = 0.0
        self.speed = None
        self.eta = None
        self.item = 0
        self.items = self.count
        self.failed = 0
        self.files: list[str] = []
        self.error_code = ""
        self.error_detail = ""
        self.created = time.time()
        self.proc: subprocess.Popen | None = None
        self.tmp = TMP / self.id
        self.cancel_requested = False
        self._split = False
        self._size = 0
        self._sized_at = 0.0
        self._sized_final = False

    def total_size(self) -> int:
        """Bytes on disk, cached: public() runs on every poll, for every job."""
        if self._sized_final:
            return self._size          # a finished job never grows again
        finished = self.status in ("done", "error", "canceled")
        now = time.time()
        # a size measured while running can predate the final file: never keep it once done
        if not finished and now - self._sized_at < 1.0:
            return self._size
        total = 0
        for f in self.files:
            try:
                total += os.path.getsize(f)
            except OSError:
                pass
        self._size, self._sized_at, self._sized_final = total, now, finished
        return total

    def source_file(self) -> str | None:
        """The whole file, as opposed to any pieces cut out of it."""
        return next((f for f in self.files if os.path.isfile(f)), None)

    def public(self) -> dict:
        size = self.total_size()
        src = self.source_file()
        editable = bool(src and not self.playlist and not self.private and self.status == "done"
                        and Path(src).suffix.lower() in MEDIA_TYPES)
        # Un telechargement prive ne montre ni son adresse, ni son titre, ni sa
        # vignette : la page affiche un libelle generique a la place.
        hidden = self.private
        return {"id": self.id, "url": "" if hidden else self.url,
                "title": "" if hidden else self.title, "thumbnail": "" if hidden else self.thumbnail,
                "private": self.private, "mute": self.mute, "zip": self.zip,
                "mode": self.mode, "format": self.format, "quality": self.quality,
                "playlist": self.playlist, "split": self.split,
                "status": self.status, "stage": self.stage, "percent": round(self.percent, 1),
                "speed": self.speed, "eta": self.eta, "item": self.item, "items": self.items,
                # en prive on cache les noms, pas leur nombre : la page s'en sert
                # pour distinguer « enregistre » de « deja present »
                "failed": self.failed,
                "name": "" if hidden else self.name,
                "missing": [] if hidden else self.missing,
                "files": [""] * len(self.files) if hidden else [Path(f).name for f in self.files],
                "size": size,
                "single": len(self.files) == 1 and not self.playlist, "editable": editable,
                "duration": self.duration, "marks": self.marks,
                "error": {"code": self.error_code, "detail": self.error_detail} if self.error_code else None,
                "created": self.created}


# Ce qu'un telechargement prive retire des tags : l'adresse d'origine, que
# --embed-metadata ecrit dans comment et purl, et la description, qui contient
# souvent des liens et designe la source presque aussi surement. Le titre,
# l'artiste et la date restent : ils ne disent pas d'ou vient le fichier.
# Verifie sur un vrai telechargement : plus aucune adresse dans les tags.
PRIVATE_META: list[str] = []
for _champ in ("comment", "purl", "description", "synopsis"):
    PRIVATE_META += ["--parse-metadata", f":(?P<meta_{_champ}>)"]


def build_job_args(engine: Engine, job: Job, url: str | None = None, out: str | None = None) -> list[str]:
    """The yt-dlp command for a job; url and out stand in for one of its tracks."""
    a = engine.base_args() + [
        "--newline", "--progress", "--no-simulate",
        "-P", f"home:{job.folder}", "-P", f"temp:{job.tmp}",
        "--trim-filenames", "120", "--concurrent-fragments", "4", "--embed-metadata",
        "--progress-template",
        "download:SIPHON_DL %(progress.{status,downloaded_bytes,total_bytes,total_bytes_estimate,speed,eta})j "
        "%(info.{vcodec,acodec,playlist_index,n_entries})j",
        "--progress-template", "postprocess:SIPHON_PP %(progress.{status,postprocessor})j",
        "--print", "after_move:SIPHON_FILE %(filepath)j",
    ]
    title = job.name.replace("%", "%%") if job.name else "%(title)s"
    if job.mode == "audio":
        stem = title
    else:
        stem = title if job.quality in (None, "best") else f"{title} [{job.quality}p]"
    if out:
        # a track of a list keeps a file already there: running the list again
        # only fetches what was added since
        a += ["--no-playlist", "-o", out] + ([] if job.playlist else ["--force-overwrites"])
    elif job.playlist:
        a += ["--yes-playlist", "--ignore-errors",
              "-o", f"%(playlist_title,playlist_id|Playlist)s/%(playlist_index)03d - {stem}.%(ext)s"]
    else:
        a += ["--no-playlist", "--force-overwrites", "-o", f"{stem}.%(ext)s"]

    if job.mode == "audio":
        a += ["-f", "ba/b", "-x", "--audio-format", job.format]
        if job.format == "mp3":
            a += ["--audio-quality", f"{job.quality}K", "-S", "lang"]
        elif job.format == "m4a":
            a += ["--audio-quality", "256K", "-S", "lang,acodec:aac"]
        else:
            a += ["-S", "lang"]
        if job.format in COVER_FORMATS:
            a += ["--embed-thumbnail", "--convert-thumbnails", "png",
                  "--ppa", "ThumbnailsConvertor+FFmpeg_o:-vf \"crop='min(iw,ih)':'min(iw,ih)'\""]
    else:
        res = "res" if job.quality in (None, "best") else f"res:{job.quality}"
        # Sans le son, inutile de rapatrier la piste audio quand le site en
        # propose une separee : on prend la video seule, et sinon le fichier
        # complet, dont le son sera retire apres coup.
        fmt = "bv/b" if job.mute else "bv*+ba/b"
        a += ["-f", fmt, "-S", f"lang,{res},fps,vcodec:h264,acodec:aac",
              "--merge-output-format", "mp4", "--remux-video", "mp4"]
    if job.private:
        a += PRIVATE_META
    return a + ["--", url or job.url]


class JobManager:
    def __init__(self, engine: Engine):
        self.engine = engine
        self.jobs: dict[str, Job] = {}
        self.order: list[str] = []
        self.lock = threading.Lock()
        self.slots = threading.Semaphore(MAX_PARALLEL)

    def active_count(self) -> int:
        with self.lock:
            return sum(1 for j in self.jobs.values() if j.status in ("queued", "running"))

    def running_count(self) -> int:
        with self.lock:
            return sum(1 for j in self.jobs.values() if j.status == "running")

    def add(self, params: dict) -> Job:
        job = Job(params)
        with self.lock:
            self.jobs[job.id] = job
            self.order.insert(0, job.id)
        threading.Thread(target=self._run, args=(job,), daemon=True).start()
        return job

    def list(self) -> list[dict]:
        now = time.time()
        with self.lock:
            # Un telechargement prive termine ne s'attarde pas : apres quelques
            # secondes il quitte la liste, et la memoire avec, adresse comprise.
            expired = [i for i, j in self.jobs.items()
                       if j.private and j.ended and now - j.ended > PRIVATE_GRACE]
            for i in expired:
                del self.jobs[i]
            if expired:
                self.order = [i for i in self.order if i in self.jobs]
            return [self.jobs[i].public() for i in self.order if i in self.jobs]

    def get(self, job_id: str) -> Job | None:
        with self.lock:
            return self.jobs.get(job_id)

    def clear_finished(self) -> None:
        with self.lock:
            for jid in list(self.order):
                if self.jobs[jid].status in ("done", "error", "canceled"):
                    self.order.remove(jid)
                    self.jobs.pop(jid, None)

    def cancel(self, job_id: str) -> bool:
        job = self.get(job_id)
        if not job or job.status not in ("queued", "running"):
            return False
        job.cancel_requested = True
        if job.proc and job.proc.poll() is None:
            kill_tree(job.proc)
        elif job.status == "queued":
            job.status, job.stage = "canceled", "canceled"
        return True

    def cancel_all(self) -> None:
        for jid in list(self.order):
            self.cancel(jid)

    # ── worker ──
    def _run(self, job: Job) -> None:
        self.slots.acquire()
        using_engine = False
        try:
            if job.cancel_requested:
                job.status, job.stage = "canceled", "canceled"
                return
            if not self.engine.ready.is_set():
                job.stage = "engine"
            using_engine = self.engine.acquire(should_stop=lambda: job.cancel_requested)
            if job.cancel_requested or not using_engine:
                job.status, job.stage = "canceled", "canceled"
                return
            job.status, job.stage = "running", "starting"
            Path(job.folder).mkdir(parents=True, exist_ok=True)
            job.tmp.mkdir(parents=True, exist_ok=True)
            if job.private:
                # Le journal est un fichier qui survit aux redemarrages et garde
                # l'adresse de chaque telechargement : un prive n'y laisse que
                # son existence.
                log.info("job %s: telechargement prive (%s)", job.id, job.mode)
            if job.spotify:
                rc, errors, tail = self._spotify(job)
            else:
                args = build_job_args(self.engine, job)
                if not job.private:
                    log.info("job %s: %s", job.id, subprocess.list2cmdline(args) if IS_WIN else " ".join(args))
                rc, errors, tail = self._spawn(job, args)
            if job.cancel_requested:
                job.status, job.stage = "canceled", "canceled"
            elif rc == 0 or (job.playlist and job.files):
                if job.marks and job.files and not job.playlist:
                    self._split(job)
                if job.mute and not job.cancel_requested:
                    self._mute(job)
                if job.zip and not job.cancel_requested:
                    self._zip(job)
                if job.cancel_requested:
                    job.status, job.stage = "canceled", "canceled"
                else:
                    job.status, job.stage, job.percent = "done", "done", 100.0
            else:
                detail = clean_error(errors or tail)
                job.status, job.stage = "error", "error"
                job.error_code = classify_error(detail or "\n".join(tail))
                job.error_detail = detail
                # la fin de la sortie de yt-dlp cite souvent l'adresse ou l'identifiant
                log.info("job %s failed (%s): %s", job.id, rc,
                         "(prive)" if job.private else "\n".join(tail[-8:]))
        except InfoError as exc:
            job.status, job.stage = "error", "error"
            job.error_code, job.error_detail = exc.code, exc.detail
        except Exception as exc:
            log.exception("job %s crashed", job.id)
            job.status, job.stage = "error", "error"
            job.error_code, job.error_detail = "engine", str(exc)[:300]
        finally:
            job.speed = job.eta = None
            job.ended = time.time()
            if using_engine:
                self.engine.release()
            remove_tree(job.tmp)
            self.slots.release()

    def _spawn(self, job: Job, args: list[str]) -> tuple[int, list[str], list[str]]:
        """Run one yt-dlp command for a job: its return code, ERROR lines, last lines."""
        popen_kw = dict(stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                        text=True, encoding="utf-8", errors="replace", bufsize=1, env=child_env())
        if IS_WIN:
            popen_kw["creationflags"] = NO_WINDOW
        else:
            popen_kw["start_new_session"] = True
        job.proc = subprocess.Popen(args, **popen_kw)
        if job.cancel_requested:  # cancel arrived while the process was starting
            kill_tree(job.proc)
        tail: list[str] = []
        errors: list[str] = []
        assert job.proc.stdout is not None
        for raw in job.proc.stdout:
            line = raw.rstrip("\r\n")
            if not line:
                continue
            if line.startswith("SIPHON_"):
                self._handle(job, line)
                continue
            tail.append(line)
            tail[:] = tail[-40:]
            if line.startswith("ERROR:"):
                errors.append(line)
                # a Spotify list counts its failures per track, not per line
                if job.playlist and not job.spotify:
                    job.failed += 1
        return job.proc.wait(), errors, tail

    def _spotify(self, job: Job) -> tuple[int, list[str], list[str]]:
        """Look each Spotify track up on YouTube Music, and download the sure ones.

        A track with no sure match is left out and named in the job, rather
        than replaced by a version that is not the one on Spotify. A list is
        saved in a folder of its own, under names that do not move when the
        playlist is reordered, so running it again only fetches the new ones.
        """
        sp = job.spotify or {}
        tracks = sp.get("tracks") or []
        kind = sp.get("kind")
        folder = ""
        if kind == "album":
            folder = safe_name(f"{sp.get('uploader')} - {sp.get('title')}" if sp.get("uploader") else sp.get("title"), "Spotify")
        elif kind == "playlist":
            folder = safe_name(sp.get("title"), "Spotify")
        job.items = len(tracks)
        saved, errors, tail, unsure = 0, [], [], False
        for n, track in enumerate(tracks, 1):
            if job.cancel_requested:
                break
            job.item, job.stage = n, "matching"
            job.percent = max(job.percent, 100.0 * (n - 1) / max(len(tracks), 1))
            m = match_track(self.engine, track)
            if not m or not m["sure"]:
                unsure = unsure or bool(m)
                job.missing.append(track_name(track))
                if job.playlist:
                    job.failed += 1
                continue
            name = safe_name(f"{n:02d} - {track['title']}" if kind == "album" else track_name(track), f"{n:02d}")
            # a literal name in a yt-dlp template: its % have to be doubled
            out = ((f"{folder}/" if folder else "") + name).replace("%", "%%") + ".%(ext)s"
            if not job.private:
                log.info("job %s: track %s/%s -> %s", job.id, n, len(tracks), m["url"])
            rc, err, tail = self._spawn(job, build_job_args(self.engine, job, m["url"], out))
            if rc == 0:
                saved += 1
            else:
                errors += err
                if job.playlist:
                    job.failed += 1
        if not job.private:
            log.info("job %s: spotify %s, %s saved, %s without a sure match", job.id, kind, saved, len(job.missing))
        if saved or job.cancel_requested:
            return 0, errors, tail
        if not errors:
            if kind != "track":
                raise InfoError("spotify_none", "")
            raise InfoError("spotify_unsure" if unsure else "spotify_missing", "")
        return 1, errors, tail

    def _mute(self, job: Job) -> None:
        """Retire le son de chaque video telechargee."""
        ff = self.engine.ffmpeg()
        if not ff:
            log.info("job %s: pas de FFmpeg, le son reste", job.id)
            return
        job.stage = "muting"
        for f in job.files:
            if Path(f).suffix.lower() in (".mp4", ".mkv", ".mov", ".webm") and os.path.isfile(f):
                if not strip_audio(ff, f):
                    log.info("job %s: impossible de retirer le son de %s", job.id,
                             "(prive)" if job.private else Path(f).name)

    def _zip(self, job: Job) -> None:
        """Emballe la playlist dans un zip, a la place des fichiers en vrac."""
        job.stage = "zipping"
        try:
            archive = zip_files(job.files, Path(job.folder))
        except OSError as exc:
            log.warning("job %s: zip impossible: %s", job.id, exc)
            return
        if archive:
            job.files = [archive]

    def run_split(self, job: Job, marks: list[dict], source: str) -> None:
        """Re-split a file that was already downloaded, from the editor.

        It runs on the job it came from, so the existing progress and error
        plumbing carries it without the page needing to learn anything new.
        """
        job.status, job.stage, job.percent, job.failed = "running", "splitting", 0.0, 0
        job.cancel_requested = False
        job._sized_final = False       # the pieces are about to add to it
        try:
            self._split(job, marks, source)
        except Exception as exc:
            log.exception("job %s: re-split crashed", job.id)
            job.status, job.stage = "error", "error"
            job.error_code, job.error_detail = "convert", str(exc)[:300]
        else:
            job.status, job.stage, job.percent = "done", "done", 100.0

    def _split(self, job: Job, marks: list[dict] | None = None, source: str | None = None) -> None:
        """Cut a finished file at the given marks, into a folder of its own.

        MP3, M4A and video are stream-copied: lossless and near-instant, but a
        copy can only cut between packets, so a piece starts or ends a few
        hundredths of a second off. WAV and FLAC are rewritten in their own
        codec instead, which loses nothing either and lands on the exact
        sample: what matters when the piece is a sample. Every piece keeps the
        cover and the tags the download already wrote. The full file stays
        where it is: the pieces go in a subfolder beside it.
        """
        ff = self.engine.ffmpeg()
        marks = marks or job.marks
        source = source or next((f for f in job.files if os.path.isfile(f)), None)
        if not ff or not source or not marks:
            log.info("job %s: nothing to split", job.id)
            return
        src = Path(source)
        out_dir = Path(job.folder) / safe_name(src.stem, job.id)
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            log.warning("job %s: cannot create %s: %s", job.id,
                        "(prive)" if job.private else out_dir, exc)
            return
        job.stage, job.items, job.percent = "splitting", len(marks), 0.0
        # Copied, a WAV piece ran 64 ms long and a FLAC one 122 ms, the FLAC
        # starting 34 ms early. Decoding and re-encoding to the same codec gives
        # back the source samples bit for bit, cut where the marks say.
        codec = audio_codec(ff, src) if src.suffix.lower() in LOSSLESS_SUFFIXES else None
        exact = ["-c:a", codec] if codec == "flac" or (codec or "").startswith("pcm_") else []
        pieces = []
        for n, mark in enumerate(marks, 1):
            if job.cancel_requested:
                break
            job.item = n
            job.percent = 100.0 * (n - 1) / len(marks)
            target = out_dir / f"{n:03d} - {safe_name(mark.get('title'), f'{src.stem} {n}')}{src.suffix}"
            # -ss and -t ahead of -i are input options: seek, then read only that much
            args = [ff, "-nostdin", "-loglevel", "error", "-y", "-ss", str(mark["start"])]
            if mark.get("end"):
                args += ["-t", str(mark["end"] - mark["start"])]
            args += ["-i", str(src), "-map", "0", "-dn", "-ignore_unknown", "-c", "copy", *exact, str(target)]
            try:
                res = run_quiet(args, timeout=900)
            except subprocess.TimeoutExpired:
                job.failed += 1
                continue
            if res.returncode == 0 and target.is_file() and target.stat().st_size:
                pieces.append(str(target))
            else:
                job.failed += 1
                log.info("job %s: piece %s failed: %s", job.id, n,
                         "(prive)" if job.private else (res.stderr or "")[-200:])
        job.files.extend(p for p in pieces if p not in job.files)
        job.percent = 100.0
        log.info("job %s: %s pieces from %s marks", job.id, len(pieces), len(marks))

    def _handle(self, job: Job, line: str) -> None:
        tag, _, rest = line.partition(" ")
        try:
            if tag == "SIPHON_FILE":
                path = json.loads(rest)
                if path and path not in job.files:
                    job.files.append(path)
                return
            decoder = json.JSONDecoder()
            first, end = decoder.raw_decode(rest)
            if tag == "SIPHON_DL":
                info, _ = decoder.raw_decode(rest[end:].lstrip())
                self._progress(job, first, info)
            elif tag == "SIPHON_PP":
                if first.get("status") == "started":
                    job.stage = PP_STAGE.get(first.get("postprocessor") or "", "processing")
                    job.speed = job.eta = None
        except (ValueError, json.JSONDecodeError):
            pass

    def _progress(self, job: Job, p: dict, info: dict) -> None:
        vcodec, acodec = info.get("vcodec"), info.get("acodec")
        idx, n = info.get("playlist_index"), info.get("n_entries")
        if job.playlist and isinstance(idx, int):
            job.item = idx
            if isinstance(n, int) and n > 0:
                job.items = n
        total = p.get("total_bytes") or p.get("total_bytes_estimate") or 0
        done = p.get("downloaded_bytes") or 0
        frac = min(done / total, 1.0) if total else 0.0
        if p.get("status") == "finished":
            frac = 1.0
        part = "media"
        if vcodec and vcodec != "none" and acodec == "none":
            part, job._split = "video", True
        elif vcodec == "none" and acodec and acodec != "none":
            part = "audio"
        # map split video+audio downloads onto one smooth bar
        if job.mode == "video" and job._split:
            frac = frac * 0.9 if part == "video" else (0.9 + frac * 0.1 if part == "audio" else frac)
        if job.playlist and job.items:
            pos = max(job.item, 1) - 1
            overall = (pos + frac) / job.items
        else:
            overall = frac
        job.percent = min(100.0, max(job.percent, overall * 100))
        job.stage = f"download_{part}" if job.mode == "video" else "download"
        job.speed = p.get("speed")
        job.eta = p.get("eta")


def kill_tree(proc: subprocess.Popen) -> None:
    try:
        if IS_WIN:
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True,
                           creationflags=NO_WINDOW, timeout=15)
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            try:
                proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def audio_codec(ff: str, path: Path) -> str | None:
    """Le codec de la piste son, tel que FFmpeg le nomme (pcm_s16le, flac...)."""
    try:
        res = run_quiet([ff, "-hide_banner", "-i", str(path)], timeout=30)
    except subprocess.TimeoutExpired:
        return None
    # sans fichier de sortie FFmpeg finit en erreur, mais decrit d'abord les pistes
    m = re.search(r"Audio: (\w+)", res.stderr or "")
    return m.group(1) if m else None


def strip_audio(ff: str, path: str) -> bool:
    """Retire la piste son d'une video, sans reencoder.

    Sur TikTok ou les Reels, l'image et le son arrivent souvent dans un seul
    fichier : on ne peut pas ne pas telecharger le son, on le retire apres.
    Une copie de flux, donc instantanee et sans perte. Le reste (image,
    sous-titres) est garde tel quel.
    """
    src = Path(path)
    tmp = src.with_name(f"{src.stem}.sans-son{src.suffix}")
    try:
        res = run_quiet([ff, "-nostdin", "-loglevel", "error", "-y", "-i", str(src),
                         "-map", "0", "-map", "-0:a", "-c", "copy", str(tmp)], timeout=600)
    except subprocess.TimeoutExpired:
        tmp.unlink(missing_ok=True)
        return False
    if res.returncode == 0 and tmp.is_file() and tmp.stat().st_size:
        os.replace(tmp, src)
        return True
    tmp.unlink(missing_ok=True)
    return False


def zip_files(files: list[str], root: Path) -> str | None:
    """Emballe les fichiers d'une playlist dans un zip, a cote de leur dossier.

    On n'emballe et on ne supprime que les fichiers que ce telechargement a
    produits : si un dossier du meme nom existait deja avec autre chose
    dedans, il n'y est pas touche, et le dossier n'est retire que s'il est
    vide. Sans compression, puisque l'audio et la video le sont deja : le
    deflate couterait du temps pour ne rien gagner.
    """
    paths = [Path(f) for f in files if os.path.isfile(f)]
    if not paths:
        return None
    root = root.resolve()
    folder = paths[0].parent
    # garde-fou : jamais rien emballer ni supprimer hors du dossier choisi
    if not all(p.resolve().is_relative_to(root) for p in paths):
        return None
    archive = folder.parent / f"{folder.name}.zip"
    tmp = archive.with_name(archive.name + ".part")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED) as z:
        for p in sorted(paths):
            z.write(p, f"{folder.name}/{p.name}")
    os.replace(tmp, archive)
    for p in paths:
        p.unlink(missing_ok=True)
    try:
        folder.rmdir()                     # seulement s'il est vide
    except OSError:
        pass
    return str(archive)


def remove_tree(path: Path) -> None:
    for _ in range(10):
        if not path.exists():
            return
        try:
            shutil.rmtree(path)
            return
        except OSError:
            time.sleep(0.5)


# ───────────────────────────── desktop helpers ─────────────────────────────

def open_folder(path: str) -> None:
    Path(path).mkdir(parents=True, exist_ok=True)
    if IS_WIN:
        os.startfile(path)  # type: ignore[attr-defined]
    elif IS_MAC:
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def reveal_file(path: str) -> None:
    if not os.path.exists(path):
        open_folder(str(Path(path).parent))
        return
    if IS_WIN:
        subprocess.Popen(f'explorer /select,"{os.path.normpath(path)}"')
    elif IS_MAC:
        subprocess.Popen(["open", "-R", path])
    else:
        open_folder(str(Path(path).parent))


def _win_data_object(shell32, paths: list[str]):
    """The shell's own data object for these files, as Explorer makes one."""
    import ctypes
    from ctypes import wintypes

    shell32.SHParseDisplayName.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
                                           wintypes.DWORD, ctypes.c_void_p]
    shell32.SHParseDisplayName.restype = shell32.SHCreateShellItemArrayFromIDLists.restype = ctypes.HRESULT
    shell32.SHCreateShellItemArrayFromIDLists.argtypes = [wintypes.UINT, ctypes.c_void_p,
                                                          ctypes.POINTER(ctypes.c_void_p)]
    shell32.ILFree.argtypes, shell32.ILFree.restype = [ctypes.c_void_p], None
    iid = uuid.UUID("0000010e-0000-0000-C000-000000000046").bytes_le       # IDataObject
    handler = uuid.UUID("b8c0bd9f-ed24-455c-83e6-d5390c4fe8c4").bytes_le   # BHID_DataObject
    pidls = (ctypes.c_void_p * len(paths))()
    items, obj = ctypes.c_void_p(), ctypes.c_void_p()
    try:
        for n, path in enumerate(paths):
            one = ctypes.c_void_p()
            shell32.SHParseDisplayName(os.path.normpath(path), None, ctypes.byref(one), 0, None)
            pidls[n] = one.value
        shell32.SHCreateShellItemArrayFromIDLists(len(paths), pidls, ctypes.byref(items))
        table = ctypes.cast(items, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p,
                           ctypes.c_void_p)(table[3])(items, None, handler, iid, ctypes.byref(obj))
    finally:
        _com_release(items)
        for pidl in pidls:
            if pidl:
                shell32.ILFree(pidl)
    return obj


def _com_release(obj) -> None:
    import ctypes
    if obj:
        table = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(table[2])(obj)


DRAG_LOCK = threading.Lock()


def drag_files(paths: list[str]) -> None:
    """Carry on, as a real Windows file drag, a drag begun on Siphon's page.

    A page can only drag out a copy in a temporary folder, which a DAW project
    would then point to. This one hands over the files where they are. Copy is
    the only effect on offer, so a drop on a folder never moves the original.
    """
    if not DRAG_LOCK.acquire(blocking=False):
        return
    try:
        import ctypes
        from ctypes import wintypes

        user32, ole32, shell32 = ctypes.WinDLL("user32"), ctypes.WinDLL("ole32"), ctypes.WinDLL("shell32")
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.c_void_p]
        user32.GetAsyncKeyState.restype = ctypes.c_short
        user32.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
        shell32.SHDoDragDrop.argtypes = [wintypes.HWND, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
                                         ctypes.POINTER(wintypes.DWORD)]
        # Siphon is not DPI aware: without this, on a scaled screen the drop
        # would aim at another spot than the one under the pointer
        user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
        if ole32.OleInitialize(None) < 0:
            raise OSError("OleInitialize failed")
        me, page, obj = threading.get_native_id(), 0, None
        try:
            obj = _win_data_object(shell32, paths)
            button = 0x02 if user32.GetSystemMetrics(23) else 0x01             # SM_SWAPBUTTON
            if user32.GetAsyncKeyState(button) >= 0:
                return          # already let go: a drag begun now would drop by itself
            # the pressed button belongs to the browser; sharing its input queue
            # is what lets this thread take the drag over
            page = user32.GetWindowThreadProcessId(user32.GetForegroundWindow(), None)
            if page and not user32.AttachThreadInput(me, page, True):
                page = 0
            effect = wintypes.DWORD()
            shell32.SHDoDragDrop(None, obj, None, 1, ctypes.byref(effect))     # DROPEFFECT_COPY
        finally:
            if page:
                user32.AttachThreadInput(me, page, False)
            _com_release(obj)
            ole32.OleUninitialize()
    except Exception as exc:
        log.warning("could not drag the file out: %s", exc)
    finally:
        DRAG_LOCK.release()


PICKER = r"""
import sys
import tkinter as tk
from tkinter import filedialog
root = tk.Tk()
root.withdraw()
root.attributes("-topmost", True)
root.lift()
root.focus_force()
root.update()
path = filedialog.askdirectory(initialdir=sys.argv[1], title=sys.argv[2], mustexist=False, parent=root)
root.destroy()
sys.stdout.write(path or "")
"""


def choose_folder(current: str, title: str) -> str | None:
    res = run_quiet([console_python(), "-c", PICKER, current, title], timeout=3600)
    if res.returncode != 0:
        lines = (res.stderr or "").strip().splitlines()
        raise RuntimeError(lines[-1] if lines else "folder picker unavailable")
    out = res.stdout.strip()
    return str(Path(out)) if out else None


def find_app_browser() -> tuple[str, str] | None:
    """(name, executable) of a Chromium browser that can draw Siphon in a window
    of its own (--app).

    Edge comes last: every Windows has it, but in a fresh profile it signs in
    with the Windows account by itself and asks to sync, which a plain tool
    window has no business doing. Firefox has no such mode, so a Firefox-only
    machine keeps the tab.
    """
    if IS_WIN:
        names = (("chrome", r"Google\Chrome\Application\chrome.exe"),
                 ("brave", r"BraveSoftware\Brave-Browser\Application\brave.exe"),
                 ("chromium", r"Chromium\Application\chrome.exe"),
                 ("edge", r"Microsoft\Edge\Application\msedge.exe"))
        roots = [os.environ.get(k) for k in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")]
        for key, name in names:
            for root in filter(None, roots):
                if (Path(root) / name).is_file():
                    return key, str(Path(root) / name)
        return None
    if IS_MAC:
        apps = (("chrome", "Google Chrome"), ("brave", "Brave Browser"), ("chromium", "Chromium"),
                ("edge", "Microsoft Edge"))
        for key, app in apps:
            for base in (Path("/Applications"), Path.home() / "Applications"):
                exe = base / f"{app}.app" / "Contents" / "MacOS" / app
                if exe.is_file():
                    return key, str(exe)
        return None
    for key, name in (("chrome", "google-chrome"), ("chrome", "google-chrome-stable"), ("brave", "brave-browser"),
                      ("chromium", "chromium"), ("chromium", "chromium-browser"),
                      ("edge", "microsoft-edge"), ("edge", "microsoft-edge-stable")):
        found = shutil.which(name)
        if found:
            return key, found
    return None


def _win_work_area(x: int | None = None, y: int | None = None) -> tuple[int, int, int, int] | None:
    """Work area (left, top, right, bottom) of the screen holding (x, y), or of the
    main screen; None when that point is on no screen at all. Siphon runs without
    DPI awareness, so these are the same scaled pixels the browser's flags take."""
    import ctypes
    from ctypes import wintypes

    class MONITORINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                    ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]

    user32 = ctypes.windll.user32
    user32.MonitorFromPoint.restype = wintypes.HANDLE
    user32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
    user32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MONITORINFO)]
    point = wintypes.POINT(0 if x is None else x, 0 if y is None else y)
    # MONITOR_DEFAULTTONULL for a saved spot (a screen since unplugged), PRIMARY otherwise
    mon = user32.MonitorFromPoint(point, 0 if x is not None else 1)
    if not mon:
        return None
    info = MONITORINFO()
    info.cbSize = ctypes.sizeof(MONITORINFO)
    if not user32.GetMonitorInfoW(mon, ctypes.byref(info)):
        return None
    r = info.rcWork
    return r.left, r.top, r.right, r.bottom


def window_geometry(saved) -> tuple[int, int, int | None, int | None]:
    """Size and place of Siphon's window: where it was last left, if that is still
    on a screen, otherwise a reasonable size in the middle of the main screen."""
    w, h = WINDOW_SIZE
    x = y = None
    # wider than allowed, it was saved while maximized: not a size anyone chose
    if (isinstance(saved, dict) and all(isinstance(saved.get(k), int) for k in "xywh")
            and saved["w"] <= WINDOW_MAX_W + 2):
        w, h, x, y = max(saved["w"], WINDOW_MIN[0]), max(saved["h"], WINDOW_MIN[1]), saved["x"], saved["y"]
    if not IS_WIN:
        return w, h, x, y
    try:
        if x is not None and _win_work_area(x + w // 2, y + 10):   # its title bar is reachable
            return w, h, x, y
        area = _win_work_area()
    except Exception:
        return w, h, x, y
    if not area:
        return w, h, None, None
    left, top, right, bottom = area
    w, h = min(w, right - left), min(h, bottom - top - 24)
    return w, h, left + (right - left - w) // 2, top + max(0, (bottom - top - h) // 2)


# ───────────────────────────── HTTP ─────────────────────────────

class State:
    def __init__(self, port: int):
        self.port = port
        self.engine = Engine()
        self.jobs = JobManager(self.engine)
        cfg = read_json(CONFIG_FILE, {})
        self.dests = Destinations(cfg)
        want = str(cfg.get("cookiesFrom") or "").lower()
        self.engine.cookies_from = want if want in COOKIE_BROWSERS else ""
        self.open_in = cfg.get("openIn") if cfg.get("openIn") in OPEN_IN else "window"
        self.window_bounds = cfg.get("window") if isinstance(cfg.get("window"), dict) else None
        self.app_browser = find_app_browser()
        self.cfg_lock = threading.Lock()      # config writes arrive from several threads
        self.last_seen = time.time()
        self.page_seen = 0.0                  # last poll from a Siphon page
        self.page_loaded = 0.0                # last time a Siphon page loaded its state
        self.window_closed = 0.0              # when Siphon's own window last closed
        self.window_opened: dict | None = None  # the bounds it was last opened with
        self.server: ThreadingHTTPServer | None = None

    @property
    def folder(self) -> str:
        return self.dests.current()["folder"]

    def save_config(self) -> None:
        with self.cfg_lock:
            write_json(CONFIG_FILE, {"destinations": self.dests.items, "active": self.dests.active,
                                     "cookiesFrom": self.engine.cookies_from, "openIn": self.open_in,
                                     "window": self.window_bounds})


STATE: State | None = None
URL_RE = re.compile(r"^https?://[^\s/$.?#][^\s]*$", re.I)


class Handler(BaseHTTPRequestHandler):
    server_version = f"{APP}/{VERSION}"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # quiet
        pass

    # ── guards ──
    def _host_ok(self) -> bool:
        assert STATE
        host = (self.headers.get("Host") or "").lower()
        return host in {f"127.0.0.1:{STATE.port}", f"localhost:{STATE.port}"}

    def _origin_ok(self) -> bool:
        assert STATE
        if self.headers.get("X-Siphon") != "1":
            return False
        # only Siphon's own page: another site cannot send this header to it
        # without a preflight, and no preflight is ever answered
        return self.headers.get("Origin") in (None, f"http://127.0.0.1:{STATE.port}", f"http://localhost:{STATE.port}")

    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        extra = extra or {}
        if "Cache-Control" not in extra:
            self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in extra.items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, code: int, data) -> None:
        self._send(code, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length > 65536:
            raise ValueError("body too large")
        raw = self.rfile.read(length) if length else b"{}"
        data = json.loads(raw.decode("utf-8") or "{}")
        if not isinstance(data, dict):
            raise ValueError("bad body")
        return data

    # ── GET ──
    def do_GET(self):
        assert STATE
        if not self._host_ok():
            return self._send(403, b"Forbidden", "text/plain")
        STATE.last_seen = time.time()
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            body = (WEB / "index.html").read_bytes()
            return self._send(200, body, "text/html; charset=utf-8",
                              {"Content-Security-Policy": "default-src 'self'; img-src * data: blob:; "
                               "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
                               "connect-src 'self'; frame-ancestors 'none'"})
        if path == "/icon.svg":
            return self._send(200, (WEB / "icon.svg").read_bytes(), "image/svg+xml")
        m = re.fullmatch(r"/fonts/([a-z0-9-]+\.woff2)", path)
        if m and (WEB / "fonts" / m.group(1)).is_file():
            return self._send(200, (WEB / "fonts" / m.group(1)).read_bytes(), "font/woff2",
                              {"Cache-Control": "max-age=604800"})
        if path == "/api/ping":
            return self._json(200, {"app": APP, "version": VERSION})
        if path == "/api/state":
            STATE.page_loaded = time.time()
            STATE.window_closed = 0.0         # a page is open again
            threading.Thread(target=sharpen_window_icon, daemon=True).start()
            return self._json(200, {"app": APP, "version": VERSION, "folder": STATE.folder,
                                    "openIn": STATE.open_in, "windowAvailable": bool(STATE.app_browser),
                                    "canDrag": IS_WIN,
                                    "maxWidth": WINDOW_MAX_W if IS_WIN else 0,
                                    "destinations": STATE.dests.public(),
                                    "cookiesFrom": STATE.engine.cookies_from, "browsers": list(COOKIE_BROWSERS),
                                    "engine": STATE.engine.snapshot(), "jobs": STATE.jobs.list()})
        if path == "/api/jobs":
            STATE.page_seen = time.time()
            return self._json(200, {"jobs": STATE.jobs.list(), "engine": STATE.engine.snapshot()})
        m = re.fullmatch(r"/api/jobs/([0-9a-f]{12})/(file|audio)", path)
        if m:
            job = STATE.jobs.get(m.group(1))
            if not job:
                return self._send(404, b"Not found", "text/plain")
            if m.group(2) == "audio":           # played in the page, so inline and seekable
                src = job.source_file()
                if not src:
                    return self._send(404, b"Not found", "text/plain")
                return self._stream_file(src, download=False)
            if job.status != "done" or len(job.files) != 1 or not os.path.isfile(job.files[0]):
                return self._send(404, b"Not found", "text/plain")
            return self._stream_file(job.files[0])
        return self._send(404, b"Not found", "text/plain")

    do_HEAD = do_GET

    def _stream_file(self, path: str, download: bool = True) -> None:
        """Serve a file, honouring Range.

        An <audio> element cannot seek without it: the browser asks for the
        byte window around the position you clicked, and a server that always
        answers with the whole file forces it to buffer from zero every time.
        """
        size = os.path.getsize(path)
        ctype = "application/octet-stream" if download else \
            MEDIA_TYPES.get(Path(path).suffix.lower(), "application/octet-stream")
        try:
            window = parse_range(self.headers.get("Range"), size)
        except ValueError:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        start, end = window if window else (0, size - 1)
        status = 206 if window else 200
        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        if download:
            name = Path(path).name
            ascii_name = re.sub(r'[^\x20-\x7e]|["\\]', "_", name)
            self.send_header("Content-Disposition",
                             f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name)}")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command == "HEAD":
            return
        try:
            with open(path, "rb") as fh:
                fh.seek(start)
                left = length
                while left > 0:
                    chunk = fh.read(min(262144, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionError):
            pass        # seeking away mid-read is normal, not an error

    # ── POST ──
    def do_POST(self):
        assert STATE
        if not self._host_ok() or not self._origin_ok():
            # the body is left unread, so the connection cannot carry another
            # request: it would be parsed from the middle of this one
            self.close_connection = True
            return self._send(403, b"Forbidden", "text/plain")
        STATE.last_seen = time.time()
        path = urlparse(self.path).path
        try:
            body = self._body()
        except Exception:
            return self._json(400, {"error": "bad_request"})
        try:
            return self._route_post(path, body)
        except Exception as exc:
            log.exception("POST %s failed", path)
            return self._json(500, {"error": "server", "detail": str(exc)[:300]})

    def _route_post(self, path: str, body: dict):
        assert STATE
        if path == "/api/info":
            url = str(body.get("url") or "").strip()
            if len(url) > 2048 or not URL_RE.match(url):
                return self._json(400, {"error": "invalid_url"})
            url = expand_spotify(url)
            try:
                if spotify_ref(url):
                    return self._json(200, {"info": spotify_info(STATE.engine, url, bool(body.get("private")))})
                return self._json(200, {"info": fetch_info(STATE.engine, url, bool(body.get("private")))})
            except InfoError as e:
                return self._json(422, {"error": e.code, "detail": e.detail})

        if path == "/api/search":
            # Words instead of a link: the songs shelf of YouTube Music, the
            # label-delivered studio versions, as for Spotify tracks. No account.
            query = " ".join(str(body.get("q") or "").split())[:200]
            if len(query) < 2:
                return self._json(400, {"error": "bad_query"})
            try:
                songs = ytmusic_songs(query)
            except Exception as exc:
                # the query itself stays out of the log, as a private lookup would
                log.warning("YouTube Music search failed (%s), trying yt-dlp", exc)
                try:
                    songs = ytmusic_songs_slow(STATE.engine, query)
                except Exception as exc2:
                    return self._json(502, {"error": "search", "detail": str(exc2)[:200]})
            results = [{**s, "url": f"https://music.youtube.com/watch?v={s['id']}"}
                       for s in songs if re.fullmatch(r"[\w-]{11}", s.get("id") or "")][:SEARCH_RESULTS]
            return self._json(200, {"results": results})

        if path == "/api/tracklist":
            url = str(body.get("url") or "").strip()
            if len(url) > 2048 or not URL_RE.match(url):
                return self._json(400, {"error": "invalid_url"})
            try:
                duration = max(0, int(body.get("duration") or 0))
            except (TypeError, ValueError):
                duration = 0
            try:
                found = fetch_comment_tracklist(STATE.engine, url, duration)
            except InfoError as e:
                return self._json(422, {"error": e.code, "detail": e.detail})
            return self._json(200, {"scanned": found["scanned"],
                                    "source": {"key": "comments", "marks": found["marks"],
                                               "author": found["author"], "likes": found["likes"]}})

        if path == "/api/download":
            url = str(body.get("url") or "").strip()
            if len(url) > 2048 or not URL_RE.match(url):
                return self._json(400, {"error": "invalid_url"})
            dest = STATE.dests.get(body.get("destination"))
            # the destination carries the format; an explicit one still wins, for
            # retries and for callers that know what they want
            preset = (normalize_preset(body.get("mode"), body.get("format"), body.get("quality"))
                      if body.get("mode") else {k: dest[k] for k in ("mode", "format", "quality")})
            if not preset:
                return self._json(400, {"error": "bad_format"})
            thumb = str(body.get("thumbnail") or "")
            title = str(body.get("title") or "")[:300]
            try:
                count = max(0, int(body.get("count") or 0))
            except (TypeError, ValueError):
                count = 0
            playlist = bool(body.get("playlist"))
            # A Spotify list (and a retry of one) comes here as its Spotify link:
            # read its tracks now, it takes half a second, so the job knows what
            # it is from its first line in the list.
            url = expand_spotify(url)
            sp = None
            if spotify_ref(url):
                try:
                    sp = spotify_list(url)
                except InfoError as e:
                    return self._json(422, {"error": e.code, "detail": e.detail})
                playlist = sp["kind"] != "track"
                title = title or (track_name(sp["tracks"][0]) if not playlist else sp["title"])
                thumb = thumb or sp["thumbnail"]
                count = len(sp["tracks"])
                if preset["mode"] == "video":       # a song, so the sound of it
                    preset = {"mode": "audio", "format": "mp3", "quality": 320}
            private = bool(body.get("private"))
            job = STATE.jobs.add({
                "url": url, **preset,
                "mute": bool(body.get("mute")), "private": private, "zip": bool(body.get("zip")),
                # un prive ne garde meme pas son titre en memoire
                "title": "" if private else title,
                "thumbnail": "" if private or not thumb.startswith(("http://", "https://")) else thumb,
                "playlist": playlist, "marks": clean_marks(body.get("marks")),
                "duration": body.get("duration"), "count": count, "folder": dest["folder"],
                "name": str(body.get("name") or "")[:200], "spotify": sp,
            })
            return self._json(200, {"job": job.public()})

        if path == "/api/settings":
            changed = False
            if "cookiesFrom" in body:
                want = str(body.get("cookiesFrom") or "").lower()
                STATE.engine.cookies_from = want if want in COOKIE_BROWSERS else ""
                changed = True
            if body.get("openIn") in OPEN_IN:
                STATE.open_in = body["openIn"]
                changed = True
            if changed:
                STATE.save_config()
            return self._json(200, {"cookiesFrom": STATE.engine.cookies_from,
                                    "browsers": list(COOKIE_BROWSERS), "openIn": STATE.open_in,
                                    "windowAvailable": bool(STATE.app_browser)})

        if path == "/api/window":
            # where Siphon's own window was left, so the next one opens there
            try:
                bounds = {k: int(body[k]) for k in ("x", "y", "w", "h")}
            except (KeyError, TypeError, ValueError):
                return self._json(400, {"error": "bad_bounds"})
            if not (0 < bounds["w"] < 20000 and 0 < bounds["h"] < 20000
                    and abs(bounds["x"]) < 40000 and abs(bounds["y"]) < 40000):
                return self._json(400, {"error": "bad_bounds"})
            # On a scaled screen the page measures its window a pixel off from the
            # size it was opened at; kept as is, the window would grow every launch.
            for k, v in (STATE.window_opened or {}).items():
                if abs(bounds[k] - v) <= 2:
                    bounds[k] = v
            if IS_WIN and bounds["w"] > WINDOW_MAX_W + 2:
                return self._json(200, {"ok": True})      # about to be narrowed by fit_window
            if bounds != STATE.window_bounds:
                STATE.window_bounds = bounds
                STATE.save_config()
            return self._json(200, {"ok": True})

        if path == "/api/window-fit":
            threading.Thread(target=fit_window, daemon=True).start()
            return self._json(200, {"ok": True})

        if path == "/api/window-closed":
            STATE.window_closed = time.time()
            return self._json(200, {"ok": True})

        if path == "/api/open":
            # a second launch while this one runs: show the page again
            threading.Thread(target=open_page, daemon=True).start()
            return self._json(200, {"ok": True})

        if path == "/api/destinations/select":
            if not STATE.dests.select(str(body.get("id") or "")):
                return self._json(404, {"error": "not_found"})
            STATE.save_config()
            return self._json(200, {"destinations": STATE.dests.public()})

        if path == "/api/destinations/save":
            saved = STATE.dests.save(body)
            if not saved:
                return self._json(400, {"error": "bad_destination"})
            STATE.save_config()
            return self._json(200, {"destinations": STATE.dests.public(), "saved": saved})

        if path == "/api/destinations/remove":
            if not STATE.dests.remove(str(body.get("id") or "")):
                return self._json(400, {"error": "bad_destination"})
            STATE.save_config()
            return self._json(200, {"destinations": STATE.dests.public()})

        if path == "/api/destinations/add":
            try:                   # a destination without a folder is meaningless, so ask first
                picked = choose_folder(STATE.folder, str(body.get("title") or "Download folder"))
            except Exception as exc:
                return self._json(500, {"error": "picker", "detail": str(exc)[:200]})
            if picked:
                Path(picked).mkdir(parents=True, exist_ok=True)
                saved = STATE.dests.save({"folder": picked, "name": Path(picked).name,
                                          "mode": "audio", "format": "mp3", "quality": 320})
                if not saved:
                    return self._json(400, {"error": "too_many"})
                STATE.dests.select(saved["id"])
                STATE.save_config()
            return self._json(200, {"destinations": STATE.dests.public()})

        m = re.fullmatch(r"/api/jobs/([0-9a-f]{12})/peaks", path)
        if m:
            job = STATE.jobs.get(m.group(1))
            src = job.source_file() if job else None
            if not job or not src:
                return self._json(404, {"error": "not_found"})
            ff = STATE.engine.ffmpeg()
            if not ff:
                return self._json(500, {"error": "engine"})
            try:
                start = max(0.0, float(body.get("start") or 0))
                end = float(body.get("end") or 0)
                buckets = max(200, min(4000, int(body.get("buckets") or PEAK_BUCKETS)))
            except (TypeError, ValueError):
                return self._json(400, {"error": "bad_request"})
            if end > start:                 # a zoomed window: traced fresh, never cached
                try:
                    peaks, _ = compute_peaks(ff, src, buckets, start, end - start)
                except Exception as exc:
                    log.warning("window peaks for %s failed: %s", job.id, exc)
                    return self._json(422, {"error": "convert", "detail": str(exc)[:200]})
                return self._json(200, {"peaks": peaks, "start": start, "end": end})
            if not job.peaks:               # whole file: kept, the decode is the costly part
                try:
                    job.peaks, seconds = compute_peaks(ff, src)
                except Exception as exc:
                    log.warning("peaks for %s failed: %s", job.id, exc)
                    return self._json(422, {"error": "convert", "detail": str(exc)[:200]})
                if seconds:
                    job.duration = seconds
            return self._json(200, {"peaks": job.peaks, "duration": job.duration,
                                    "name": Path(src).name})

        m = re.fullmatch(r"/api/jobs/([0-9a-f]{12})/split", path)
        if m:
            job = STATE.jobs.get(m.group(1))
            src = job.source_file() if job else None
            if not job or not src:
                return self._json(404, {"error": "not_found"})
            if job.status not in ("done", "error", "canceled"):
                return self._json(409, {"error": "busy"})
            marks = clean_marks(body.get("marks"))
            if not marks:
                return self._json(400, {"error": "bad_request"})
            threading.Thread(target=STATE.jobs.run_split, args=(job, marks, src), daemon=True).start()
            return self._json(200, {"job": job.public()})

        m = re.fullmatch(r"/api/jobs/([0-9a-f]{12})/(cancel|reveal)", path)
        if m:
            job = STATE.jobs.get(m.group(1))
            if not job:
                return self._json(404, {"error": "not_found"})
            if m.group(2) == "cancel":
                return self._json(200, {"ok": STATE.jobs.cancel(job.id)})
            if job.files:
                target = job.files[0]
                if job.playlist:
                    open_folder(str(Path(target).parent))
                else:
                    reveal_file(target)
            else:
                open_folder(job.folder)
            return self._json(200, {"ok": True})

        m = re.fullmatch(r"/api/jobs/([0-9a-f]{12})/drag", path)
        if m:
            job = STATE.jobs.get(m.group(1))
            if not job or not IS_WIN:
                return self._json(404, {"error": "not_found"})
            files = [f for f in job.files if os.path.isfile(f)]
            if job.status != "done" or not files:
                return self._json(404, {"error": "file_gone"})
            threading.Thread(target=drag_files, args=(files,), daemon=True).start()
            return self._json(200, {"ok": True})

        if path == "/api/jobs/clear":
            STATE.jobs.clear_finished()
            return self._json(200, {"jobs": STATE.jobs.list()})

        if path == "/api/folder/open":
            open_folder(STATE.folder)
            return self._json(200, {"ok": True})

        if path == "/api/folder/choose":
            try:
                picked = choose_folder(STATE.folder, str(body.get("title") or "Download folder"))
            except Exception as exc:
                return self._json(500, {"error": "picker", "detail": str(exc)[:200]})
            if picked:
                Path(picked).mkdir(parents=True, exist_ok=True)
                STATE.dests.current()["folder"] = picked   # re-points the selected destination
                STATE.save_config()
            return self._json(200, {"folder": STATE.folder, "destinations": STATE.dests.public()})

        if path == "/api/engine/update":
            if STATE.jobs.active_count():
                return self._json(409, {"error": "busy"})
            threading.Thread(target=STATE.engine.update, kwargs={"force": True}, daemon=True).start()
            time.sleep(0.2)
            return self._json(200, {"engine": STATE.engine.snapshot()})

        if path == "/api/quit":
            self._json(200, {"ok": True})
            threading.Thread(target=shutdown, daemon=True).start()
            return None

        return self._json(404, {"error": "not_found"})


# ───────────────────────────── lifecycle ─────────────────────────────

def shutdown() -> None:
    assert STATE
    time.sleep(0.3)
    STATE.jobs.cancel_all()
    deadline = time.time() + 10
    while STATE.jobs.running_count() and time.time() < deadline:
        time.sleep(0.2)
    log.info("shutting down")
    if STATE.server:
        STATE.server.shutdown()


def open_window(url: str) -> bool:
    """Open Siphon in a window of its own: a Chromium --app window, with its own
    profile so it never mixes with the user's browsing and comes up at its size."""
    assert STATE
    if not STATE.app_browser:
        return False
    key, exe = STATE.app_browser
    w, h, x, y = window_geometry(STATE.window_bounds)
    # one profile per browser: a profile written by one is not for another to open
    args = [exe, f"--app={url}", f"--user-data-dir={WINDOW_PROFILE / key}", "--no-first-run",
            "--no-default-browser-check", f"--window-size={w},{h}"]
    if key == "edge":
        # without this a fresh Edge profile signs in with the Windows account and
        # opens a "we're syncing your data" dialog over Siphon
        args.append("--disable-features=msImplicitSignin")
    if x is not None and y is not None:
        args.append(f"--window-position={x},{y}")
    # The process is not watched for the window's closing: a browser already
    # running that profile takes the window over and exits, and Edge may hand
    # itself to another process. The page says when it goes (/api/window-closed).
    try:
        subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=not IS_WIN)
    except OSError as exc:
        log.warning("could not open a window with %s: %s", exe, exc)
        return False
    STATE.window_opened = {"w": w, "h": h, **({"x": x, "y": y} if x is not None and y is not None else {})}
    return True


def _win_siphon_windows(exe: str) -> list[int]:
    """Handles of Siphon's own windows, drawn by the browser `exe`."""
    import ctypes
    from ctypes import wintypes

    user32, kernel32 = ctypes.WinDLL("user32"), ctypes.WinDLL("kernel32")
    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [enum_proc, wintypes.LPARAM]
    user32.GetClassNameW.argtypes = user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                    ctypes.POINTER(wintypes.DWORD)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    def owner(hwnd) -> str:
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        proc = kernel32.OpenProcess(0x1000, False, pid.value)      # PROCESS_QUERY_LIMITED_INFORMATION
        if not proc:
            return ""
        buf, size = ctypes.create_unicode_buffer(1024), wintypes.DWORD(1024)
        ok = kernel32.QueryFullProcessImageNameW(proc, 0, buf, ctypes.byref(size))
        kernel32.CloseHandle(proc)
        return buf.value if ok else ""

    found = []

    @enum_proc
    def each(hwnd, _):
        cls, title = ctypes.create_unicode_buffer(64), ctypes.create_unicode_buffer(64)
        user32.GetClassNameW(hwnd, cls, 64)
        user32.GetWindowTextW(hwnd, title, 64)
        # exactly "Siphon": a tab in a normal window reads "Siphon - Google Chrome"
        if cls.value == "Chrome_WidgetWin_1" and title.value == APP and owner(hwnd).lower() == exe.lower():
            found.append(hwnd)
        return True

    user32.EnumWindows(each, 0)
    return found


def _win_sharp_icon(exe: str, icons: dict) -> int:
    """Give Siphon's window its icon from Siphon.ico; returns how many windows
    matched. `icons` keeps the loaded handles, which must outlive the call."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32")
    user32.GetDpiForWindow.argtypes = [wintypes.HWND]
    user32.LoadImageW.restype = wintypes.HANDLE
    user32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT,
                                  ctypes.c_int, ctypes.c_int, wintypes.UINT]
    user32.SendMessageTimeoutW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
                                           wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t)]
    found = _win_siphon_windows(exe)
    for hwnd in found:
        dpi = user32.GetDpiForWindow(hwnd) or 96
        for kind, base in ((0, 16), (1, 32)):                      # ICON_SMALL, ICON_BIG
            px = round(base * dpi / 96)
            if px not in icons:
                icons[px] = user32.LoadImageW(None, str(BASE / "Siphon.ico"), 1, px, px, 0x10)
            now = ctypes.c_size_t()
            user32.SendMessageTimeoutW(hwnd, 0x7F, kind, 0, 2, 500, ctypes.byref(now))        # WM_GETICON
            if icons[px] and now.value != icons[px]:
                user32.SendMessageTimeoutW(hwnd, 0x80, kind, icons[px], 2, 500, ctypes.byref(now))   # WM_SETICON
    return len(found)


FIT_LOCK = threading.Lock()
BEFORE_TALL: dict = {}               # window -> where it was before it was made full height


def fit_window() -> None:
    """Keep Siphon's window no wider than the page has a use for.

    A browser has no maximum size to set, so this puts the window right after
    the fact. Maximizing gives the full height at the allowed width, as the zoom
    button of a Mac window fits it to its content; again, and it goes back.
    """
    if not IS_WIN or not STATE or not STATE.app_browser or not FIT_LOCK.acquire(blocking=False):
        return
    try:
        import ctypes
        from ctypes import wintypes

        class MONITORINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                        ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]

        user32, dwmapi = ctypes.WinDLL("user32"), ctypes.WinDLL("dwmapi")
        user32.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
        user32.GetAsyncKeyState.restype = ctypes.c_short
        user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.IsZoomed.argtypes = user32.IsIconic.argtypes = user32.GetDpiForWindow.argtypes = [wintypes.HWND]
        user32.MonitorFromWindow.restype = wintypes.HANDLE
        user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
        user32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MONITORINFO)]
        user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND] + [ctypes.c_int] * 4 + [wintypes.UINT]
        dwmapi.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))           # real pixels, on every screen

        def rect(hwnd):
            r = wintypes.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(r))
            return r.left, r.top, r.right - r.left, r.bottom - r.top

        # never pull on a window whose edge is still held
        held = time.time()
        while (user32.GetAsyncKeyState(1) < 0 or user32.GetAsyncKeyState(2) < 0) and time.time() - held < 30:
            time.sleep(0.03)
        for hwnd in _win_siphon_windows(STATE.app_browser[1]):
            if user32.IsIconic(hwnd):
                continue
            widest = round(WINDOW_MAX_W * user32.GetDpiForWindow(hwnd) / 96)
            zoomed = bool(user32.IsZoomed(hwnd))
            if not zoomed and rect(hwnd)[2] <= widest + 2:
                continue
            info = MONITORINFO()
            info.cbSize = ctypes.sizeof(MONITORINFO)
            user32.GetMonitorInfoW(user32.MonitorFromWindow(hwnd, 2), ctypes.byref(info))
            area = info.rcWork
            if zoomed:
                user32.ShowWindow(hwnd, 9)                                 # SW_RESTORE
            x, y, w, h = rect(hwnd)
            # the frame has invisible edges, which must hang outside the screen
            seen = wintypes.RECT()
            if dwmapi.DwmGetWindowAttribute(hwnd, 9, ctypes.byref(seen), ctypes.sizeof(seen)):
                seen = wintypes.RECT(x, y, x + w, y + h)
            left, top = seen.left - x, seen.top - y
            right, bottom = x + w - seen.right, y + h - seen.bottom
            if zoomed:
                tall = (area.top - top, area.bottom - area.top + top + bottom)
                if abs(y - tall[0]) <= 4 and abs(h - tall[1]) <= 4 and hwnd in BEFORE_TALL:
                    x, y, w, h = BEFORE_TALL.pop(hwnd)
                else:
                    if w <= widest + 2:
                        BEFORE_TALL[hwnd] = (x, y, w, h)
                    x, w = x + (w - widest) // 2, widest
                    y, h = tall
            else:
                w = widest
            x = max(area.left - left, min(x, area.right + right - w))
            user32.SetWindowPos(hwnd, None, x, y, w, h, 0x0014)            # NOZORDER | NOACTIVATE
    except Exception as exc:
        log.warning("could not fit the window: %s", exc)
    finally:
        FIT_LOCK.release()


WINDOW_ICONS: dict = {}


def sharpen_window_icon() -> None:
    """Chrome makes an --app window's taskbar icon by enlarging the page's 16 px
    favicon, which comes out blurred. Replace it, for a few seconds after a page
    load: Chrome sets its own once the favicon is in, at no known moment."""
    if not IS_WIN or not STATE or not STATE.app_browser:
        return
    try:
        for _ in range(16):
            _win_sharp_icon(STATE.app_browser[1], WINDOW_ICONS)
            time.sleep(0.5)
    except Exception as exc:
        log.warning("could not set the window icon: %s", exc)


def open_page() -> None:
    """Show Siphon: in its own window when it can and should, else in a browser tab."""
    assert STATE
    url = f"http://127.0.0.1:{STATE.port}/"
    if STATE.open_in == "window":
        asked = time.time()
        if open_window(url):
            # a browser that starts and then shows nothing (a broken install, a
            # sandbox refusing the profile folder) must not leave Siphon invisible
            while time.time() - asked < 20:
                time.sleep(0.5)
                if STATE.page_loaded > asked:
                    return
            log.warning("the window never loaded the page, opening a tab instead")
    webbrowser.open(url)


def watchdog() -> None:
    assert STATE
    while True:
        time.sleep(15)
        idle = time.time() - STATE.last_seen
        limit = WINDOW_EXIT_SECONDS if STATE.window_closed else IDLE_EXIT_SECONDS
        if idle > limit and not STATE.jobs.active_count() and not STATE.engine.lock.locked():
            log.info("no open page for %ss, exiting", int(idle))
            shutdown()
            return


def find_running_instance() -> int | None:
    """Port of an already running Siphon, so a second launch just opens the page.

    The ports are tried all at once. On Windows a closed port does not refuse
    at once but after its timeout, so one after the other they cost a cold
    start some six seconds."""
    from concurrent.futures import ThreadPoolExecutor

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def probe(port: int) -> int | None:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                pass
        except OSError:
            return None
        try:
            with opener.open(f"http://127.0.0.1:{port}/api/ping", timeout=1.5) as r:
                if json.loads(r.read().decode()).get("app") == APP:
                    return port
        except Exception:
            pass
        return None

    ports = range(DEFAULT_PORT, DEFAULT_PORT + 20)
    with ThreadPoolExecutor(max_workers=len(ports)) as pool:
        return next((p for p in pool.map(probe, ports) if p), None)


def ask_to_open(port: int) -> bool:
    """Have the running Siphon show itself, the way its settings say (window or tab)."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/open", data=b"{}", method="POST",
                                 headers={"X-Siphon": "1", "Content-Type": "application/json"})
    try:
        with opener.open(req, timeout=3) as r:
            return r.status == 200
    except Exception:
        return False          # an older Siphon, without /api/open


def bind_server() -> ThreadingHTTPServer:
    last_err = None
    for port in range(DEFAULT_PORT, DEFAULT_PORT + 20):
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
            srv.daemon_threads = True
            return srv
        except OSError as exc:
            last_err = exc
    raise SystemExit(f"No free port near {DEFAULT_PORT}: {last_err}")


def main() -> None:
    global STATE
    setup_logging()
    no_browser = "--no-browser" in sys.argv
    running = find_running_instance()
    if running:
        if not no_browser and not ask_to_open(running):
            webbrowser.open(f"http://127.0.0.1:{running}/")
        return
    TMP.mkdir(parents=True, exist_ok=True)
    CACHE.mkdir(parents=True, exist_ok=True)
    for leftover in TMP.iterdir():
        remove_tree(leftover) if leftover.is_dir() else leftover.unlink(missing_ok=True)

    server = bind_server()
    port = server.server_address[1]
    STATE = State(port)
    STATE.server = server
    log.info("%s %s on http://127.0.0.1:%s (python %s)", APP, VERSION, port, sys.version.split()[0])

    def warm_engine():
        assert STATE
        STATE.engine.refresh_versions()
        if "--no-update" not in sys.argv:
            STATE.engine.update(force=False)

    threading.Thread(target=warm_engine, daemon=True).start()
    threading.Thread(target=watchdog, daemon=True).start()
    if not no_browser:
        def first_page():
            # A page left open when Siphon was quit keeps looking for it and
            # takes it back within a second. Opening another one on top would
            # leave two Siphons side by side, so give that page a moment first.
            time.sleep(1.5)
            if not STATE.page_seen:
                open_page()
        threading.Thread(target=first_page, daemon=True).start()
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        STATE.jobs.cancel_all()
        server.server_close()
        remove_tree(TMP)


if __name__ == "__main__":
    main()
