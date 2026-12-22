#!/usr/bin/env python3
"""MiniDLNA (ReadyMedia) media server integration for Simple NAS.

- Generates /etc/minidlna.conf from the active shares in shares.json that have the
  "dlna" service ticked (services.py) plus optional extra directories from add-on config.
- Uses mountcheck.available() so unmounted USB drives never expose empty mountpoints.
- Pins a persistent UUID under /data/minidlna/uuid so smart TVs and media players keep
  recognising the server across container restarts.
- Restricts network_interface to the LAN interface (default route) unless configured
  otherwise, preventing SSDP multicast issues with docker0/hassio/veth interfaces.
- Manages the minidlnad child process (start, stop, reload on config change, full rescan)
  and parses the built-in MiniDLNA HTTP status page for media counts and clients.
"""

import html
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.request
import uuid

import mountcheck
from services import offers

DEFAULT_PORT = 8200
DEFAULT_ROOT_CONTAINER = "."
VALID_MEDIA_TYPES = ("", "A", "V", "P", "PV")
VALID_ROOT_CONTAINERS = (".", "B", "M", "V", "P")

CONF_PATH = "/etc/minidlna.conf"
PID_PATH = "/var/run/minidlna/minidlna.pid"
DB_DIR = "/data/minidlna"
LOG_DIR = "/var/log/minidlna"
LOG_FILE = "/var/log/minidlna/minidlna.log"
EMPTY_DIR = "/run/simple-nas-dlna-empty"
UUID_FILE = "/data/minidlna/uuid"

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f\u2028\u2029]")
_IFACE_RE = re.compile(r"^[A-Za-z0-9_.:@-]{1,64}$")
_MEDIA_PREFIX_RE = re.compile(r"^(A|V|P|PV),(/.*)$")

_LOG_LEVEL_MAP = {
    "trace": "debug",
    "debug": "debug",
    "info": "info",
    "notice": "warn",
    "warning": "warn",
    "error": "error",
    "fatal": "fatal",
}


def clean_media_type(value) -> str:
    """Normalise per-share DLNA media type ('', 'A', 'V', 'P', 'PV')."""
    v = str(value or "").strip().upper()
    if v in ("ALL", "*"):
        return ""
    return v if v in VALID_MEDIA_TYPES else ""


def clean_root_container(value) -> str:
    v = str(value or DEFAULT_ROOT_CONTAINER).strip()
    return v if v in VALID_ROOT_CONTAINERS else DEFAULT_ROOT_CONTAINER


def clean_friendly_name(value, fallback="SimpleNAS") -> str:
    name = _CTRL_RE.sub(" ", str(value or "")).strip()
    if not name:
        name = _CTRL_RE.sub(" ", str(fallback or "SimpleNAS")).strip() or "SimpleNAS"
    return name[:64]


def clean_interface(value) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    valid = [p for p in parts if _IFACE_RE.match(p)]
    return ",".join(valid)


def detect_lan_interface() -> str:
    """Return the interface carrying the default route, matching run.sh (Avahi/WSDD)."""
    try:
        r = subprocess.run(["ip", "route", "show", "default"],
                           capture_output=True, text=True, timeout=3)
        if r.returncode == 0:
            for line in r.stdout.splitlines():
                tokens = line.split()
                for i in range(len(tokens) - 1):
                    if tokens[i] == "dev" and _IFACE_RE.match(tokens[i + 1]):
                        return tokens[i + 1]
    except Exception:
        pass
    return ""


def parse_extra_dir(entry):
    """Parse an extra_dirs config item ('/media/movies' or 'V,/media/movies') -> (media_type, path) or None."""
    if not isinstance(entry, str):
        return None
    raw = _CTRL_RE.sub("", entry).strip()
    if not raw:
        return None
    m = _MEDIA_PREFIX_RE.match(raw)
    if m:
        mtype, path = m.group(1), m.group(2).strip().rstrip("/")
    else:
        mtype, path = "", raw.rstrip("/")
    if not path.startswith("/"):
        return None
    if path == "":
        path = "/"
    return mtype, path


