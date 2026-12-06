"""System: health checks (Sonarr's System > Status), backups with restore, and the update check."""
import io
import json
import os
import re
import shutil
import sqlite3
import time
import urllib.request
import zipfile
from pathlib import Path

import config
import core

BACKUP_DIR = config.CONFIG_DIR / "backups"
NAME_RE = re.compile(r"^bookarr_backup_\d{8}_\d{6}(_[a-z]+)?\.zip$")
REPO = "irish199/bookarr"


# ---------------------------------------------------------------- backups

def backups():
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    out = []
    for f in sorted(BACKUP_DIR.glob("bookarr_backup_*.zip"), reverse=True):
        st = f.stat()
        out.append({"name": f.name, "size": st.st_size, "at": st.st_mtime})
    return out


def create_backup(db, reason="scheduled"):
    """Zip config.json plus a consistent copy of the database (SQLite backup API, safe while running)."""
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    name = f"bookarr_backup_{time.strftime('%Y%m%d_%H%M%S')}_{re.sub(r'[^a-z]', '', reason)[:12]}.zip"
    tmp_db = BACKUP_DIR / ".backup.db"
    dst = sqlite3.connect(tmp_db)
    try:
        db.backup(dst)
    finally:
        dst.close()
    path = BACKUP_DIR / name
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(config.CONFIG_FILE, "config.json")
        z.write(tmp_db, "bookarr.db")
        z.writestr("backup.json", json.dumps({"created": time.time(), "reason": reason, "app": "bookarr"}))
    tmp_db.unlink(missing_ok=True)
    os.chmod(path, 0o600)                         # contains secrets
    prune()
    return name


def prune():
    keep = max(1, int(config.get("backup.keep") or 7))
    files = sorted(BACKUP_DIR.glob("bookarr_backup_*.zip"), key=lambda f: f.stat().st_mtime, reverse=True)
    for f in files[keep:]:
        f.unlink(missing_ok=True)


def backup_path(name):
    if not NAME_RE.match(name or ""):
        raise ValueError("bad backup name")
    p = BACKUP_DIR / name
    if not p.is_file():
        raise FileNotFoundError(name)
    return p


def validate_backup(data):
    """Returns the (config bytes, db bytes) from an uploaded backup, or raises ValueError."""
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise ValueError("that isn't a Bookarr backup (not a zip file)") from None
    names = set(z.namelist())
    if not {"config.json", "bookarr.db"} <= names:
        raise ValueError("that isn't a Bookarr backup (config.json or bookarr.db missing)")
    for n in names:
        if n not in ("config.json", "bookarr.db", "backup.json"):
            raise ValueError(f"unexpected file in backup: {n[:60]}")
        if z.getinfo(n).file_size > 500 * 1024 * 1024:
            raise ValueError("backup file is too large")
    cfg, dbb = z.read("config.json"), z.read("bookarr.db")
    try:
        if not isinstance(json.loads(cfg), dict):
            raise ValueError
    except ValueError:
        raise ValueError("the backup's config.json is damaged") from None
    if not dbb.startswith(b"SQLite format 3\x00"):
        raise ValueError("the backup's database is damaged")
    return cfg, dbb


def stage_restore(data):
    """Check the upload and stage it; it's swapped in on the next start (so the open database isn't touched)."""
    cfg, dbb = validate_backup(data)
    stage = config.CONFIG_DIR / "restore"
    stage.mkdir(exist_ok=True)
    (stage / "config.json").write_bytes(cfg)
    (stage / "bookarr.db").write_bytes(dbb)
    for f in stage.iterdir():
        os.chmod(f, 0o600)


def apply_staged_restore():
    """Run at startup, before the database is opened."""
    stage = config.CONFIG_DIR / "restore"
    if not (stage / "config.json").is_file() or not (stage / "bookarr.db").is_file():
        return False
    for name in ("config.json", "bookarr.db"):
        cur = config.CONFIG_DIR / name
        if cur.exists():
            shutil.copy2(cur, config.CONFIG_DIR / f"{name}.before-restore")
        shutil.move(str(stage / name), cur)
        os.chmod(cur, 0o600)
    for leftover in ("bookarr.db-wal", "bookarr.db-shm"):
        (config.CONFIG_DIR / leftover).unlink(missing_ok=True)
    shutil.rmtree(stage, ignore_errors=True)
    return True


# ---------------------------------------------------------------- updates

def _vtuple(v):
    m = re.match(r"v?(\d+)\.(\d+)\.(\d+)", v or "")
    return tuple(int(x) for x in m.groups()) if m else (0, 0, 0)


