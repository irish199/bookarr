"""Bookarr settings: one JSON file in the config folder, with defaults, migration and secret masking.

Every option lives here. Read with get("abs.url"), write with update({...}).
"""
import copy
import json
import os
import secrets
import threading
from pathlib import Path

CONFIG_DIR = Path(os.environ.get("CONFIG_DIR", "/config"))
CONFIG_FILE = CONFIG_DIR / "config.json"
SCHEMA_VERSION = 2

DEFAULTS = {
    "version": SCHEMA_VERSION,
    "setup_complete": False,
    "api_key": "",
    "general": {
        "app_url": "",                    # public address, e.g. https://bookarr.example.com (used for Plex sign-in)
        "audible_region": "us",           # us, uk, au, ca: catalogue used for search and metadata
        "fallback_regions": ["us", "uk"], # also tried when a book isn't found in the main store
    },
    "audiobookshelf": {
        "url": "",                        # how Bookarr reaches it, e.g. http://audiobookshelf:80
        "token": "",                      # API key (Settings > API Keys in Audiobookshelf)
        "public_url": "",                 # address users open in their browser, for "Play" links
        "library_audiobook": "",          # library id
        "library_ebook": "",              # library id (optional)
    },
    "qbittorrent": {
        "url": "",                        # e.g. http://qbittorrent:8080
        "username": "",
        "password": "",
        "category_audiobook": "audiobooks",
        "category_ebook": "ebooks",
        "save_path_audiobook": "",        # optional; empty = qBittorrent's default for the category
        "save_path_ebook": "",
    },
    "mam": {
        "session": "",                    # mam_id session cookie (Preferences > Security on MyAnonamouse)
        "keepalive": True,                # register the current IP hourly (dynamic seedbox)
    },
    "plex": {
        "enabled": False,                 # allow "Sign in with Plex" for people with access to this server
        "url": "",                        # e.g. http://plex:32400
        "machine_id": "",
        "client_id": "",
    },
    "media": {
        "library_audiobook": "/data/audiobooks",   # folders as Bookarr sees them
        "library_ebook": "/data/ebooks",
        "link_mode": "hardlink",          # hardlink (falls back to copy) or copy
        "path_mappings": [],              # [{"remote": "/downloads", "local": "/data/downloads"}]: qBittorrent path -> Bookarr path
        "folder_series": "{author}/{series}/{seq} - {title}",
        "folder_standalone": "{author}/{title}",
        "file_multi": "{title} - {part}",
        "file_single": "{title}",
    },
    "rules": {
        "auto_score": 0.78,
        "review_score": 0.35,
        "clear_match": True,
        "retry_hours": 6,
        "audio_formats": ["m4b", "mp3", "m4a", "flac"],
        "ebook_formats": ["epub", "azw3", "mobi", "pdf"],
        "language": "ENG",
        "unsat_margin": 5,
        "chapter_lookup": True,
    },
    "vip": {
        "vip_on_demand": True,
        "vip_keep_topped": False,
        "use_wedges": False,
        "ratio_guard": False,
        "ratio_min": 1.5,
        "points_floor": 10000,
    },
    "users": {
        "default_perms": ["request"],
        "default_quota_limit": 0,
        "default_quota_days": 7,
    },
    "state": {                            # internal bookkeeping, not shown in the UI
        "vip_last_attempt": 0,
        "upload_last_attempt": 0,
    },
}

SECRETS = {"audiobookshelf.token", "qbittorrent.password", "mam.session", "api_key"}
MASK = "••••••••"
_lock = threading.Lock()
_cache = {"mtime": None, "data": None}