def collect_media_dirs(shares, extra_dirs=(), data_dir="/data", mounts=None, known_points=None,
                       check_available=True):
    """Collect active DLNA media directories from shares and optional extra_dirs.

    Returns a list of dicts: [{"name": str, "path": str, "type": str, "source": "share"|"extra", "available": bool}].
    """
    if check_available:
        mounts = mountcheck.mounted_points() if mounts is None else mounts
        if known_points is None:
            known_points = mountcheck.known_mountpoints(data_dir)

    result = []
    seen = set()

    for s in shares or []:
        if not isinstance(s, dict):
            continue
        if not offers(s, "dlna"):
            continue
        path = _CTRL_RE.sub("", str(s.get("path") or "")).strip().rstrip("/")
        if not path or not path.startswith("/"):
            continue
        mtype = clean_media_type(s.get("dlna_type", ""))
        key = (mtype, path)
        if key in seen:
            continue
        seen.add(key)
        avail = mountcheck.available(path, known_points, mounts) if check_available else True
        result.append({
            "name": str(s.get("name") or os.path.basename(path) or path),
            "path": path,
            "type": mtype,
            "source": "share",
            "available": avail,
        })

    for entry in extra_dirs or []:
        parsed = parse_extra_dir(entry)
        if not parsed:
            continue
        mtype, path = parsed
        key = (mtype, path)
        if key in seen:
            continue
        seen.add(key)
        avail = mountcheck.available(path, known_points, mounts) if check_available else True
        result.append({
            "name": os.path.basename(path) or path,
            "path": path,
            "type": mtype,
            "source": "extra",
            "available": avail,
        })

    return result


def load_or_create_uuid(uuid_file=UUID_FILE) -> str:
    """Return a persistent UUID for MiniDLNA so clients keep recognising the server."""
    try:
        if os.path.exists(uuid_file):
            with open(uuid_file, encoding="utf-8") as f:
                val = f.read().strip()
            if re.match(r"^[0-9a-fA-F-]{36}$", val):
                return val
    except OSError:
        pass
    val = str(uuid.uuid4())
    try:
        os.makedirs(os.path.dirname(uuid_file), exist_ok=True)
        with open(uuid_file, "w", encoding="utf-8") as f:
            f.write(val + "\n")
    except OSError:
        pass
    return val


def render_config(*, port=DEFAULT_PORT, friendly_name="SimpleNAS", interface="",
                  media_dirs=(), root_container=DEFAULT_ROOT_CONTAINER, inotify=True,
                  log_level="info", db_dir=DB_DIR, log_dir=LOG_DIR, empty_dir=EMPTY_DIR,
                  server_uuid=None) -> str:
    """Render a complete minidlna.conf file as a string."""
    port = max(1, min(int(port or DEFAULT_PORT), 65535))
    name = clean_friendly_name(friendly_name)
    iface = clean_interface(interface)
    root = clean_root_container(root_container)
    lvl = _LOG_LEVEL_MAP.get(str(log_level or "info").lower(), "warn")

    lines = [
        "# Generated automatically by Simple NAS - do not edit by hand",
        "user=root",
        f"port={port}",
        f"friendly_name={name}",
        f"db_dir={db_dir}",
        f"log_dir={log_dir}",
        f"log_level=general,artwork,database,inotify,scanner,metadata,http,ssdp,tivo={lvl}",
        f"root_container={root}",
        f"inotify={'yes' if inotify else 'no'}",
        "notify_interval=900",
        "strict_dlna=no",
        "enable_tivo=no",
        "wide_links=no",
        "model_name=Simple NAS MiniDLNA",
        "album_art_names=Cover.jpg/cover.jpg/AlbumArtSmall.jpg/albumartsmall.jpg/"
        "AlbumArt.jpg/albumart.jpg/Album.jpg/album.jpg/Folder.jpg/folder.jpg/Thumb.jpg/thumb.jpg",
    ]
    if iface:
        lines.append(f"network_interface={iface}")
    if server_uuid:
        lines.append(f"uuid={server_uuid}")
        lines.append(f"serial={server_uuid.replace('-', '')[:12]}")

    active_dirs = [d for d in media_dirs if d.get("available", True)]
    if active_dirs:
        for d in active_dirs:
            mtype = clean_media_type(d.get("type", ""))
            path = _CTRL_RE.sub("", str(d.get("path") or "")).strip()
            if not path:
                continue
            if mtype:
                lines.append(f"media_dir={mtype},{path}")
            else:
                lines.append(f"media_dir={path}")
    else:
        # Stand-in empty folder so minidlnad starts cleanly without scanning /opt
        lines.append(f"media_dir={empty_dir}")

    return "\n".join(lines) + "\n"


