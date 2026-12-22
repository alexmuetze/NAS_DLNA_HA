#!/usr/bin/env python3
"""One-way OneDrive -> local disk backups using rclone (strictly read-only on OneDrive).

- Pulls the entire OneDrive (or a chosen subfolder) onto a local drive folder.
- Never writes, uploads, renames, or deletes anything on OneDrive: every rclone
  command reads from the OneDrive remote as source and writes only to the local
  destination directory.
- Supports two local modes:
  * "copy" (default): download new and updated files; never delete local files
    when something is deleted in OneDrive.
  * "sync": mirror OneDrive locally and move replaced/deleted local files into
    `<dest>/.versions/<timestamp>/` (purged locally after N days).
- Persists refreshed OAuth tokens written back by rclone into its config file,
  so scheduled backups keep running without manual re-authentication.
- Stored under `/data/remote_backup/onedrive_jobs.json` (0600), which is masked
  from the public share sandbox (sharesandbox.JAIL_MASK_DIRS) and mirrored into
  the reinstall-safe auto-backup.
"""

import collections
import copy
import datetime
import json
import os
import queue
import re
import secrets
import shutil
import subprocess
import threading
import time
import urllib.request

from flask import Blueprint, jsonify, request

import mountcheck
import remote_backup

bp = Blueprint("onedrive_backup", __name__)

MODES = ("copy", "sync")
SCHEDULE_TYPES = ("manual", "interval", "daily", "weekly")
DEFAULT_EXCLUDES = [".DS_Store", "Thumbs.db", "desktop.ini"]
DEFAULT_TRANSFERS = 4
MAX_TRANSFERS = 8
DEFAULT_CHECKERS = 8
DEFAULT_TPSLIMIT = 10
VERSIONS_DIR = ".versions"
TS_FMT = "%Y%m%d_%H%M%S"
START_DELAY = 130  # let USB mounts settle after startup

_cfg = {"data_dir": "/data", "safe": None, "on_change": None}
_lock = threading.RLock()
_state = {}
_procs = {}
_queue = queue.Queue()
_threads = {}

_NO_CTRL = re.compile(r"[\x00-\x1f\x7f]")
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_CONF_KEY_RE = re.compile(r"^[a-z0-9_]{1,64}$")
_EXPLAIN = (
    (re.compile(r"invalid_grant|token expired|couldn't fetch token|unauthorized|401", re.I),
     "OneDrive-Anmeldung abgelaufen oder ungültig – bitte das rclone-Token neu erstellen und hier einfügen."),
    (re.compile(r"unable to get drive_id|drive_id", re.I),
     "OneDrive-Laufwerk (drive_id) fehlt – bitte die komplette Ausgabe von 'rclone config show' einfügen."),
    (re.compile(r"activityLimitReached|429|Too Many Requests", re.I),
     "Microsoft drosselt gerade die Anfragen (Rate Limit) – beim nächsten Lauf wird automatisch fortgesetzt."),
    (re.compile(r"no such host|name resolution|dial tcp", re.I),
     "OneDrive nicht erreichbar – Internetverbindung oder DNS prüfen."),
    (re.compile(r"no space left on device", re.I),
     "Kein freier Speicherplatz mehr auf der Ziel-Festplatte."),
)


class JobError(ValueError):
    """Invalid job configuration (shown to admin)."""


class RunError(RuntimeError):
    """Backup or test run failed (shown to admin)."""


class _Cancelled(Exception):
    pass


def init(data_dir, safe, on_change=None):
    _cfg.update(data_dir=data_dir, safe=safe, on_change=on_change)


def start():
    _ensure_worker()
    if "sched" not in _threads:
        t = threading.Thread(target=_scheduler, daemon=True, name="onedrive-backup-sched")
        _threads["sched"] = t
        t.start()


# ─────────────────────────── storage ────────────────────────────

def _dir(*parts):
    return os.path.join(_cfg["data_dir"], "remote_backup", *parts)


def _jobs_file():
    return _dir("onedrive_jobs.json")


