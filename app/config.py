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
SCHEMA_VERSION = 3

DEFAULTS = {
    "version": SCHEMA_VERSION,
    "setup_complete": False,
    "api_key": "",
    "general": {
        "app_url": "",                    # public address, e.g. https://bookarr.example.com (used for Plex sign-in)
        "audible_region": "us",           # us, uk, au, ca: catalogue used for search and metadata
        "fallback_regions": ["us", "uk"], # also tried when a book isn't found in the main store
        "check_updates": True,            # once a day, ask GitHub for the latest release tag
    },
    "audiobookshelf": {
        "url": "",                        # how Bookarr reaches it, e.g. http://audiobookshelf:80
        "token": "",                      # API key (Settings > API Keys in Audiobookshelf)
        "public_url": "",                 # address users open in their browser, for "Play" links
        "library_audiobook": "",          # library id
        "library_ebook": "",              # library id (optional)
    },
    # Sonarr style lists. Each entry: {"id", "implementation", "name", "enabled", "priority", ...fields}
    # (see indexers.IMPLEMENTATIONS and clients.IMPLEMENTATIONS for the fields of each kind).
    "indexers": [],
    "download_clients": [],
    "notifications": [],                  # Sonarr "Connect" list (see notify.IMPLEMENTATIONS)
    "import_lists": [],                   # reading lists (see lists.IMPLEMENTATIONS)
    "backup": {"enabled": True, "interval_hours": 24, "keep": 7},
    "indexer_options": {
        "minimum_age": 0,                 # minutes; Usenet only, gives new posts time to propagate
        "retention": 0,                   # days; Usenet only, 0 = unlimited
        "maximum_size": 0,                # MB; 0 = unlimited
        "rss_interval": 15,               # minutes between RSS syncs; 0 = off
    },
    "plex": {
        "enabled": False,                 # allow "Sign in with Plex" for people with access to this server
        "url": "",                        # e.g. http://plex:32400
        "machine_id": "",
        "client_id": "",
    },
    "oidc": {                             # single sign-on (OpenID Connect), optional
        "enabled": False,
        "name": "SSO",                    # button label, e.g. Authentik
        "issuer": "",                     # e.g. https://auth.example.com/application/o/bookarr/
        "client_id": "",
        "client_secret": "",
        "scopes": "openid profile email groups",
        "username_claim": "preferred_username",
        "allowed_group": "",              # only members of this group may sign in (empty = anyone the provider lets through)
        "admin_group": "",                # members of this group are Bookarr admins
        "auto_create": True,              # make a Bookarr account on first sign in
    },
    "media": {
        "library_audiobook": "/data/audiobooks",   # folders as Bookarr sees them
        "library_ebook": "/data/ebooks",
        "link_mode": "hardlink",          # hardlink (falls back to copy) or copy
        "recycle_bin": "",                # where replaced books go; empty = a .bookarr-recycle folder next to the library
        "recycle_days": 7,
        "merge_authors": True,            # merge Audiobookshelf authors that differ only in case/punctuation
        "ebook_copy_folder": "",          # optional second home for ebooks (Calibre-Web, Kavita), as Bookarr sees it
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
        "protocol": "torrent",            # preferred protocol: torrent, usenet, or best (highest score wins)
    },
    "profile": {                          # quality profile: hard rules plus preferences (empty = no rule)
        "allowed_audio": [],              # e.g. ["m4b", "mp3"]
        "allowed_ebook": [],              # e.g. ["epub"]
        "min_kbps": 0,
        "max_kbps": 0,
        "must_contain": [],
        "must_not_contain": [],
        "preferred_words": [],
        "preferred_narrators": [],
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

SECRETS = {"audiobookshelf.token", "api_key", "oidc.client_secret"}
LIST_SECRETS = {"session", "api_key", "password", "token", "webhook_url", "app_token", "user_key", "bot_token", "client_secret"}
LISTS = ("indexers", "download_clients", "notifications", "import_lists")      # Sonarr style lists with secret fields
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
    if not raw or raw.get("version", 1) >= SCHEMA_VERSION:
        return raw
    if raw.get("version", 1) < 2:
        raw = _migrate_v1(raw)
    if raw.get("version") == 2:
        raw = _migrate_v2(raw)
    return raw


def _migrate_v2(raw):
    """Version 2 had one fixed qBittorrent and one MAM session. Version 3 has Sonarr style lists."""
    new = copy.deepcopy(raw)
    qb, mam = new.pop("qbittorrent", {}) or {}, new.pop("mam", {}) or {}
    new.pop("sabnzbd", None)
    new["indexers"] = [i for i in new.get("indexers") or [] if isinstance(i, dict) and i.get("implementation")]
    new["download_clients"] = []
    if mam.get("session"):
        new["indexers"].insert(0, {"id": secrets.token_hex(4), "implementation": "myanonamouse", "name": "MyAnonamouse",
                                   "enabled": True, "priority": 25, "session": mam["session"], "keepalive": mam.get("keepalive", True)})
    if qb.get("url"):
        new["download_clients"].append({"id": secrets.token_hex(4), "implementation": "qbittorrent", "name": "qBittorrent",
                                        "enabled": True, "priority": 1, "url": qb["url"], "username": qb.get("username", ""),
                                        "password": qb.get("password", ""),
                                        "category_audiobook": qb.get("category_audiobook") or "audiobooks",
                                        "category_ebook": qb.get("category_ebook") or "ebooks",
                                        "save_path_audiobook": qb.get("save_path_audiobook", ""),
                                        "save_path_ebook": qb.get("save_path_ebook", "")})
    new["version"] = 3
    return new


def _migrate_v1(raw):
    """Version 1 was a flat file (abs_url, qbit_url, mam_id, ...) from before settings existed."""
    libs = raw.get("abs_libraries") or {}
    new = {
        "version": 2,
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
    new["version"] = 2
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
    for item in [x for name in LISTS for x in (data.get(name) or [])]:
        for k in LIST_SECRETS:
            if item.get(k):
                item[k] = MASK
    data.pop("state", None)
    return data


def ready():
    """Which services are configured (for the setup wizard and status page)."""
    return {
        "audiobookshelf": bool(get("audiobookshelf.url") and get("audiobookshelf.token") and get("audiobookshelf.library_audiobook")),
        "indexers": any(i.get("enabled") for i in get("indexers") or []),
        "download_clients": any(c.get("enabled") for c in get("download_clients") or []),
        "mam": any(i.get("enabled") and i.get("implementation") == "myanonamouse" and i.get("session") for i in get("indexers") or []),
        "plex": bool(get("plex.enabled") and get("plex.url")),
    }