def parse_status_html(body: str) -> dict:
    """Parse MiniDLNA's built-in HTTP status page (http://127.0.0.1:<port>/).

    Extracts audio/video/image file counts and currently connected clients.
    """
    stats = {"audio": None, "video": None, "image": None, "clients": []}
    if not body:
        return stats

    def _find_count(label):
        m = re.search(rf"<td[^>]*>\s*{label}\s*(?:files)?\s*</td>\s*<td[^>]*>\s*(\d+)\s*</td>",
                      body, re.IGNORECASE)
        return int(m.group(1)) if m else None

    stats["audio"] = _find_count("Audio")
    stats["video"] = _find_count("Video")
    stats["image"] = _find_count("Image")

    # Connected clients table: ID | Type | IP Address | HW Address | Connections
    client_rows = re.findall(
        r"<tr[^>]*>\s*<td[^>]*>\s*\d+\s*</td>\s*<td[^>]*>(.*?)</td>\s*<td[^>]*>([\d.:a-fA-F]+)</td>"
        r"\s*<td[^>]*>(.*?)</td>\s*<td[^>]*>(\d+)</td>\s*</tr>",
        body, re.IGNORECASE | re.DOTALL,
    )
    for ctype, ip, mac, conns in client_rows:
        stats["clients"].append({
            "type": html.unescape(re.sub(r"<[^>]+>", "", ctype)).strip(),
            "ip": ip.strip(),
            "mac": html.unescape(re.sub(r"<[^>]+>", "", mac)).strip(),
            "connections": int(conns),
        })
    return stats


def fetch_status_html(port: int, timeout: float = 1.5) -> dict:
    """Query the local MiniDLNA presentation URL and return parsed stats."""
    url = f"http://127.0.0.1:{int(port)}/"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            raw = resp.read(131072).decode("utf-8", errors="replace")
        return parse_status_html(raw)
    except Exception:
        return {"audio": None, "video": None, "image": None, "clients": []}