def _write_private(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        try:
            os.fsync(f.fileno())
        except OSError:
            pass


def _read_jobs_file(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, list) else None


def load_jobs():
    path = _jobs_file()
    data = _read_jobs_file(path)
    if data is not None:
        return data
    if not os.path.exists(path):
        return []
    with _lock:
        data = _read_jobs_file(path)
        if data is not None:
            return data
        if os.path.exists(path):
            keep = f"{path}.corrupt-{time.strftime('%Y%m%d_%H%M%S')}"
            try:
                os.replace(path, keep)
                print(f"[ONEDRIVE-BACKUP] onedrive_jobs.json beschaedigt - gesichert als {os.path.basename(keep)}", flush=True)
            except OSError:
                return []
        data = _read_jobs_file(path + ".bak")
        if data is not None:
            try:
                _write_private(path, json.dumps(data, indent=2))
            except OSError:
                pass
            return data
        return []


def save_jobs(jobs):
    with _lock:
        try:
            os.makedirs(_dir(), mode=0o700, exist_ok=True)
        except OSError:
            pass
        cur = _jobs_file()
        try:
            if _read_jobs_file(cur) is not None:
                with open(cur, encoding="utf-8") as f:
                    _write_private(cur + ".bak", f.read())
        except OSError:
            pass
        tmp = cur + ".tmp"
        _write_private(tmp, json.dumps(jobs, indent=2))
        os.replace(tmp, cur)
    cb = _cfg.get("on_change")
    if cb:
        try:
            cb()
        except Exception as e:
            print(f"[ONEDRIVE-BACKUP] Einstellungs-Sicherung fehlgeschlagen: {e}", flush=True)


def get_job(jid):
    return next((j for j in load_jobs() if j.get("id") == jid), None)


def _update_job(jid, **fields):
    with _lock:
        jobs = load_jobs()
        for j in jobs:
            if j.get("id") == jid:
                j.update(fields)
                save_jobs(jobs)
                return j
    return None


# ─────────────────────────── rclone config parsing & token refresh ─────────────────────────

def _text(value, label, maxlen=500, required=False, multiline=False, strip=True):
    s = "" if value is None else str(value)
    if multiline:
        s = s.replace("\r\n", "\n").replace("\r", "\n").strip()
        if re.search(r"[\x00-\x09\x0b-\x1f\x7f]", s):
            raise JobError(f"{label}: ungültige Zeichen")
    else:
        if strip:
            s = s.strip()
        if _NO_CTRL.search(s):
            raise JobError(f"{label}: ungültige Zeichen")
    if len(s) > maxlen:
        raise JobError(f"{label}: zu lang")
    if required and not s:
        raise JobError(f"{label} fehlt")
    return s


def _int(value, label, lo, hi, default):
    if value in (None, ""):
        return default
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise JobError(f"{label}: keine Zahl")
    if not lo <= n <= hi:
        raise JobError(f"{label}: erlaubt sind {lo} bis {hi}")
    return n


def parse_onedrive_conf(text):
    """Parse either a pasted rclone.conf section or a raw OAuth JSON token from `rclone authorize "onedrive"`.

    Returns a list of (key, value) pairs guaranteed to have `type = onedrive`.
    """
    raw = _text(text, "OneDrive-Konfiguration", 30000, required=True, multiline=True)

    # Convenience: user pasted the raw JSON output of `rclone authorize "onedrive"`
    if raw.startswith("{") and raw.endswith("}"):
        try:
            tok = json.loads(raw)
        except ValueError as e:
            raise JobError(f"OneDrive-Token: ungültiges JSON ({e})")
        if not isinstance(tok, dict) or "access_token" not in tok:
            raise JobError("OneDrive-Token: 'access_token' fehlt im JSON")
        return [("type", "onedrive"), ("token", json.dumps(tok, separators=(",", ":")))]

    opts = []
    header = False
    for line in raw.split("\n"):
        s = line.strip()
        if not s or s.startswith(("#", ";")):
            continue
        if s.startswith("["):
            if header or opts:
                raise JobError("OneDrive-Konfiguration: bitte nur einen [onedrive]-Abschnitt einfügen")
            header = True
            continue
        if "=" not in s:
            raise JobError(f"OneDrive-Konfiguration: Zeile ohne '=': {s[:40]}")
        k, v = s.split("=", 1)
        k, v = k.strip(), v.strip()
        if not _CONF_KEY_RE.match(k):
            raise JobError(f"OneDrive-Konfiguration: ungültiger Schlüssel '{k[:40]}'")
        opts.append((k, v))

    types = [v.lower() for k, v in opts if k == "type"]
    if not types:
        raise JobError("OneDrive-Konfiguration: 'type = onedrive' fehlt")
    if types[0] != "onedrive":
        raise JobError(f"OneDrive-Konfiguration: erwartet 'type = onedrive', gefunden '{types[0]}'")
    if not any(k == "token" and v for k, v in opts):
        raise JobError("OneDrive-Konfiguration: 'token = ...' fehlt")
    return opts


def format_rclone_conf(section_name, opts):
    lines = [f"[{section_name}]"]
    lines.extend(f"{k} = {v}" for k, v in opts)
    lines.append("")
    return "\n".join(lines)


def _fetch_drive_info(token_json_str):
    """Best-effort lookup of drive_id and drive_type from Microsoft Graph when user pasted only a raw token."""
    try:
        tok = json.loads(token_json_str)
        access_token = tok.get("access_token")
        if not access_token:
            return None, None
        req = urllib.request.Request(
            "https://graph.microsoft.com/v1.0/me/drive?$select=id,driveType",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            info = json.loads(resp.read().decode("utf-8", errors="replace"))
        did = str(info.get("id") or "").strip()
        dtype = str(info.get("driveType") or "").strip()
        if did:
            return did, (dtype or "personal")
    except Exception:
        pass
    return None, None


def _ensure_drive_id(opts):
    """If drive_id is missing (raw token paste), try to resolve it via Microsoft Graph."""
    keys = {k for k, _ in opts}
    if "drive_id" in keys:
        return opts, False
    tok = next((v for k, v in opts if k == "token"), "")
    if not tok:
        return opts, False
    did, dtype = _fetch_drive_info(tok)
    if not did:
        return opts, False
    out = list(opts)
    out.append(("drive_id", did))
    if "drive_type" not in keys and dtype:
        out.append(("drive_type", dtype))
    return out, True


def _extract_updated_conf(conf_path, section_name):
    """Read back rclone.conf after an rclone run so refreshed OAuth tokens are preserved."""
    try:
        with open(conf_path, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return None
    opts = []
    in_sec = False
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith(("#", ";")):
            continue
        if s.startswith("[") and s.endswith("]"):
            in_sec = (s[1:-1].strip() == section_name)
            continue
        if in_sec and "=" in s:
            k, v = s.split("=", 1)
            k, v = k.strip(), v.strip()
            if _CONF_KEY_RE.match(k):
                opts.append((k, v))
    if any(k == "type" and v.lower() == "onedrive" for k, v in opts) and any(k == "token" for k, _ in opts):
        return format_rclone_conf("onedrive", opts)
    return None


def _sync_refreshed_conf(jid, conf_path, section_name):
    """Persist any refreshed OAuth token/drive_id back into onedrive_jobs.json."""
    if not jid or str(jid).startswith("probe"):
        return
    updated = _extract_updated_conf(conf_path, section_name)
    if not updated:
        return
    with _lock:
        jobs = load_jobs()
        for j in jobs:
            if j.get("id") == jid and j.get("rclone_conf") != updated:
                j["rclone_conf"] = updated
                save_jobs(jobs)
                return


# ─────────────────────────── validation ─────────────────────────

def _remote_path(value):
    s = _text(value, "OneDrive-Ordner", 400)
    s = s.replace("\\", "/").strip("/")
    if any(part == ".." for part in s.split("/")):
        raise JobError("OneDrive-Ordner: '..' ist nicht erlaubt")
    return s


def normalize(body, existing=None):
    if not isinstance(body, dict):
        raise JobError("Ungültige Anfrage")
    ex = existing or {}
    name = _text(body.get("name"), "Name", 64, required=True)

    raw_conf = _text(body.get("rclone_conf"), "OneDrive-Konfiguration", 30000, multiline=True)
    if not raw_conf and ex.get("rclone_conf"):
        raw_conf = ex["rclone_conf"]
    opts = parse_onedrive_conf(raw_conf)
    norm_conf = format_rclone_conf("onedrive", opts)

    remote_path = _remote_path(body.get("remote_path", ex.get("remote_path", "")))

    dest_raw = _text(body.get("dest_path", ex.get("dest_path", "")), "Zielordner auf Festplatte", 1000, required=True)
    dest_path = _cfg["safe"](dest_raw) if _cfg.get("safe") else dest_raw.rstrip("/")

    mode = str(body.get("mode") or ex.get("mode") or "copy").strip().lower()
    if mode not in MODES:
        raise JobError("Modus: erlaubt sind 'copy' oder 'sync'")

    keep_days = _int(body.get("keep_versions_days", ex.get("keep_versions_days")),
                     "Versionen behalten (Tage)", 0, 36500, 30)

    raw_ex = body.get("excludes", ex.get("excludes", DEFAULT_EXCLUDES))
    if isinstance(raw_ex, str):
        raw_ex = raw_ex.split("\n")
    if not isinstance(raw_ex, list):
        raise JobError("Ausschlüsse: ungültig")
    excludes = []
    for e in raw_ex:
        e = _text(e, "Ausschluss", 200)
        if e and e not in excludes:
            excludes.append(e)
    if len(excludes) > 100:
        raise JobError("Höchstens 100 Ausschlüsse")

    sch = body.get("schedule") or ex.get("schedule") or {}
    if not isinstance(sch, dict):
        sch = {}
    stype = str(sch.get("type") or "daily")
    if stype not in SCHEDULE_TYPES:
        raise JobError("Unbekannter Zeitplan")
    stime = str(sch.get("time") or "03:30")
    if not _TIME_RE.match(stime):
        raise JobError("Uhrzeit bitte als HH:MM")
    schedule = {
        "type": stype,
        "time": stime,
        "weekday": _int(sch.get("weekday"), "Wochentag", 0, 6, 6),
        "interval_hours": _int(sch.get("interval_hours"), "Intervall (Stunden)", 1, 168, 6),
    }

    try:
        bw = float(body.get("bwlimit_mbit", ex.get("bwlimit_mbit", 0)) or 0)
    except (TypeError, ValueError):
        raise JobError("Download-Limit: keine Zahl")
    if not 0 <= bw <= 100000:
        raise JobError("Download-Limit: 0 bis 100000 Mbit/s")

    transfers = _int(body.get("transfers", ex.get("transfers")), "Parallele Downloads",
                     1, MAX_TRANSFERS, DEFAULT_TRANSFERS)

    job = {k: v for k, v in ex.items() if k in ("id", "initialized", "last", "last_backup", "last_slot", "running_since")}
    job.update(
        name=name,
        rclone_conf=norm_conf,
        remote_path=remote_path,
        dest_path=dest_path,
        mode=mode,
        keep_versions_days=keep_days,
        excludes=excludes,
        schedule=schedule,
        bwlimit_mbit=bw,
        transfers=transfers,
        notify=bool(body.get("notify", ex.get("notify", True))),
    )
    if not ex or schedule != ex.get("schedule"):
        slot = last_slot(schedule, datetime.datetime.now())
        job["last_slot"] = slot.isoformat(timespec="minutes") if slot else ""
    return job


def public(job):
    j = copy.deepcopy(job)
    j["has_rclone_conf"] = bool(j.get("rclone_conf"))
    j["rclone_conf"] = ""
    st = dict(_state.get(j.get("id")) or {})
    j["state"] = {k: v for k, v in st.items() if k != "cancel"} or None
    nxt = next_slot(j.get("schedule") or {}, datetime.datetime.now())
    j["next_run"] = nxt.isoformat(timespec="minutes") if nxt else ""
    return j


# ─────────────────────────── schedule ───────────────────────────

def last_slot(schedule, now):
    stype = (schedule or {}).get("type")
    if stype == "interval":
        hours = max(1, min(168, int((schedule or {}).get("interval_hours") or 6)))
        epoch_h = int(now.timestamp() // 3600)
        slot_h = (epoch_h // hours) * hours
        return datetime.datetime.fromtimestamp(slot_h * 3600)
    if stype not in ("daily", "weekly"):
        return None
    hh, mm = (int(x) for x in str((schedule or {}).get("time") or "03:30").split(":"))
    cand = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if stype == "daily":
        if cand > now:
            cand -= datetime.timedelta(days=1)
    else:
        cand -= datetime.timedelta(days=(cand.weekday() - int((schedule or {}).get("weekday") or 0)) % 7)
        if cand > now:
            cand -= datetime.timedelta(days=7)
    return cand


def next_slot(schedule, now):
    slot = last_slot(schedule, now)
    if slot is None:
        return None
    stype = (schedule or {}).get("type")
    if stype == "interval":
        hours = max(1, min(168, int((schedule or {}).get("interval_hours") or 6)))
        return slot + datetime.timedelta(hours=hours)
    return slot + datetime.timedelta(days=1 if stype == "daily" else 7)


def _tick(now):
    due = []
    with _lock:
        jobs = load_jobs()
        changed = False
        for j in jobs:
            slot = last_slot(j.get("schedule") or {}, now)
            if slot is None:
                continue
            s = slot.isoformat(timespec="minutes")
            if (j.get("last_slot") or "") < s:
                j["last_slot"] = s
                changed = True
                due.append(j)
        if changed:
            save_jobs(jobs)
    for j in due:
        try:
            enqueue(j["id"])
            print(f"[ONEDRIVE-BACKUP] Zeitplan: '{j.get('name')}' eingereiht", flush=True)
        except RunError as e:
            print(f"[ONEDRIVE-BACKUP] Zeitplan: '{j.get('name')}' uebersprungen: {e}", flush=True)
    return [j["id"] for j in due]


def _resume_interrupted():
    resumed = []
    for j in load_jobs():
        if not j.get("running_since"):
            continue
        try:
            enqueue(j["id"], {"resumed": True})
            resumed.append(j["id"])
            print(f"[ONEDRIVE-BACKUP] '{j.get('name')}' wurde unterbrochen - wird fortgesetzt", flush=True)
        except RunError:
            pass
    return resumed


def _scheduler():
    time.sleep(START_DELAY)
    try:
        _resume_interrupted()
    except Exception as e:
        print(f"[ONEDRIVE-BACKUP] Fortsetzen fehlgeschlagen: {e}", flush=True)
    while True:
        try:
            _tick(datetime.datetime.now())
        except Exception as e:
            print(f"[ONEDRIVE-BACKUP] Zeitplan-Fehler: {e}", flush=True)
        time.sleep(30)


# ─────────────────────────── rclone pull commands (STRICTLY READ-ONLY ON ONEDRIVE) ─────────────────────────

def _section_name(jid):
    return f"od_{jid}"


def _source_spec(job):
    sec = _section_name(job["id"])
    rp = (job.get("remote_path") or "").strip("/")
    return f"{sec}:{rp}"


def _kib(job):
    return int(float(job.get("bwlimit_mbit") or 0) * 1_000_000 / 8 / 1024)


def build_pull_cmd(job, ts):
    """Build a strictly ONE-WAY rclone download command: OneDrive (source) -> local disk (destination).

    Nothing is ever uploaded, modified, or deleted on OneDrive.
    """
    src = _source_spec(job)
    dst = job["dest_path"]
    mode = job.get("mode") or "copy"
    transfers = max(1, min(MAX_TRANSFERS, int(job.get("transfers") or DEFAULT_TRANSFERS)))

    if mode == "sync":
        cmd = [
            "rclone", "sync", src, dst,
            "--backup-dir", os.path.join(dst, VERSIONS_DIR, ts),
            "--exclude", f"/{VERSIONS_DIR}/**",
        ]
    else:
        cmd = ["rclone", "copy", src, dst]

    for e in (job.get("excludes") or []):
        cmd += ["--exclude", e]

    cmd += [
        "--use-json-log",
        "--log-level", "NOTICE",
        "--stats", "5s",
        "--stats-log-level", "NOTICE",
        "--transfers", str(transfers),
        "--checkers", str(DEFAULT_CHECKERS),
        "--tpslimit", str(DEFAULT_TPSLIMIT),
        "--retries", "5",
        "--low-level-retries", "10",
    ]
    if _kib(job):
        cmd += ["--bwlimit", f"{_kib(job)}K"]
    return cmd


def _prepare(job):
    sec = _section_name(job["id"])
    opts = parse_onedrive_conf(job["rclone_conf"])
    opts, resolved = _ensure_drive_id(opts)
    conf_path = _dir("run", f"od_{job['id']}.conf")
    _write_private(conf_path, format_rclone_conf(sec, opts))
    if resolved and not str(job["id"]).startswith("probe"):
        _update_job(job["id"], rclone_conf=format_rclone_conf("onedrive", opts))
    env = dict(os.environ)
    env["RCLONE_CONFIG"] = conf_path
    env["GOMAXPROCS"] = str(remote_backup.BACKUP_CPU_CORES)
    return env, conf_path, sec


def _cleanup_run_file(conf_path):
    try:
        os.remove(conf_path)
    except OSError:
        pass


def _explain(text):
    for rx, hint in _EXPLAIN:
        if rx.search(text or ""):
            return hint
    return ""


def _tail(text, n=4):
    lines = [l.strip() for l in (text or "").splitlines() if l.strip()]
    detail = " | ".join(lines[-n:])[:500]
    hint = _explain(text)
    return f"{hint} (Details: {detail})" if hint and detail else (hint or detail)


def _dest_problem(dest_path):
    """Refuse writing when destination lies under a configured USB mountpoint that is not mounted."""
    known = mountcheck.known_mountpoints(_cfg["data_dir"])
    mp = mountcheck.under_missing_mount(dest_path, known)
    if mp:
        return (f"Zielordner {dest_path} liegt auf {mp}, das Laufwerk ist nicht eingebunden – "
                "nichts heruntergeladen, damit die Systemplatte nicht volläuft")
    return None


def prune_local_versions(dest_path, keep_days, log=None):
    """Purge aged local `.versions/<timestamp>` directories ONLY on the local disk."""
    if not keep_days or int(keep_days) <= 0:
        return 0
    vroot = os.path.join(dest_path, VERSIONS_DIR)
    if not os.path.isdir(vroot):
        return 0
    cutoff = datetime.datetime.now() - datetime.timedelta(days=int(keep_days))
    removed = 0
    try:
        entries = sorted(os.listdir(vroot))
    except OSError:
        return 0
    for name in entries:
        full = os.path.join(vroot, name)
        if not os.path.isdir(full) or os.path.islink(full):
            continue
        try:
            stamp = datetime.datetime.strptime(name, TS_FMT)
        except ValueError:
            continue
        if stamp < cutoff:
            try:
                shutil.rmtree(full)
                removed += 1
                if log:
                    log.write(f"Alte lokale Version gelöscht: {VERSIONS_DIR}/{name}")
            except OSError as e:
                if log:
                    log.write(f"Fehler beim Löschen von {VERSIONS_DIR}/{name}: {e}")
    return removed


# ─────────────────────────── execution ──────────────────────────

class _Log:
    MAX = 2 * 1024 * 1024

    def __init__(self, path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.f = open(path, "w", encoding="utf-8")
        self.size = 0
        self.cut = False
        self.tail = collections.deque(maxlen=8)

    def write(self, text):
        text = str(text).rstrip()
        if not text:
            return
        self.tail.append(text)
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}\n"
        if self.size < self.MAX:
            self.f.write(line)
            self.f.flush()
            self.size += len(line)
        elif not self.cut:
            self.cut = True
            self.f.write("... Protokoll gekürzt\n")
            self.f.flush()

    def last(self):
        return _tail("\n".join(self.tail), 3)

    def close(self):
        try:
            self.f.close()
        except OSError:
            pass


def _set(jid, **fields):
    st = _state.get(jid)
    if st is not None:
        st.update(fields)


def _check_cancel(jid):
    if (_state.get(jid) or {}).get("cancel"):
        raise _Cancelled()


def _on_rclone(jid, msg):
    stats = msg.get("stats")
    if isinstance(stats, dict):
        total = stats.get("totalBytes") or 0
        done = stats.get("bytes") or 0
        _set(jid,
             bytes_done=done,
             bytes_total=total,
             eta=stats.get("eta"),
             speed=stats.get("speed"),
             percent=(done / total) if total else None,
             transferred=done,
             transfers_done=stats.get("transfers") or 0)
        return None
    level = msg.get("level", "")
    text = msg.get("msg", "")
    obj = msg.get("object")
    prefix = "Fehler: " if level == "error" else ""
    return f"{prefix}{obj + ': ' if obj else ''}{text}"


def _run_proc(jid, cmd, env, log):
    _check_cancel(jid)
    kwargs = {}
    if os.name != "nt":
        kwargs["preexec_fn"] = remote_backup._background_priority
    proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, errors="replace", bufsize=1, **kwargs)
    _procs[jid] = proc
    try:
        for line in proc.stdout:
            line = line.rstrip("\n")
            if not line.strip():
                continue
            if line.startswith("{"):
                try:
                    msg = json.loads(line)
                except ValueError:
                    msg = None
                if isinstance(msg, dict):
                    out = _on_rclone(jid, msg)
                    if out:
                        log.write(out)
                    continue
            log.write(line)
        return proc.wait()
    finally:
        _procs.pop(jid, None)


def _quiet(cmd, env, timeout=90):
    kwargs = {}
    if os.name != "nt":
        kwargs["preexec_fn"] = remote_backup._background_priority
    return subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=timeout, **kwargs)


def test_connection(job):
    """Read-only connection check against OneDrive + local target mount check."""
    if not shutil.which("rclone"):
        raise RunError("rclone ist im Add-on nicht installiert")
    dp = _dest_problem(job["dest_path"])
    if dp:
        raise RunError(dp)
    env, conf_path, sec = _prepare(job)
    try:
        src = _source_spec(job)
        r = _quiet(["rclone", "lsf", "--max-depth", "1", src], env, 90)
        _sync_refreshed_conf(job["id"], conf_path, sec)
        if r.returncode != 0:
            raise RunError("OneDrive nicht erreichbar: " + _tail(r.stderr or r.stdout))
        items = [line for line in (r.stdout or "").splitlines() if line.strip()]
        return f"Verbindung ok (nur lesend) – {len(items)} Einträge auf oberster Ebene in OneDrive gefunden"
    except subprocess.TimeoutExpired:
        raise RunError("Zeitüberschreitung beim Verbinden mit OneDrive")
    finally:
        _cleanup_run_file(conf_path)


def _do_backup(job, log):
    if not shutil.which("rclone"):
        raise RunError("rclone ist im Add-on nicht installiert")
    jid = job["id"]
    dp = _dest_problem(job["dest_path"])
    if dp:
        raise RunError("Abgebrochen: " + dp)

    os.makedirs(job["dest_path"], exist_ok=True)
    env, conf_path, sec = _prepare(job)
    try:
        # Safety check for sync mode: if OneDrive reports completely empty on an already-initialized job,
        # abort rather than moving every local file into .versions/.
        if job.get("mode") == "sync" and job.get("initialized"):
            _set(jid, phase="check_remote")
            probe = _quiet(["rclone", "lsf", "--max-depth", "1", _source_spec(job)], env, 90)
            _sync_refreshed_conf(jid, conf_path, sec)
            if probe.returncode != 0:
                raise RunError("OneDrive-Prüfung fehlgeschlagen: " + _tail(probe.stderr or probe.stdout))
            if not (probe.stdout or "").strip():
                raise RunError("Sicherheitsabbruch: OneDrive meldet 0 Einträge – lokale Kopie bleibt unverändert")

        ts = datetime.datetime.now().strftime(TS_FMT)
        cmd = build_pull_cmd(job, ts)
        _set(jid, phase="download", phase_arg=job["dest_path"], percent=None, bytes_done=None, bytes_total=None)
        log.write(f"Starte Einweg-Download ({job.get('mode', 'copy')}): OneDrive:{job.get('remote_path') or '/'} -> {job['dest_path']}")
        rc = _run_proc(jid, cmd, env, log)
        _sync_refreshed_conf(jid, conf_path, sec)
        _check_cancel(jid)
        if rc != 0:
            raise RunError(f"OneDrive-Download fehlgeschlagen (Exit {rc}): {log.last()}")

        st = _state.get(jid) or {}
        moved = st.get("transferred") or 0
        files_n = st.get("transfers_done") or 0

        if job.get("mode") == "sync" and job.get("keep_versions_days"):
            _set(jid, phase="prune_versions", phase_arg="", percent=None)
            prune_local_versions(job["dest_path"], job["keep_versions_days"], log)

        return f"{remote_backup._fmt_bytes(moved)} heruntergeladen ({files_n} Dateien)"
    finally:
        _cleanup_run_file(conf_path)


def _notify(job, status, message):
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token or not job.get("notify"):
        return
    nid = f"simplenas_onedrive_{job['id']}"
    if status == "error":
        service, data = "create", {
            "notification_id": nid,
            "title": f"Simple NAS: OneDrive-Backup '{job['name']}' fehlgeschlagen",
            "message": message[:1000],
        }
    elif status == "ok":
        service, data = "dismiss", {"notification_id": nid}
    else:
        return
    req = urllib.request.Request(
        f"http://supervisor/core/api/services/persistent_notification/{service}",
        data=json.dumps(data).encode(),
        method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    try:
        urllib.request.urlopen(req, timeout=10).close()
    except Exception as e:
        print(f"[ONEDRIVE-BACKUP] Benachrichtigung fehlgeschlagen: {e}", flush=True)


def _execute(jid, params):
    with _lock:
        st = _state.get(jid)
        if st and st.get("cancel"):
            _state.pop(jid, None)
            return
        job = get_job(jid)
        if not job:
            _state.pop(jid, None)
            return
        started = time.time()
        _state[jid] = {"running": True, "queued": False, "phase": "start",
                       "started": started, "cancel": False}

    log = _Log(_dir("logs", f"od_{jid}.log"))
    log.write(f"OneDrive-Backup gestartet (nur lesend von OneDrive -> {job['dest_path']})")
    if params.get("resumed"):
        log.write("Fortsetzung nach einem Neustart - bereits heruntergeladene Dateien werden übersprungen")
    _update_job(jid, running_since=datetime.datetime.now().isoformat(timespec="seconds"))
    print(f"[ONEDRIVE-BACKUP] '{job['name']}' gestartet -> {job['dest_path']}", flush=True)

    status, message = "ok", ""
    try:
        message = _do_backup(job, log)
    except _Cancelled:
        status, message = "cancelled", "Abgebrochen"
    except subprocess.TimeoutExpired:
        status, message = "error", "Zeitüberschreitung beim Zugriff auf OneDrive"
    except Exception as e:
        status, message = "error", str(e) or e.__class__.__name__
    finally:
        log.write(f"Ende: {status} - {message}")
        log.close()
        with _lock:
            _state.pop(jid, None)

    rec = {
        "at": datetime.datetime.now().isoformat(timespec="seconds"),
        "status": status,
        "message": message[:1000],
        "duration": int(time.time() - started),
    }
    fields = {"last": rec, "last_backup": rec, "running_since": ""}
    if status == "ok":
        fields["initialized"] = True
    _update_job(jid, **fields)
    print(f"[ONEDRIVE-BACKUP] '{job['name']}': {status} - {message}", flush=True)
    _notify(job, status, message)


def _worker():
    while True:
        jid, params = _queue.get()
        try:
            _execute(jid, params)
        except Exception as e:
            print(f"[ONEDRIVE-BACKUP] Worker-Fehler: {e}", flush=True)
            with _lock:
                _state.pop(jid, None)


def _ensure_worker():
    if "worker" not in _threads:
        t = threading.Thread(target=_worker, daemon=True, name="onedrive-backup-worker")
        _threads["worker"] = t
        t.start()


def enqueue(jid, params=None):
    with _lock:
        st = _state.get(jid)
        if st:
            raise RunError("Läuft bereits" if st.get("running") else "Wartet bereits")
        _state[jid] = {"queued": True, "running": False, "phase": "queued"}
    _ensure_worker()
    _queue.put((jid, params or {}))


def cancel(jid):
    with _lock:
        st = _state.get(jid)
        if not st:
            return False
        st["cancel"] = True
        proc = _procs.get(jid)
    if proc and proc.poll() is None:
        proc.terminate()

        def _kill():
            if proc.poll() is None:
                proc.kill()
        threading.Timer(20, _kill).start()
    return True


# ─────────────────────────── API ────────────────────────────────

def _err(msg, code=400):
    return jsonify({"error": msg}), code


def _body():
    return request.get_json(force=True, silent=True) or {}


@bp.route("", methods=["GET"])
def api_list():
    t = remote_backup.tools()
    return jsonify({"rclone": t.get("rclone"), "jobs": [public(j) for j in load_jobs()]})


@bp.route("", methods=["POST"])
def api_create():
    try:
        job = normalize(_body())
    except JobError as e:
        return _err(str(e))
    with _lock:
        jobs = load_jobs()
        ids = {j.get("id") for j in jobs}
        jid = secrets.token_hex(4)
        while jid in ids:
            jid = secrets.token_hex(4)
        job = {"id": jid, "initialized": False, **job}
        jobs.append(job)
        save_jobs(jobs)
    print(f"[ONEDRIVE-BACKUP] Job '{job['name']}' angelegt (OneDrive -> {job['dest_path']})", flush=True)
    return jsonify(public(job)), 201


@bp.route("/<jid>", methods=["PUT"])
def api_update(jid):
    with _lock:
        jobs = load_jobs()
        idx = next((i for i, j in enumerate(jobs) if j.get("id") == jid), None)
        if idx is None:
            return _err("Nicht gefunden", 404)
        try:
            job = normalize(_body(), jobs[idx])
        except JobError as e:
            return _err(str(e))
        job["id"] = jid
        jobs[idx] = job
        save_jobs(jobs)
    return jsonify(public(job))


@bp.route("/<jid>", methods=["DELETE"])
def api_delete(jid):
    if jid in _state:
        return _err("Job läuft gerade - erst abbrechen", 409)
    with _lock:
        jobs = load_jobs()
        rest = [j for j in jobs if j.get("id") != jid]
        if len(rest) == len(jobs):
            return _err("Nicht gefunden", 404)
        save_jobs(rest)
    try:
        os.remove(_dir("logs", f"od_{jid}.log"))
    except OSError:
        pass
    return jsonify({"ok": True})


@bp.route("/test", methods=["POST"])
def api_test():
    body = _body()
    existing = get_job(str(body.get("id") or "")) if body.get("id") else None
    try:
        job = normalize(body, existing)
    except JobError as e:
        return _err(str(e))
    job["id"] = "probe" + secrets.token_hex(3)
    try:
        return jsonify({"ok": True, "message": test_connection(job)})
    except (RunError, OSError) as e:
        return _err(str(e))


@bp.route("/<jid>/run", methods=["POST"])
def api_run(jid):
    if not get_job(jid):
        return _err("Nicht gefunden", 404)
    try:
        enqueue(jid)
    except RunError as e:
        return _err(str(e), 409)
    return jsonify({"ok": True, "message": "OneDrive-Backup gestartet"})


@bp.route("/<jid>/cancel", methods=["POST"])
def api_cancel(jid):
    if not cancel(jid):
        return _err("Läuft nicht", 409)
    return jsonify({"ok": True})


@bp.route("/<jid>/log", methods=["GET"])
def api_log(jid):
    if not get_job(jid):
        return _err("Nicht gefunden", 404)
    try:
        with open(_dir("logs", f"od_{jid}.log"), encoding="utf-8", errors="replace") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 200_000))
            text = f.read()
    except OSError:
        text = ""
    return jsonify({"text": text})