def check_update(current):
    """Latest released version from GitHub tags, and the changelog for it. None if up to date."""
    tags = json.loads(core._req(f"https://api.github.com/repos/{REPO}/tags?per_page=30", raw=True, timeout=20,
                                headers={"Accept": "application/vnd.github+json"}) or b"[]")
    versions = sorted((t["name"] for t in tags if re.match(r"^v\d+\.\d+\.\d+$", t.get("name", ""))), key=_vtuple)
    if not versions or _vtuple(versions[-1]) <= _vtuple(current):
        return None
    latest = versions[-1].lstrip("v")
    notes = ""
    try:
        text = core._req(f"https://raw.githubusercontent.com/{REPO}/main/CHANGELOG.md", raw=True, timeout=20).decode()
        m = re.search(rf"^## {re.escape(latest)}\b.*?$(.*?)(?=^## |\Z)", text, re.M | re.S)
        notes = m.group(1).strip() if m else ""
    except Exception:
        pass
    return {"version": latest, "notes": notes[:4000], "url": f"https://github.com/{REPO}/releases/tag/v{latest}"}


# ---------------------------------------------------------------- health

def disk_free(path):
    try:
        u = shutil.disk_usage(path)
        return u.free, u.total
    except OSError:
        return None, None


def checks(state, lib, indexers_mod, clients_mod, last_backup):
    """Sonarr style health checks. Each: {level: error|warning, source, message}."""
    out = []

    def add(level, source, message):
        out.append({"level": level, "source": source, "message": message})

    ready = config.ready()
    if not ready["audiobookshelf"]:
        add("error", "Audiobookshelf", "Audiobookshelf isn't set up (Settings, Services).")
    elif state.get("abs_error"):
        add("error", "Audiobookshelf", f"Can't reach Audiobookshelf: {state['abs_error']}")
    if not indexers_mod.configured():
        add("error", "Indexers", "No indexers are enabled, so nothing can be found (Settings, Indexers).")
    for iid, (msg, at) in (state.get("indexer_errors") or {}).items():
        ix = indexers_mod.by_id(iid)
        if ix and ix.get("enabled") and time.time() - at < 6 * 3600:
            add("warning", "Indexers", f"{ix.get('name')} is failing: {msg}")
    if not clients_mod.configured():
        add("error", "Download clients", "No download clients are enabled (Settings, Download Clients).")
    protos = {clients_mod.IMPLEMENTATIONS[c["implementation"]]["protocol"] for c in clients_mod.configured()}
    for ix in indexers_mod.configured():
        p = indexers_mod.IMPLEMENTATIONS[ix["implementation"]]["protocol"]
        if p in ("torrent", "usenet") and p not in protos:
            add("warning", "Indexers", f"{ix.get('name')} finds {p} releases but no {p} download client is enabled.")
    for cid, msg in (state.get("clients") or {}).items():
        c = clients_mod.by_id(cid)
        if c and c.get("enabled") and msg != "ok":
            add("error", "Download clients", f"{c.get('name')}: {msg}")
    for kind in ("audiobook", "ebook"):
        if kind == "ebook" and not config.get("audiobookshelf.library_ebook"):
            continue
        p = Path(config.get(f"media.library_{kind}"))
        if not p.is_dir():
            add("error", "Media", f"The {kind} folder {p} doesn't exist inside the container.")
            continue
        if not os.access(p, os.W_OK):
            add("error", "Media", f"Bookarr can't write to the {kind} folder {p} (check PUID/PGID).")
        free, total = disk_free(p)
        if free is not None and (free < 5 * 1024 ** 3 or free / total < 0.03):
            add("warning", "Disk space", f"Only {free / 1024 ** 3:.1f} GB free where your {kind}s live.")
    m = state.get("mam") or {}
    if indexers_mod.mam():
        if m.get("error"):
            add("error", "MyAnonamouse", f"MyAnonamouse: {m['error']} (a new session may be needed).")
        else:
            try:
                ratio = float(m.get("ratio")) if m.get("ratio") is not None else None
            except (TypeError, ValueError):
                ratio = None
            if ratio is not None and ratio < 1.0:
                add("error", "MyAnonamouse", f"Your MAM ratio is {ratio}. Below 1.0 MAM blocks downloads.")
            if m.get("unsat") is not None and m.get("unsat_limit") and m["unsat"] >= m["unsat_limit"] - 5:
                add("warning", "MyAnonamouse", f"At {m['unsat']} of {m['unsat_limit']} unsatisfied torrents; new grabs are on hold.")
        k = state.get("keepalive") or {}
        if k and k.get("Success") is False and "No change" not in str(k.get("msg")):
            add("warning", "MyAnonamouse", f"IP registration failed: {k.get('msg')}")
    if config.get("plex.enabled") and not config.get("general.app_url"):
        add("warning", "Plex", "Plex sign in is on but the Application URL is empty (Settings, General).")
    if config.get("backup.enabled", True) and (not last_backup or time.time() - last_backup > 3 * 86400):
        add("warning", "Backups", "No backup in the last 3 days (Settings, System).")
    if state.get("update"):
        add("warning", "Updates", f"Bookarr {state['update']['version']} is available.")
    return out