def tail_log(path=LOG_FILE, lines=80) -> list:
    """Return the last N lines of the MiniDLNA log file."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            all_lines = f.read().splitlines()
        return all_lines[-max(1, min(int(lines), 500)):]
    except OSError:
        return []


class MiniDLNAManager:
    """Lifecycle controller for the minidlnad process inside Simple NAS."""

    def __init__(self, load_shares, get_opt, data_dir="/data",
                 conf_path=CONF_PATH, pid_path=PID_PATH, db_dir=DB_DIR,
                 log_dir=LOG_DIR, log_file=LOG_FILE, empty_dir=EMPTY_DIR,
                 binary=None):
        self._load_shares = load_shares
        self._get_opt = get_opt
        self._data_dir = data_dir
        self._conf_path = conf_path
        self._pid_path = pid_path
        self._db_dir = db_dir
        self._log_dir = log_dir
        self._log_file = log_file
        self._empty_dir = empty_dir
        self._binary_override = binary
        self._lock = threading.Lock()
        self._proc = None
        self._log_fh = None
        self._last_conf = None
        self._last_error = None
        self._last_rescan = 0.0
        self._resolved_interface = ""

    def _binary(self):
        if self._binary_override is not None:
            return self._binary_override
        return shutil.which("minidlnad")

    def enabled(self) -> bool:
        return bool(self._get_opt("dlna_enabled", False))

    def _settings(self) -> dict:
        port = int(self._get_opt("dlna_port", DEFAULT_PORT) or DEFAULT_PORT)
        nas_name = self._get_opt("nas_name", os.environ.get("NAS_NAME", "SimpleNAS"))
        friendly_name = clean_friendly_name(self._get_opt("dlna_friendly_name", ""), fallback=nas_name)
        cfg_iface = clean_interface(self._get_opt("dlna_network_interface", ""))
        iface = cfg_iface or detect_lan_interface()
        root_container = clean_root_container(self._get_opt("dlna_root_container", DEFAULT_ROOT_CONTAINER))
        inotify = bool(self._get_opt("dlna_inotify", True))
        log_level = str(self._get_opt("log_level", "info") or "info")
        extra_dirs = self._get_opt("dlna_extra_dirs", []) or []
        return {
            "port": port,
            "friendly_name": friendly_name,
            "interface": iface,
            "root_container": root_container,
            "inotify": inotify,
            "log_level": log_level,
            "extra_dirs": extra_dirs,
        }

    def _build_conf(self):
        cfg = self._settings()
        dirs = collect_media_dirs(
            self._load_shares(),
            extra_dirs=cfg["extra_dirs"],
            data_dir=self._data_dir,
        )
        server_uuid = load_or_create_uuid(os.path.join(self._db_dir, "uuid"))
        conf_text = render_config(
            port=cfg["port"],
            friendly_name=cfg["friendly_name"],
            interface=cfg["interface"],
            media_dirs=dirs,
            root_container=cfg["root_container"],
            inotify=cfg["inotify"],
            log_level=cfg["log_level"],
            db_dir=self._db_dir,
            log_dir=self._log_dir,
            empty_dir=self._empty_dir,
            server_uuid=server_uuid,
        )
        return cfg, dirs, conf_text

    def is_running(self) -> bool:
        proc = self._proc
        return proc is not None and proc.poll() is None

    def _stop_locked(self):
        proc = self._proc
        self._proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=2)
                except Exception:
                    pass
        if self._log_fh is not None:
            try:
                self._log_fh.close()
            except Exception:
                pass
            self._log_fh = None
        try:
            if os.path.exists(self._pid_path):
                os.remove(self._pid_path)
        except OSError:
            pass

    def _start_locked(self, rescan=False) -> bool:
        binary = self._binary()
        if not binary:
            self._last_error = "minidlnad ist nicht installiert (Add-on neu bauen)"
            print(f"[DLNA] FEHLER: {self._last_error}", flush=True)
            return False

        cfg, dirs, conf_text = self._build_conf()
        self._resolved_interface = cfg["interface"]

        for d in (self._db_dir, self._log_dir, os.path.dirname(self._pid_path),
                  os.path.dirname(self._conf_path), self._empty_dir):
            if d:
                os.makedirs(d, exist_ok=True)
        try:
            os.chmod(self._empty_dir, 0o555)
        except OSError:
            pass

        with open(self._conf_path, "w", encoding="utf-8") as f:
            f.write(conf_text)
        self._last_conf = conf_text

        self._stop_locked()

        cmd = [binary, "-f", self._conf_path, "-P", self._pid_path, "-S"]
        if rescan:
            cmd.append("-R")
            self._last_rescan = time.time()

        try:
            self._log_fh = open(self._log_file, "a", encoding="utf-8", errors="replace")
            self._proc = subprocess.Popen(cmd, stdout=self._log_fh, stderr=subprocess.STDOUT)
        except OSError as e:
            self._last_error = f"minidlnad konnte nicht gestartet werden: {e}"
            print(f"[DLNA] FEHLER: {self._last_error}", flush=True)
            if self._log_fh is not None:
                try:
                    self._log_fh.close()
                except Exception:
                    pass
                self._log_fh = None
            return False

        # Brief check to catch immediate startup failures (e.g. port already in use)
        time.sleep(0.25)
        if self._proc.poll() is not None:
            rc = self._proc.returncode
            tail = tail_log(self._log_file, 5)
            detail = tail[-1] if tail else f"Exit-Code {rc}"
            self._last_error = f"minidlnad beendet ({detail})"
            print(f"[DLNA] FEHLER: {self._last_error}", flush=True)
            self._stop_locked()
            return False

        self._last_error = None
        active_n = sum(1 for d in dirs if d["available"])
        mode = " (Rescan)" if rescan else ""
        print(f"[DLNA] laeuft{mode} auf Port {cfg['port']} als '{cfg['friendly_name']}' "
              f"(Interface: {cfg['interface'] or 'alle'}, {active_n} aktive Ordner)", flush=True)
        return True

    def start(self, rescan=False) -> bool:
        with self._lock:
            if not self.enabled():
                self._stop_locked()
                return False
            return self._start_locked(rescan=rescan)

    def stop(self):
        with self._lock:
            self._stop_locked()

    def reload(self, force=False) -> bool:
        """Regenerate minidlna.conf and restart minidlnad only when config changed or process died."""
        with self._lock:
            if not self.enabled():
                self._stop_locked()
                return False
            _, _, conf_text = self._build_conf()
            if not force and self.is_running() and conf_text == self._last_conf:
                return True
            return self._start_locked(rescan=False)

    def rescan(self) -> bool:
        """Restart minidlnad with -R to rebuild the media database."""
        with self._lock:
            if not self.enabled():
                return False
            return self._start_locked(rescan=True)

    def status(self, fetch_stats=True) -> dict:
        with self._lock:
            en = self.enabled()
            cfg = self._settings()
            dirs = collect_media_dirs(
                self._load_shares(),
                extra_dirs=cfg["extra_dirs"],
                data_dir=self._data_dir,
            )
            running = self.is_running()
            err = self._last_error
            if en and not running and not err:
                err = "minidlnad laeuft nicht"
            binary_found = bool(self._binary())
            port = cfg["port"]
            rescan_ts = self._last_rescan

        stats = fetch_status_html(port) if (running and fetch_stats) else {
            "audio": None, "video": None, "image": None, "clients": []
        }
        return {
            "enabled": en,
            "running": running,
            "binary_found": binary_found,
            "port": port,
            "friendly_name": cfg["friendly_name"],
            "interface": cfg["interface"] or "auto",
            "root_container": cfg["root_container"],
            "inotify": cfg["inotify"],
            "media_dirs": dirs,
            "active_dirs": [d for d in dirs if d["available"]],
            "stats": stats,
            "error": err,
            "last_rescan": rescan_ts,
        }


def main():
    """CLI helper used by run.sh in Samba-only mode (web_gui_enabled: false)."""
    import json
    import sys

    data_dir = os.environ.get("SIMPLE_NAS_DATA", "/data")
    options_file = os.path.join(data_dir, "options.json")
    shares_file = os.path.join(data_dir, "shares.json")
    try:
        opts = json.load(open(options_file, encoding="utf-8"))
    except Exception:
        opts = {}
    try:
        shares = json.load(open(shares_file, encoding="utf-8"))
    except Exception:
        shares = []

    if not opts.get("dlna_enabled", False):
        return 0

    mgr = MiniDLNAManager(
        load_shares=lambda: shares,
        get_opt=lambda k, d=None: opts.get(k, d),
        data_dir=data_dir,
    )
    cfg, dirs, conf_text = mgr._build_conf()
    for d in (DB_DIR, LOG_DIR, os.path.dirname(PID_PATH), os.path.dirname(CONF_PATH), EMPTY_DIR):
        if d:
            os.makedirs(d, exist_ok=True)
    with open(CONF_PATH, "w", encoding="utf-8") as f:
        f.write(conf_text)
    print(f"[DLNA] minidlna.conf written ({sum(1 for d in dirs if d['available'])} active dir(s), "
          f"port={cfg['port']}, name={cfg['friendly_name']}, iface={cfg['interface'] or 'all'})", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