def _merge(base, extra):
    out = copy.deepcopy(base)
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def _migrate(raw):
    """Version 1 was a flat file (abs_url, qbit_url, mam_id, ...) from before settings existed."""
    if not raw or raw.get("version", 1) >= SCHEMA_VERSION:
        return raw
    libs = raw.get("abs_libraries") or {}
    new = {
        "version": SCHEMA_VERSION,
        "setup_complete": bool(raw.get("abs_url")),
        "api_key": raw.get("api_key", ""),
        "general": {"audible_region": "uk", "fallback_regions": ["uk", "us"]},
        "audiobookshelf": {"url": raw.get("abs_url", ""), "token": raw.get("abs_token", ""),
                           "public_url": raw.get("abs_public_url", ""),
                           "library_audiobook": libs.get("audiobook", ""), "library_ebook": libs.get("ebook", "")},
        "qbittorrent": {"url": raw.get("qbit_url", ""), "username": raw.get("qbit_user", ""), "password": raw.get("qbit_pass", ""),
                        "save_path_audiobook": "/data/downloads/torrents/audiobooks",
                        "save_path_ebook": "/data/downloads/torrents/ebooks"},
        "mam": {"session": raw.get("mam_id", "")},
        "plex": {"enabled": bool(raw.get("plex_machine_id") or raw.get("plex_client_id")),
                 "url": raw.get("plex_url", ""),
                 "machine_id": raw.get("plex_machine_id", ""), "client_id": raw.get("plex_client_id", "")},
        "vip": {k: raw[k] for k in DEFAULTS["vip"] if k in raw},
        "users": {"default_perms": raw.get("default_perms", ["request"]),
                  "default_quota_limit": raw.get("default_quota_limit", 0),
                  "default_quota_days": raw.get("default_quota_days", 7)},
        "state": {"vip_last_attempt": raw.get("vip_last_attempt", 0), "upload_last_attempt": raw.get("upload_last_attempt", 0)},
    }
    return new


def load():
    with _lock:
        try:
            mtime = CONFIG_FILE.stat().st_mtime
        except FileNotFoundError:
            mtime = None
        if _cache["data"] is not None and _cache["mtime"] == mtime:
            return _cache["data"]
        raw = {}
        if mtime is not None:
            raw = json.loads(CONFIG_FILE.read_text() or "{}")
        migrated = _migrate(raw)
        data = _merge(DEFAULTS, migrated)
        if not data["api_key"]:
            data["api_key"] = secrets.token_urlsafe(24)
        if migrated is not raw or not raw or raw.get("api_key") != data["api_key"]:
            _write(data)
            mtime = CONFIG_FILE.stat().st_mtime
        _cache.update(mtime=mtime, data=data)
        return data


def _write(data):
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    os.chmod(tmp, 0o600)
    tmp.replace(CONFIG_FILE)


def get(path, default=None):
    node = load()
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            return default
        node = node[part]
    return node


def update(changes):
    """Deep-merge changes and save. Masked secrets (unchanged in the UI) are ignored."""
    def strip_masks(d, prefix=""):
        out = {}
        for k, v in d.items():
            key = f"{prefix}{k}"
            if isinstance(v, dict):
                out[k] = strip_masks(v, key + ".")
            elif key in SECRETS and v == MASK:
                continue
            else:
                out[k] = v
        return out
    with _lock:
        current = _cache["data"] if _cache["data"] is not None else None
    data = _merge(current or load(), strip_masks(changes))
    with _lock:
        _write(data)
        _cache.update(mtime=CONFIG_FILE.stat().st_mtime, data=data)
    return data


def public():
    """Settings for the admin UI, with secrets masked."""
    data = copy.deepcopy(load())
    for key in SECRETS:
        parts = key.split(".")
        node = data
        for p in parts[:-1]:
            node = node.get(p, {})
        if node.get(parts[-1]):
            node[parts[-1]] = MASK
    data.pop("state", None)
    return data


def ready():
    """Which services are configured (for the setup wizard and status page)."""
    return {
        "audiobookshelf": bool(get("audiobookshelf.url") and get("audiobookshelf.token") and get("audiobookshelf.library_audiobook")),
        "qbittorrent": bool(get("qbittorrent.url")),
        "mam": bool(get("mam.session")),
        "plex": bool(get("plex.enabled") and get("plex.url")),
    }
