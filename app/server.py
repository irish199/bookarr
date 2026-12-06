"""Bookarr: Seerr-style requests + Sonarr-style monitoring for audiobooks and ebooks."""
import collections
import re
import datetime
import hashlib
import json
import os
import sys
import secrets
import sqlite3
import threading
import time
import traceback
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import catalog
import clients
import compat
import config
import core
import indexers
import lists
import notify
import oidc
import system

system.apply_staged_restore()        # a restore uploaded before the last restart is swapped in before anything opens
import plexauth
from version import VERSION

PORT = int(os.environ.get("PORT", "8767"))
SESSION_DAYS = 30
MAX_BODY = 256 * 1024
ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,64}$")
ASIN_RE = re.compile(r"^[A-Z0-9]{10}$")
auth_hits = collections.defaultdict(list)
PAGE = Path(__file__).with_name("index.html")
STATIC = Path(__file__).with_name("static")
def AUTO_SCORE(): return float(config.get("rules.auto_score"))
def REVIEW_SCORE(): return float(config.get("rules.review_score"))
def RETRY_WANTED(): return float(config.get("rules.retry_hours")) * 3600
KEEPALIVE = 3600
MONITOR_EVERY = 6 * 3600
DISCOVER_EVERY = 6 * 3600
ACTIVE = ("searching", "ready", "downloading", "importing")
KINDS = ("audiobook", "ebook")

db_lock = threading.Lock()
db = sqlite3.connect(core.CONFIG_DIR / "bookarr.db", check_same_thread=False)
db.row_factory = sqlite3.Row
db.executescript("""
CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, asin TEXT, region TEXT,
    title TEXT NOT NULL, subtitle TEXT, author TEXT NOT NULL, narrator TEXT, series TEXT, series_seq TEXT,
    minutes INTEGER, abridged INTEGER DEFAULT 0, cover TEXT, year TEXT,
    status TEXT NOT NULL, detail TEXT, candidates TEXT, tid INTEGER, torrent_title TEXT, hash TEXT,
    progress REAL DEFAULT 0, rel TEXT, abs_id TEXT, next_try REAL DEFAULT 0, requested_by TEXT,
    created REAL NOT NULL, updated REAL NOT NULL);
CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY AUTOINCREMENT, plex_id TEXT UNIQUE, username TEXT,
    thumb TEXT, admin INTEGER DEFAULT 0, auto_approve INTEGER DEFAULT 0, created REAL);
CREATE TABLE IF NOT EXISTS sessions (token TEXT PRIMARY KEY, user_id INTEGER, created REAL);
CREATE TABLE IF NOT EXISTS monitors (id INTEGER PRIMARY KEY AUTOINCREMENT, type TEXT, key TEXT, name TEXT,
    kinds TEXT, user_id INTEGER, created REAL, last_check REAL DEFAULT 0, UNIQUE(type, key));
CREATE TABLE IF NOT EXISTS history (id INTEGER PRIMARY KEY AUTOINCREMENT, request_id INTEGER, title TEXT,
    kind TEXT, event TEXT, detail TEXT, at REAL);
CREATE TABLE IF NOT EXISTS blocklist (tid INTEGER PRIMARY KEY, title TEXT, reason TEXT, at REAL);
CREATE TABLE IF NOT EXISTS release_blocklist (key TEXT PRIMARY KEY, title TEXT, indexer TEXT, reason TEXT, at REAL);
CREATE TABLE IF NOT EXISTS list_items (list_id TEXT, key TEXT, title TEXT, author TEXT, asin TEXT, status TEXT, at REAL,
    PRIMARY KEY (list_id, key));
CREATE TABLE IF NOT EXISTS issues (id INTEGER PRIMARY KEY AUTOINCREMENT, request_id INTEGER, asin TEXT, kind TEXT, title TEXT,
    author TEXT, cover TEXT, type TEXT, message TEXT, user_id INTEGER, username TEXT, status TEXT DEFAULT 'open',
    resolution TEXT, resolved_by TEXT, created REAL, updated REAL);
""")
for col, decl in (("user_id", "INTEGER"), ("series_asin", "TEXT"), ("release", "TEXT"),
                  ("torrent_narrators", "TEXT"), ("protocol", "TEXT"), ("release_key", "TEXT"), ("indexer_id", "TEXT"),
                  ("client_id", "TEXT"), ("download_id", "TEXT"), ("download_path", "TEXT"), ("replace", "INTEGER DEFAULT 0")):
    try:
        db.execute(f"ALTER TABLE requests ADD COLUMN {col} {decl}")
    except sqlite3.OperationalError:
        pass
for col, decl in (("perms", "TEXT"), ("quota_limit", "INTEGER DEFAULT 0"), ("quota_days", "INTEGER DEFAULT 7"),
                  ("password_hash", "TEXT"), ("local", "INTEGER DEFAULT 0"), ("notify", "TEXT"), ("ical_token", "TEXT")):
    try:
        db.execute(f"ALTER TABLE users ADD COLUMN {col} {decl}")
    except sqlite3.OperationalError:
        pass
# old single auto-approve flag -> new permission list
for row in db.execute("SELECT id, auto_approve FROM users WHERE perms IS NULL").fetchall():
    p = ["request"] + (["auto_audiobook", "auto_ebook"] if row[1] else [])
    db.execute("UPDATE users SET perms=? WHERE id=?", (json.dumps(p), row[0]))
# version 3 (indexer and client lists): old MAM blocklist rows and in-flight torrents get the new keys
db.execute("INSERT OR IGNORE INTO release_blocklist (key, title, indexer, reason, at) SELECT 'mam:' || tid, title, 'MyAnonamouse', reason, at FROM blocklist")
db.execute("UPDATE requests SET release_key='mam:' || tid WHERE tid IS NOT NULL AND release_key IS NULL")
db.execute("UPDATE requests SET protocol='torrent', download_id=hash WHERE hash IS NOT NULL AND download_id IS NULL")
# session tokens are stored as SHA-256 hashes; convert any older raw tokens in place
for (tok,) in db.execute("SELECT token FROM sessions WHERE length(token) != 64").fetchall():
    db.execute("UPDATE sessions SET token=? WHERE token=?", (hashlib.sha256(tok.encode()).hexdigest(), tok))
db.commit()
for _f in ("bookarr.db", "bookarr.db-wal", "bookarr.db-shm", "catalog.db"):
    try:
        os.chmod(core.CONFIG_DIR / _f, 0o600)   # holds password hashes and sessions
    except OSError:
        pass

PERMS = {"request": "Request books", "auto_audiobook": "Auto-approve audiobooks", "auto_ebook": "Auto-approve ebooks",
         "manage": "Manage requests", "monitor": "Monitor series and authors"}
DEFAULT_PERMS = ["request"]


def perms_of(user):
    if not user:
        return set()
    if user.get("admin"):
        return set(PERMS) | {"admin"}
    try:
        return set(json.loads(user.get("perms") or "[]"))
    except ValueError:
        return set()


def can(user, perm):
    p = perms_of(user)
    return "admin" in p or perm in p


log_lines = collections.deque(maxlen=300)
state = {"mam": {}, "keepalive": {}, "clients": {}, "last_keepalive": 0, "last_user": 0, "indexer_errors": {},
         "abs_error": "", "update": None, "last_update_check": 0, "health": [], "last_health": 0, "started": time.time()}
VIP_DEFAULTS = config.DEFAULTS["vip"]
VIP_MIN_RATIO = 2.0   # MAM won't sell VIP below this ratio


def vip_settings():
    return dict(config.get("vip")) | {"vip_last_attempt": config.get("state.vip_last_attempt", 0)}


def account_event(event, detail):
    q("INSERT INTO history (request_id, title, kind, event, detail, at) VALUES (NULL,'MyAnonamouse account','account',?,?,?)",
      event, detail[:300], time.time())


def try_buy_upload(reason, gib=50):
    """One attempt per 24h, only above the points floor."""
    vs = vip_settings()
    if time.time() - config.get("state.upload_last_attempt", 0) < 86400:
        log(f"Upload purchase skipped ({reason}): already tried in the last 24 hours")
        return False
    u = core.mam_user()
    if (u.get("seedbonus") or 0) < vs["points_floor"]:
        log(f"Upload purchase skipped ({reason}): points below your floor")
        return False
    config.update({"state": {"upload_last_attempt": time.time()}})
    try:
        res = core.mam_buy_upload(gib)
    except Exception as e:
        log(f"Upload purchase failed ({reason}): {e}"); account_event("failed", str(e)); return False
    state["mam"] = core.mam_user()
    log(f"Bought {gib} GiB upload credit ({reason}): ratio now {state['mam'].get('ratio')}")
    account_event("imported", f"Bought {gib} GiB upload credit ({reason}). Ratio now {state['mam'].get('ratio')}")
    return True


def try_buy_vip(reason):
    """One attempt per 24h, only above the points floor. Returns True if VIP is now active."""
    vs = vip_settings()
    if time.time() - vs["vip_last_attempt"] < 86400:
        log(f"VIP purchase skipped ({reason}): already tried in the last 24 hours")
        return False
    u = core.mam_user()
    if (u.get("seedbonus") or 0) < vs["points_floor"]:
        log(f"VIP purchase skipped ({reason}): {u.get('seedbonus')} points is below your floor of {vs['points_floor']}")
        return False
    ratio = core.mam_ratio(u)
    if ratio is not None and ratio < VIP_MIN_RATIO:
        log(f"VIP needs a ratio of {VIP_MIN_RATIO}; yours is {ratio}. Buying upload credit first.")
        if not try_buy_upload(f"ratio {ratio} is too low to buy VIP"):
            return False
        u = core.mam_user()
        if (core.mam_ratio(u) or 0) < VIP_MIN_RATIO or (u.get("seedbonus") or 0) < vs["points_floor"]:
            log("VIP purchase skipped: ratio still too low or points below floor after buying upload")
            return False
    config.update({"state": {"vip_last_attempt": time.time()}})
    try:
        res = core.mam_buy_vip()
    except Exception as e:
        log(f"VIP purchase failed ({reason}): {e}")
        q("INSERT INTO history (request_id, title, kind, event, detail, at) VALUES (NULL,'MyAnonamouse VIP','account','failed',?,?)", str(e)[:300], time.time())
        return False
    state["mam"] = core.mam_user()
    log(f"Bought VIP ({reason}): {json.dumps(res)[:200]} · now until {state['mam'].get('vip_until')}")
    q("INSERT INTO history (request_id, title, kind, event, detail, at) VALUES (NULL,'MyAnonamouse VIP','account','imported',?,?)",
      f"Bought VIP with bonus points ({reason}). VIP until {state['mam'].get('vip_until')}", time.time())
    return True
lib = {"built": 0, "own": {}, "authors": [], "series": [], "discover": {}, "recent": [], "building": False}
lib_lock = threading.Lock()


def log(msg):
    log_lines.append(f"{time.strftime('%d %b %H:%M:%S')} {msg}")
    print(msg, flush=True)


def q(sql, *params):
    with db_lock:
        cur = db.execute(sql, params)
        rows = cur.fetchall()
        db.commit()
    return [dict(r) for r in rows]


def upd(rid, **kw):
    kw["updated"] = time.time()
    q(f"UPDATE requests SET {', '.join(k + '=?' for k in kw)} WHERE id=?", *kw.values(), rid)


def hist(r, event, detail=""):
    q("INSERT INTO history (request_id, title, kind, event, detail, at) VALUES (?,?,?,?,?,?)",
      r["id"], r["title"], r["kind"], event, detail, time.time())
    if event == "requested" and r.get("status") != "pending":
        return                                    # only requests waiting for approval are worth a message
    try:
        requester = q("SELECT * FROM users WHERE id=?", r.get("user_id"))[0] if r.get("user_id") else None
        notify.book_event(event, dict(r), detail, requester=requester)
    except Exception as e:
        log(f"notification: {e}")


# ---------------------------------------------------------------- library index (from Audiobookshelf)

def build_library():
    """Ownership, library authors/series and the Discover rows. Runs in the background."""
    if lib["building"]:
        return
    lib["building"] = True
    try:
        own = {}
        state["abs_error"] = ""
        for kind in KINDS:
            asins, pairs, items = set(), [], []
            try:
                items = core.abs_items(kind)
            except Exception as e:
                log(f"library {kind}: {e}")
                state["abs_error"] = str(e)[:200]
            for it in items:
                md = it["media"]["metadata"]
                if md.get("asin"):
                    asins.add(md["asin"])
                pairs.append((core.norm(md.get("title")), core.norm(md.get("authorName"))))
            slim = [{"id": it["id"], "addedAt": it.get("addedAt"), "media": {"metadata": {
                        k: it["media"]["metadata"].get(k) for k in ("asin", "title", "authorName")}}} for it in items]
            own[kind] = {"asins": asins, "pairs": pairs, "items": slim}
        lib["own"] = own
        recent = sorted(own["audiobook"]["items"] + own["ebook"]["items"], key=lambda i: -(i.get("addedAt") or 0))[:20]
        lib["recent"] = [{"abs_id": i["id"], "asin": i["media"]["metadata"].get("asin") or "",
                          "title": i["media"]["metadata"].get("title") or "", "author": i["media"]["metadata"].get("authorName") or "",
                          "cover": f"/img/cover/{i['id']}", "kind": "ebook" if i in own["ebook"]["items"] else "audiobook",
                          "own_audiobook": i in own["audiobook"]["items"], "own_ebook": i in own["ebook"]["items"]}
                         for i in recent]
        # one person, two spellings? merge them before reading the author list
        for kind in KINDS:
            try:
                for m in core.merge_duplicate_authors(kind):
                    log(f"merged duplicate author in Audiobookshelf: {m}")
            except Exception as e:
                log(f"author merge check ({kind}): {e}")
        # authors from Audiobookshelf (with photos)
        try:
            libid = config.get("audiobookshelf.library_audiobook")
            authors = core.abs_call("GET", f"/api/libraries/{libid}/authors")["authors"]
            lib["authors"] = sorted(({"id": a["id"], "name": a["name"], "books": a["numBooks"],
                                      "image": bool(a.get("imagePath"))} for a in authors if a["numBooks"]),
                                    key=lambda a: a["name"].lower())
        except Exception as e:
            log(f"authors: {e}")
        # series: find Audible series for books we own
        owned_books = catalog.products(list(own["audiobook"]["asins"]))
        lib["positions"] = positions(owned_books.values())
        ebook_books = catalog.products(list(own["ebook"]["asins"]))
        lib["ebook_positions"] = positions(ebook_books.values())
        series_asins = collections.Counter(b["series_asin"] for b in owned_books.values() if b.get("series_asin"))
        series_rows, missing_rows = [], []
        for sa in series_asins:
            try:
                s = catalog.series(sa)
            except Exception:
                continue
            books = annotate(s["books"])
            have = [b for b in books if b["own_audiobook"]]
            miss = [b for b in books if not b["own_audiobook"] and released(b) and not EXTRA.search(b["title"])]
            series_rows.append({"asin": sa, "title": s["title"], "total": len(books), "have": len(have),
                                "cover": (have or books or [{}])[0].get("cover", ""),
                                "author": (have or books or [{}])[0].get("author", "")})
            if miss:
                nxt = miss[0]
                nxt["why"] = f"{s['title']} #{nxt['series_seq']}" if nxt.get("series_seq") else s["title"]
                missing_rows.append(nxt)
        # Audible keeps separate UK and US series pages, plus "(abridged)" and "(Narrated by ...)" variants.
        merged = {}
        for row in series_rows:
            if re.search(r"\(abridged\)", row["title"], re.I):
                continue
            key = series_key(re.sub(r"\(.*?\)", "", row["title"]))
            cur = merged.get(key)
            if not cur or (row["have"], row["total"]) > (cur["have"], cur["total"]):
                merged[key] = dict(row, title=re.sub(r"\s*\(.*?\)\s*$", "", row["title"]).strip() or row["title"])
        lib["series"] = sorted(merged.values(), key=lambda s: s["title"].lower())
        # new and upcoming from authors you have
        top = sorted(lib["authors"], key=lambda a: -a["books"])[:40]
        cutoff = (datetime.date.today() - datetime.timedelta(days=365)).isoformat()
        fresh = []
        for a in top:
            try:
                for b in catalog.author_books(a["name"])[:12]:
                    if b["release"] >= cutoff:
                        fresh.append(b)
            except Exception:
                continue
        fresh.sort(key=lambda b: b["release"], reverse=True)
        try:
            popular = catalog.bestsellers()
        except Exception:
            popular = []
        seen_next, uniq = set(), []
        for b in missing_rows:
            k = (core.norm(b["title"]), core.norm(b["author"]))
            if k not in seen_next and not re.search(r"\(abridged\)", b.get("why", ""), re.I):
                seen_next.add(k); uniq.append(b)
        missing_rows = uniq
        lib["discover"] = {"missing": missing_rows[:40],
                           "upcoming": [b for b in fresh if not released(b)][:30],
                           "new": [b for b in fresh if released(b)][:30],
                           "popular": popular}
        lib["built"] = time.time()
        lib["refresh_due"] = False
        save_library()
        log(f"library index built: {len(series_rows)} series, {len(lib['authors'])} authors")
    finally:
        lib["building"] = False


EXTRA = __import__("re").compile(r"omnibus|box ?set|books? \d+\s*[-–]\s*\d+|prologue|excerpt|sampler|preview|\(\s*\w+ \d+\s*-\s*\d+\s*\)", __import__("re").I)


LIB_FILE = core.CONFIG_DIR / "library.json"
LIB_KEYS = ("built", "own", "authors", "series", "discover", "recent", "positions", "ebook_positions")


def save_library():
    data = {k: lib.get(k) for k in LIB_KEYS}
    for kind in data["own"] or {}:
        data["own"][kind] = dict(data["own"][kind], asins=sorted(data["own"][kind]["asins"]))
    for k in ("positions", "ebook_positions"):
        data[k] = [list(x) for x in (data.get(k) or [])]
    tmp = LIB_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data))
    tmp.replace(LIB_FILE)


def load_library():
    """Show the last index straight away after a restart; a fresh one is built in the background."""
    try:
        data = json.loads(LIB_FILE.read_text())
    except (OSError, ValueError):
        return
    for kind in data.get("own") or {}:
        data["own"][kind]["asins"] = set(data["own"][kind]["asins"])
        data["own"][kind]["pairs"] = [tuple(p) for p in data["own"][kind]["pairs"]]
    for k in ("positions", "ebook_positions"):
        data[k] = {tuple(x) for x in (data.get(k) or [])}
    lib.update(data)
    log(f"loaded saved library index from {time.strftime('%d %b %H:%M', time.localtime(lib['built']))}")
    # Anything imported (or library changes saved) after this index was made? Rebuild it straight away,
    # so a restart never leaves freshly imported books showing as missing.
    newer = q("SELECT count(*) AS n FROM requests WHERE status='done' AND updated>?", lib.get("built") or 0)[0]["n"]
    if newer:
        lib["refresh_due"] = True
        log(f"{newer} import(s) since the saved index: rebuilding it")


def released(b):
    return not b.get("release") or b["release"] <= datetime.date.today().isoformat()


def series_key(title):
    t = core.norm(title)
    for w in ("the ", "series", "saga", "novels", "books"):
        t = t.replace(w, " ")
    return " ".join(t.split())


def positions(books):
    """(series asin, number) and (series name, number) for every book we own; series ASINs differ between stores."""
    out = set()
    for b in books:
        for sa, seq, title in (b.get("series_all") or []):
            if seq:
                out.add((sa, seq))
                out.add((series_key(title), seq))
    return out


def owns(kind, b):
    o = lib["own"].get(kind)
    if not o:
        return False
    if b["asin"] in o["asins"]:
        return True
    pos = lib.get("positions" if kind == "audiobook" else "ebook_positions") or set()
    for sa, seq, title in (b.get("series_all") or []):
        if seq and ((sa, seq) in pos or (series_key(title), seq) in pos):
            return True
    t, a = core.norm(b["title"]), core.norm(b["author"])
    last = a.split(" ")[-1] if a else ""
    if not last:
        return False
    for pt, pa in o["pairs"]:
        if last not in pa or not pt:
            continue
        if pt == t or (min(len(pt), len(t)) >= 8 and (pt in t or t in pt)):
            return True
        if len(t) >= 8 and __import__("difflib").SequenceMatcher(None, pt, t).ratio() >= 0.92:
            return True
    return False


def abs_item(kind, b):
    o = lib["own"].get(kind)
    if not o:
        return None
    t = core.norm(b["title"])
    for it in o["items"]:
        md = it["media"]["metadata"]
        if md.get("asin") == b["asin"] or (core.norm(md.get("title")) == t and core.norm(b["author"]).split(" ")[-1] in core.norm(md.get("authorName"))):
            return it["id"]
    return None


def abs_link(iid):
    base = config.get("audiobookshelf.public_url") or config.get("audiobookshelf.url") or ""
    return base.rstrip("/") + f"/audiobookshelf/item/{iid}" if iid and base else ""


def recent_requests(limit=12):
    return q("""SELECT r.id, r.asin, r.kind, r.title, r.author, r.cover, r.year, r.status, r.created, r.requested_by,
                u.thumb AS user_thumb FROM requests r LEFT JOIN users u ON u.id=r.user_id
                WHERE r.status NOT IN ('cancelled') ORDER BY r.id DESC LIMIT ?""", limit)


def annotate(books):
    reqs = {(r["asin"], r["kind"]): r["status"]
            for r in q("SELECT asin, kind, status FROM requests WHERE status NOT IN ('cancelled','declined')")}
    out = []
    for b in books:
        b = dict(b)
        for kind in KINDS:
            b["own_" + kind] = owns(kind, b)
            b["req_" + kind] = reqs.get((b["asin"], kind), "")
        out.append(b)
    return out


# ---------------------------------------------------------------- requests

ISSUE_TYPES = {"wrong_book": "Wrong book", "wrong_narrator": "Wrong narrator or edition", "bad_audio": "Bad audio",
               "missing_parts": "Missing parts or chapters", "abridged": "Abridged, wanted unabridged", "other": "Something else"}


def add_request(book, kind, user, by_monitor=False, force=False, manual=False):
    if kind not in KINDS or (kind == "ebook" and not config.get("audiobookshelf.library_ebook")):
        return None
    if q("SELECT id FROM requests WHERE asin=? AND kind=? AND status NOT IN ('cancelled','failed','declined')",
         book["asin"], kind):
        return None
    if owns(kind, book) and not force:
        return None
    if not by_monitor:
        if not can(user, "request"):
            raise PermissionError("You don't have permission to request books.")
        limit, days = int(user.get("quota_limit") or 0), int(user.get("quota_days") or 7)
        if limit and not user.get("admin"):
            used = q("SELECT count(*) AS n FROM requests WHERE user_id=? AND created>? AND status NOT IN ('declined','cancelled')",
                     user["id"], time.time() - days * 86400)[0]["n"]
            if used >= limit:
                raise PermissionError(f"You've reached your limit of {limit} requests per {days} days.")
    approved = by_monitor or can(user, "auto_" + kind)
    if manual:
        status, detail = "review", "Interactive search: pick a release"
    elif not approved:
        status, detail = "pending", "Waiting for approval"
    elif not released(book):
        status, detail = "upcoming", f"Comes out {book['release']}"
    else:
        status, detail = "searching", "Looking on MyAnonamouse"
    now = time.time()
    if by_monitor:
        name = (user or {}).get("username") or ""
        who = name if name.startswith("List:") else (f"Monitor ({name})" if name else "Monitor")
    else:
        who = (user or {}).get("username", "")
    q("""INSERT INTO requests (kind, asin, region, title, subtitle, author, narrator, series, series_seq, series_asin,
         minutes, abridged, cover, year, release, status, detail, requested_by, user_id, created, updated)
         VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
      kind, book["asin"], book.get("region") or core.region(), book["title"], book.get("subtitle"), book["author"],
      book.get("narrator"), book.get("series"), book.get("series_seq"), book.get("series_asin"),
      book.get("minutes"), int(bool(book.get("abridged"))), book.get("cover"), book.get("year"),
      book.get("release"), status, detail, who, (user or {}).get("id"), now, now)
    rid = q("SELECT max(id) AS i FROM requests")[0]["i"]
    r = q("SELECT * FROM requests WHERE id=?", rid)[0]
    hist(r, "requested", f"by {who or 'someone'}")
    log(f"request #{rid}: {book['title']} ({kind}) by {who}")
    return rid


# ---------------------------------------------------------------- worker steps

def public_row(r, show_candidates=True):
    """A request for the browser: candidates parsed, private fields (download links with API keys) removed."""
    r = dict(r)
    cands = json.loads(r.get("candidates") or "[]") if show_candidates else []
    r["candidates"] = [{k: v for k, v in c.items() if not k.startswith("_")} for c in cands]
    return r


def blocked():
    return {r["key"] for r in q("SELECT key FROM release_blocklist")}


def block(r, cand_or_key, reason):
    key = cand_or_key if isinstance(cand_or_key, str) else cand_or_key.get("key")
    if key:
        c = cand_or_key if isinstance(cand_or_key, dict) else {}
        q("INSERT OR REPLACE INTO release_blocklist VALUES (?,?,?,?,?)", key, c.get("release") or r.get("torrent_title"),
          c.get("indexer_name") or "", reason, time.time())


def fit_reason(c, book=None):
    """Indexer options (Sonarr's Minimum Age, Retention, Maximum Size). None if the release is fine."""
    o = config.get("indexer_options") or {}
    mb = core._size_mb(c.get("size"))
    if int(o.get("maximum_size") or 0) and mb > int(o["maximum_size"]):
        return f"bigger than {o['maximum_size']} MB"
    if c["protocol"] == "usenet" and c.get("age_days") is not None:
        if int(o.get("retention") or 0) and c["age_days"] > int(o["retention"]):
            return f"older than {o['retention']} days retention"
        if int(o.get("minimum_age") or 0) and c["age_days"] * 1440 < int(o["minimum_age"]):
            return f"younger than {o['minimum_age']} minutes"
    return core.profile_reason(c, book)


def find_releases(r, keep_rejected=False):
    """Search every enabled indexer. Returns (ranked candidates, errors). keep_rejected (interactive search)
    also returns releases Bookarr wouldn't grab, each with a "rejected" reason."""
    book, results, errors = dict(r), [], []
    have = {p for p in ("torrent", "usenet") if clients.for_protocol(p)}
    for cfg in indexers.configured():
        try:
            results += indexers.get(cfg).search(r["kind"], book)
            state["indexer_errors"].pop(cfg["id"], None)
        except Exception as e:
            errors.append(f"{cfg.get('name') or cfg['implementation']}: {e}")
            state["indexer_errors"][cfg["id"]] = (str(e)[:200], time.time())
    skip, kept = blocked(), []
    for c in results:
        why = "blocklisted" if c["key"] in skip else (f"no {c['protocol']} download client" if c["protocol"] not in have else fit_reason(c, book))
        if why:
            c["rejected"] = why
        if not why or keep_rejected:
            kept.append(c)
    ranked = core.rank(r["kind"], book, kept)
    if keep_rejected:
        ranked.sort(key=lambda c: (bool(c.get("rejected")), -c["score"], int(c.get("priority") or 25), -c.get("seeders", 0)))
        return ranked, errors
    ranked.sort(key=lambda c: (-c["score"], int(c.get("priority") or 25), -c.get("seeders", 0)))
    return ranked, errors


def choose(r, ranked):
    """Pick a release Sonarr style: within the preferred protocol first, by score then indexer priority.
    Returns (candidate, reason) or (None, why not)."""
    pref = config.get("rules.protocol") or "torrent"
    groups = [ranked] if pref == "best" else [[c for c in ranked if c["protocol"] == pref], [c for c in ranked if c["protocol"] != pref]]
    why_not = "no copies"
    for g in groups:
        if not g:
            continue
        if g[0]["score"] >= AUTO_SCORE():
            return g[0], f"score {g[0]['score']}"
        if config.get("rules.clear_match"):
            best, why = core.clear_winner(r["kind"], dict(r), g)
            if best:
                return best, why
            why_not = why
    return None, why_not


def describe(c):
    where = c.get("indexer_name") or c["protocol"]
    return f"{c['release'] or c['title']} ({c.get('filetype') or '?'}, {c.get('size') or '?'}, {where})"


def step_search(r):
    ranked, errors = find_releases(r)
    if not indexers.configured():
        upd(r["id"], status="wanted", next_try=time.time() + RETRY_WANTED(), detail="No indexers set up (Settings > Indexers)")
        return
    if not (clients.for_protocol("torrent") or clients.for_protocol("usenet")):
        upd(r["id"], status="wanted", next_try=time.time() + RETRY_WANTED(), detail="No download client set up (Settings > Download Clients)")
        return
    best, why = choose(r, ranked)
    # VIP torrents are freeleech for VIP members (anyone can download them). If VIP has lapsed and the pick is a
    # VIP release on MAM, buy VIP first when allowed so it doesn't cost ratio.
    if best and best.get("indexer_impl") == "myanonamouse" and best.get("vip") and not best.get("free"):
        is_vip, _ = core.vip_active(state["mam"] or core.mam_user())
        if not is_vip and vip_settings()["vip_on_demand"]:
            try_buy_vip(f"best copy of {r['title']} is a VIP release")
    cands = [c for c in ranked if c["score"] >= REVIEW_SCORE()][:15]
    if best and best not in cands:
        cands.insert(0, best)
    if best:
        upd(r["id"], status="ready", release_key=best["key"], protocol=best["protocol"], indexer_id=best["indexer"],
            tid=best.get("tid"), torrent_title=best["release"] or best["title"], candidates=json.dumps(cands),
            torrent_narrators=", ".join(best.get("narrators") or []), detail=f"Picked: {describe(best)} · {why}")
        hist(r, "found", f"{describe(best)} · {why}")
        log(f"#{r['id']} {r['title']}: picked {describe(best)} ({why})")
    elif cands:
        upd(r["id"], status="review", candidates=json.dumps(cands), detail=f"{len(cands)} possible matches, none certain ({why})")
        hist(r, "needs review", f"{len(cands)} candidates · {why}")
    else:
        note = ("Search problems: " + "; ".join(errors)[:300]) if errors and not ranked else "Not found yet"
        upd(r["id"], status="wanted", candidates="[]", next_try=time.time() + RETRY_WANTED(),
            detail=f"{note}. Checking every {config.get('rules.retry_hours')} hours.")


def rss_sync(force=False):
    """Sonarr's RSS sync: read each indexer's newest releases once and grab any that are clearly a book you're
    waiting for. Far fewer API calls than searching for every wanted book, and new books are found sooner."""
    every = float(config.get("indexer_options.rss_interval") or 0)
    if not every and not force:
        return
    if not force and time.time() - state.get("last_rss", 0) < every * 60:
        return
    state["last_rss"] = time.time()
    waiting = q("SELECT * FROM requests WHERE status='wanted'")
    if not waiting:
        return
    have = {p for p in ("torrent", "usenet") if clients.for_protocol(p)}
    skip = blocked()
    feeds = {}
    for cfg in indexers.configured():
        if not cfg.get("rss", True):
            continue
        ix = indexers.get(cfg)
        for kind in {r["kind"] for r in waiting}:
            try:
                feeds[(cfg["id"], kind)] = (ix, ix.rss(kind))
            except Exception as e:
                state["indexer_errors"][cfg["id"]] = (f"RSS: {str(e)[:180]}", time.time())
    grabbed = 0
    for r in waiting:
        cands = []
        for (iid, kind), (ix, raw) in feeds.items():
            if kind == r["kind"] and raw:
                try:
                    cands += ix.cands_for(raw, kind, dict(r))
                except Exception as e:
                    log(f"RSS {ix.name}: {e}")
        cands = [c for c in cands if c["key"] not in skip and c["protocol"] in have and not fit_reason(c, dict(r))]
        if not cands:
            continue
        ranked = core.rank(r["kind"], dict(r), cands)
        ranked.sort(key=lambda c: (-c["score"], int(c.get("priority") or 25), -c.get("seeders", 0)))
        best, why = choose(r, ranked)
        if best:
            upd(r["id"], status="ready", release_key=best["key"], protocol=best["protocol"], indexer_id=best["indexer"],
                tid=best.get("tid"), torrent_title=best["release"] or best["title"], candidates=json.dumps(ranked[:15]),
                torrent_narrators=", ".join(best.get("narrators") or []), detail=f"Found by RSS sync: {describe(best)} · {why}")
            hist(r, "found", f"RSS sync: {describe(best)} · {why}")
            log(f"#{r['id']} {r['title']}: found by RSS sync ({describe(best)})")
            grabbed += 1
    state["rss_result"] = f"{time.strftime('%H:%M')}: {sum(len(v[1] or []) for v in feeds.values())} new releases checked, {grabbed} grabbed"


def mam_guard(r):
    """Stay inside MAM's unsatisfied limit. Fail closed: no stats, no download. Grabs from the last 15 minutes
    count too, because MAM's own count lags behind a burst of snatches. Returns a wait reason or None."""
    recent = [t for t in state.setdefault("recent_grabs", []) if time.time() - t < 900]
    state["recent_grabs"] = recent
    try:
        u = core.mam_user()
        state["mam"] = u
    except Exception as e:
        log(f"MAM stats unavailable, holding downloads: {e}")
        return f"couldn't read MAM stats ({e})"
    if u.get("unsat") is None or not u.get("unsat_limit"):
        return "MAM didn't report your unsatisfied limit"
    if u["unsat"] + len(recent) >= u["unsat_limit"] - int(config.get("rules.unsat_margin")):
        return f"at MAM's unsatisfied limit ({u['unsat']}/{u['unsat_limit']}, {len(recent)} just grabbed)"
    return None


def step_download(r):
    cands = json.loads(r.get("candidates") or "[]")
    cand = next((c for c in cands if c.get("key") == r.get("release_key")), None) or \
        next((c for c in cands if r.get("tid") and c.get("tid") == r["tid"]), None)
    ix_cfg = indexers.by_id(cand.get("indexer")) if cand else None
    if not cand or not ix_cfg:
        upd(r["id"], status="searching", detail="The picked release's indexer is gone, searching again")
        return
    if not cand.get("indexer") and cand.get("tid"):          # picked before version 3
        cand.update(indexer=ix_cfg["id"], protocol="torrent", _tid=cand["tid"], key=f"mam:{cand['tid']}")
    ccfg = clients.for_protocol(cand["protocol"])
    if not ccfg:
        upd(r["id"], status="waiting", next_try=time.time() + 1800, detail=f"No enabled {cand['protocol']} download client")
        return
    wedge = False
    if ix_cfg["implementation"] == "myanonamouse":
        wait = mam_guard(r)
        if wait:
            upd(r["id"], status="waiting", next_try=time.time() + (900 if "couldn't" in wait else 1800), detail=f"Waiting: {wait}")
            return
        if vip_settings()["use_wedges"] and not cand.get("free"):
            is_vip, _ = core.vip_active(state["mam"] or {})
            wedge = not (cand.get("vip") and is_vip)      # VIP torrents are already free for VIPs: don't waste a wedge
    ptype, payload = indexers.get(ix_cfg).download(cand, wedge=wedge)
    client = clients.get(ccfg)
    did = client.add(r["kind"], ptype, payload, cand.get("release") or r["title"])
    if ix_cfg["implementation"] == "myanonamouse":
        state.setdefault("recent_grabs", []).append(time.time())
        if wedge:
            hist(r, "wedge", "Used a freeleech wedge on this download")
            log(f"#{r['id']} {r['title']}: used a freeleech wedge")
    upd(r["id"], status="downloading", client_id=ccfg["id"], download_id=did, protocol=cand["protocol"],
        hash=did if cand["protocol"] == "torrent" else None, progress=0, detail=f"Sent to {client.name}")
    hist(r, "grabbed", f"{describe(cand)} → {client.name}")


def legacy_client(r):
    """Requests sent to qBittorrent before version 3 have no client id: use the first torrent client."""
    c = clients.for_protocol(r.get("protocol") or "torrent")
    if c:
        upd(r["id"], client_id=c["id"])
    return c


def step_progress(r):
    ccfg = clients.by_id(r.get("client_id")) or (legacy_client(r) if not r.get("client_id") else None)
    if not ccfg:
        upd(r["id"], status="failed", detail="Its download client was removed from Settings")
        return
    client = clients.get(ccfg)
    st = client.status(r.get("download_id") or r.get("hash"))
    state["clients"][ccfg["id"]] = "ok"
    if st["state"] in ("missing", "failed"):
        why = st.get("message") or st["state"]
        if st["state"] == "failed":
            # Sonarr's failed download handling: blocklist the release and look for another
            block(r, r.get("release_key"), f"download failed: {why}")
            client.remove(r.get("download_id"), delete_files=True)
            upd(r["id"], status="searching", release_key=None, download_id=None, hash=None, progress=0,
                detail=f"Download failed ({why}), blocklisted it and searching again")
            hist(r, "failed", f"{why} · blocklisted, searching again")
        else:
            upd(r["id"], status="failed", detail=f"Download disappeared from {client.name}")
            hist(r, "failed", f"removed from {client.name}")
        return
    if st["state"] != "completed":
        eta = st.get("eta")
        extra = f" · {st['seeds']} seeds" if st.get("seeds") is not None and r.get("protocol") != "usenet" else ""
        upd(r["id"], progress=st.get("progress") or 0,
            detail=f"{(st.get('progress') or 0) * 100:.0f}% · {st.get('message') or st['state']}{extra}" +
                   (f" · {int(eta) // 60} min left" if isinstance(eta, (int, float)) and eta > 0 else ""))
        return
    upd(r["id"], status="importing", progress=1, detail="Importing", download_path=core.map_path(st["path"] or "", clients.host_of(ccfg)))
    rel = core.import_files(r["kind"], r, st["path"], host=clients.host_of(ccfg), replace=bool(r.get("replace")))
    upd(r["id"], rel=rel, detail="Waiting for Audiobookshelf")
    iid = core.abs_attach(r["kind"], r, rel, narrators=r.get("torrent_narrators"))
    try:
        client.finished(r.get("download_id"))           # usenet: remove the job; torrents keep seeding
    except Exception as e:
        log(f"#{r['id']} {r['title']}: imported, but couldn't clean up in {client.name}: {e}")
    upd(r["id"], status="done", abs_id=iid, progress=1, replace=0, detail=f"In Audiobookshelf: {rel}")
    hist(r, "imported", rel)
    log(f"#{r['id']} {r['title']}: imported -> {rel}")
    lib["refresh_due"] = True
    state.pop("calendar", None)
    auto_kindle(r)


def auto_kindle(r):
    """Ebook requests go straight to the requester's Kindle if they asked for that."""
    if r["kind"] != "ebook" or not r.get("user_id"):
        return
    u = q("SELECT * FROM users WHERE id=?", r["user_id"])
    if u and json.loads(u[0].get("notify") or "{}").get("kindle_auto"):
        def go():
            time.sleep(90)                                   # let Audiobookshelf finish scanning the new folder
            try:
                send_to_kindle(u[0], r["asin"])
            except Exception as e:
                log(f"auto Send to Kindle for {u[0]['username']}: {e}")
        threading.Thread(target=go, daemon=True).start()


def run_monitors(force_id=None):
    today = datetime.date.today().isoformat()
    for m in q("SELECT * FROM monitors"):
        if force_id is None and time.time() - m["last_check"] < MONITOR_EVERY:
            continue
        if force_id is not None and m["id"] != force_id:
            continue
        user = (q("SELECT * FROM users WHERE id=?", m["user_id"]) or [None])[0]
        kinds = json.loads(m["kinds"] or '["audiobook"]')
        try:
            if m["type"] == "series":
                books = catalog.series(m["key"])["books"]
            else:
                since = datetime.date.fromtimestamp(m["created"]).isoformat()
                books = [b for b in catalog.author_books(m["name"]) if b["release"] >= since or b["release"] > today]
            added = 0
            for b in books:
                for kind in kinds:
                    if add_request(b, kind, user, by_monitor=True):
                        added += 1
            q("UPDATE monitors SET last_check=? WHERE id=?", time.time(), m["id"])
            if added:
                log(f"monitor {m['name']}: {added} new request(s)")
        except Exception as e:
            log(f"monitor {m['name']}: {e}")


def last_backup_time():
    b = system.backups()
    return b[0]["at"] if b else 0


def system_tasks(now):
    """Scheduled backups, the daily update check, health checks (with a message when something new breaks)
    and emptying the recycle bin of replaced books."""
    if now - state.get("last_recycle", 0) > 6 * 3600:
        state["last_recycle"] = now
        try:
            n = core.empty_recycle()
            if n:
                log(f"recycle bin: removed {n} old replaced book folder(s)")
        except Exception as e:
            log(f"recycle bin: {e}")
    if config.get("backup.enabled") and now - last_backup_time() > float(config.get("backup.interval_hours") or 24) * 3600:
        try:
            log(f"backup created: {system.create_backup(db)}")
        except Exception as e:
            log(f"backup failed: {e}")
    if config.get("general.check_updates") and now - state["last_update_check"] > 86400:
        state["last_update_check"] = now
        try:
            state["update"] = system.check_update(VERSION)
            if state["update"]:
                log(f"update available: Bookarr {state['update']['version']}")
                notify.system_event("on_update", f"Bookarr {state['update']['version']} is available",
                                    f"You're on {VERSION}. {state['update']['url']}", once_key="update:" + state["update"]["version"])
        except Exception as e:
            log(f"update check failed: {e}")
    if now - state["last_health"] > 300:
        state["last_health"] = now
        state["health"] = system.checks(state, lib, indexers, clients, last_backup_time())
        for h in state["health"]:
            if h["level"] == "error":
                notify.system_event("on_health", f"Bookarr: {h['source']}", h["message"], once_key="health:" + h["message"][:80])


def sync_lists(force_id=None):
    """Request new books from import lists. Each list item is remembered, so removing a request doesn't bring it back."""
    for cfg in lists.configured():
        if force_id and cfg["id"] != force_id:
            continue
        due = state.setdefault("list_checked", {}).get(cfg["id"], 0) + float(cfg.get("interval_hours") or 6) * 3600
        if not force_id and time.time() < due:
            continue
        state["list_checked"][cfg["id"]] = time.time()
        try:
            items = lists.get(cfg).items()
        except Exception as e:
            log(f"list {cfg.get('name')}: {e}")
            state.setdefault("list_errors", {})[cfg["id"]] = (str(e)[:200], time.time())
            continue
        state.setdefault("list_errors", {}).pop(cfg["id"], None)
        seen = {r["key"] for r in q("SELECT key FROM list_items WHERE list_id=?", cfg["id"])}
        added = 0
        for it in items[:300]:
            if it["key"] in seen:
                continue
            book = lists.match(it, catalog.search)
            status = "no match"
            if book:
                status = "already have it"
                for kind in lists.kinds(cfg):
                    if kind == "ebook" and not config.get("audiobookshelf.library_ebook"):
                        continue
                    rid = add_request(book, kind, {"id": None, "username": f"List: {cfg.get('name')}"}, by_monitor=True)
                    if rid:
                        added += 1
                        status = "requested"
            q("INSERT OR REPLACE INTO list_items VALUES (?,?,?,?,?,?,?)", cfg["id"], it["key"], it["title"], it["author"],
              book["asin"] if book else None, status, time.time())
        if added:
            log(f"list {cfg.get('name')}: requested {added} new book(s)")


def calendar(days_back=14, days_ahead=400):
    """Releases from monitored series and authors, plus upcoming requests. Cached for an hour."""
    c = state.get("calendar")
    if c and time.time() - c["at"] < 3600:
        return c["items"]
    today = datetime.date.today()
    lo, hi = (today - datetime.timedelta(days=days_back)).isoformat(), (today + datetime.timedelta(days=days_ahead)).isoformat()
    found = {}

    def add(b, why):
        rel = b.get("release") or ""
        if lo <= rel <= hi and b.get("asin") and b["asin"] not in found:
            found[b["asin"]] = {k: b.get(k) for k in ("asin", "title", "author", "cover", "series", "series_seq", "release", "minutes")} | {"why": why}
    for m in q("SELECT * FROM monitors"):
        try:
            books = catalog.series(m["key"])["books"] if m["type"] == "series" else catalog.author_books(m["name"])
            for b in books:
                add(b, f"Monitoring {m['name']}")
        except Exception as e:
            log(f"calendar: {m['name']}: {e}")
    for r in q("SELECT * FROM requests WHERE release IS NOT NULL AND status NOT IN ('cancelled','declined')"):
        add(dict(r), "Requested")
    items = sorted(annotate(list(found.values())), key=lambda b: b["release"])
    state["calendar"] = {"at": time.time(), "items": items}
    return items


def ical(items):
    def esc_ics(t):
        return str(t or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Bookarr//Calendar//EN", "X-WR-CALNAME:Bookarr", "CALSCALE:GREGORIAN"]
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    for b in items:
        d = b["release"].replace("-", "")
        end = (datetime.date.fromisoformat(b["release"]) + datetime.timedelta(days=1)).strftime("%Y%m%d")
        desc = f"{b.get('author') or ''}" + (f" · {b['series']} #{b['series_seq']}" if b.get("series") else "")
        lines += ["BEGIN:VEVENT", f"UID:{b['asin']}@bookarr", f"DTSTAMP:{stamp}", f"DTSTART;VALUE=DATE:{d}", f"DTEND;VALUE=DATE:{end}",
                  f"SUMMARY:{esc_ics(b['title'])}", f"DESCRIPTION:{esc_ics(desc)}", "TRANSP:TRANSPARENT", "END:VEVENT"]
    lines.append("END:VCALENDAR")
    return ("\r\n".join(lines) + "\r\n").encode()


def ebook_file(asin):
    """The ebook file for a book in the library, as Bookarr sees it (for Send to Kindle)."""
    b = catalog.book(asin)
    it = abs_item("ebook", b) if b else None
    if not it:
        return None
    lib_id = config.get("audiobookshelf.library_ebook")
    full = core.abs_call("GET", f"/api/items/{it['id']}?expanded=1")
    folders = core.abs_call("GET", f"/api/libraries/{lib_id}")["folders"] if lib_id else []
    path = full.get("path") or ""
    for f in folders:
        root = f["fullPath"].rstrip("/")
        if path == root or path.startswith(root + "/"):
            local = Path(config.get("media.library_ebook")) / path[len(root):].lstrip("/")
            prefs = [".epub", ".pdf", ".docx", ".txt"]              # what Kindle email accepts
            files = sorted((p for p in ([local] if local.is_file() else local.glob("*")) if p.suffix.lower() in prefs),
                           key=lambda p: prefs.index(p.suffix.lower()))
            return files[0] if files else None
    return None


KINDLE_SENDS = collections.defaultdict(list)


def send_to_kindle(user, asin):
    from email.message import EmailMessage
    sent = [t for t in KINDLE_SENDS[user["id"]] if time.time() - t < 86400]
    KINDLE_SENDS[user["id"]] = sent
    if len(sent) >= 25:
        raise RuntimeError("that's 25 books sent to Kindle today; try again tomorrow")
    to = json.loads(user.get("notify") or "{}").get("kindle")
    conn = notify.email_connection()
    if not to:
        raise RuntimeError("add your Kindle email address under your avatar, Notifications")
    if not conn:
        raise RuntimeError("your admin hasn't set up an email connection (Settings, Connect)")
    f = ebook_file(asin)
    if not f:
        raise RuntimeError("no EPUB or PDF of this book in the library (Kindle doesn't accept AZW3 or MOBI by email)")
    if f.stat().st_size > 48 * 1024 * 1024:
        raise RuntimeError("that file is over Amazon's 50 MB email limit")
    m = EmailMessage()
    m["Subject"], m["From"], m["To"] = f.stem, conn.get("sender") or conn.get("username"), to
    m.set_content("Sent from Bookarr.")
    m.add_attachment(f.read_bytes(), maintype="application", subtype="epub+zip" if f.suffix.lower() == ".epub" else "octet-stream",
                     filename=f.name)
    notify.send_email(conn, m)
    KINDLE_SENDS[user["id"]].append(time.time())
    log(f"sent {f.name} to {user['username']}'s Kindle")
    return f.name


def housekeeping():
    now = time.time()
    system_tasks(now)
    try:
        sync_lists()
    except Exception as e:
        log(f"lists: {e}")
    try:
        rss_sync()
    except Exception as e:
        log(f"RSS sync: {e}")
    q("DELETE FROM sessions WHERE created<?", now - SESSION_DAYS * 86400)
    if (now - lib["built"] > DISCOVER_EVERY or lib.get("refresh_due")) and not lib["building"] and config.ready()["audiobookshelf"]:
        threading.Thread(target=build_library, daemon=True).start()
    mam = indexers.mam()
    if not mam:
        return
    if mam.get("keepalive", True) and now - state["last_keepalive"] > KEEPALIVE:
        state["last_keepalive"] = now
        try:
            state["keepalive"] = core.mam_keepalive()
        except Exception as e:
            state["keepalive"] = {"Success": False, "msg": str(e)}
        log(f"MAM IP check: {state['keepalive'].get('msg')} {state['keepalive'].get('ip', '')}")
    if now - state["last_user"] > 900:
        state["last_user"] = now
        try:
            state["mam"] = core.mam_user()
            vs = vip_settings()
            r_now = core.mam_ratio(state["mam"])
            if vs["ratio_guard"] and r_now is not None and r_now < vs["ratio_min"]:
                try_buy_upload(f"ratio {r_now} under your minimum of {vs['ratio_min']}")
            if vip_settings()["vip_keep_topped"]:
                active, left = core.vip_active(state["mam"])
                if left is not None and left < 7 * 86400:   # MAM needs room for at least 7 days
                    try_buy_vip("keeping VIP topped up")
        except Exception as e:
            state["mam"] = {"error": str(e)}


def worker():
    while True:
        if not config.get("setup_complete"):
            time.sleep(5)
            continue
        try:
            housekeeping()
            if lib["built"]:
                run_monitors()
            now = time.time()
            today = datetime.date.today().isoformat()
            q("UPDATE requests SET status='searching', detail='Searching' WHERE status='wanted' AND next_try<?", now)
            q("UPDATE requests SET status='ready' WHERE status='waiting' AND next_try<?", now)
            q("UPDATE requests SET status='searching', detail='Released, searching' WHERE status='upcoming' AND (release IS NULL OR release<=?)", today)
            for r in q(f"SELECT * FROM requests WHERE status IN {ACTIVE} ORDER BY id"):
                try:
                    {"searching": step_search, "ready": step_download}.get(r["status"], step_progress)(r)
                except Exception as e:
                    traceback.print_exc()
                    if r.get("client_id") and r["status"] in ("downloading", "importing") and "import" not in str(e).lower():
                        state["clients"][r["client_id"]] = str(e)[:200]
                    if r["status"] == "importing":
                        upd(r["id"], status="failed", detail=f"Import failed: {e}")
                        hist(r, "failed", str(e))
                    else:
                        upd(r["id"], detail=f"Problem: {e} (will retry)")
                    log(f"#{r['id']} {r['title']}: {e}")
        except Exception as e:
            traceback.print_exc()
            log(f"worker: {e}")
        time.sleep(20)


# ---------------------------------------------------------------- HTTP



def hash_password(pw, salt=None):
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 240000)
    return f"pbkdf2_sha256$240000${salt}${dk.hex()}"


DUMMY_HASH = None   # set below, used to keep sign in timing equal for unknown usernames


def tok_hash(tok):
    return hashlib.sha256(tok.encode()).hexdigest()


def check_password(pw, stored):
    try:
        _, iters, salt, digest = (stored or "").split("$")
        dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), int(iters))
        return secrets.compare_digest(dk.hex(), digest)
    except ValueError:
        return False


def ensure_library():
    if config.ready()["audiobookshelf"] and not lib["built"] and not lib["building"]:
        threading.Thread(target=build_library, daemon=True).start()


def monitored(type_, key):
    m = q("SELECT id, kinds FROM monitors WHERE type=? AND key=?", type_, key)
    return {"id": m[0]["id"], "kinds": json.loads(m[0]["kinds"])} if m else None


def new_user_defaults():
    return (json.dumps(config.get("users.default_perms") or DEFAULT_PERMS), int(config.get("users.default_quota_limit") or 0),
            int(config.get("users.default_quota_days") or 7))


# Settings the UI may change, and how to coerce each value (anything else in a POST is ignored).
def _bool(v): return bool(v) if not isinstance(v, str) else v.lower() in ("1", "true", "yes", "on")
def _str(v): return str(v or "").strip()
def _url(v): return _str(v).rstrip("/")
def _float(v): return float(v)
def _int(v): return int(float(v))
def _list(v): return [str(x).strip() for x in (v if isinstance(v, list) else str(v).split(",")) if str(x).strip()]
def _maps(v): return [{"host": _str(m.get("host")).lower(), "remote": _str(m.get("remote")).rstrip("/"), "local": _str(m.get("local")).rstrip("/")}
                      for m in (v or []) if isinstance(m, dict) and m.get("remote") and m.get("local")]
EDITABLE = {
    "general": {"app_url": _url, "audible_region": _str, "fallback_regions": _list, "check_updates": _bool},
    "backup": {"enabled": _bool, "interval_hours": lambda v: max(1, _int(v)), "keep": lambda v: max(1, min(100, _int(v)))},
    "audiobookshelf": {"url": _url, "token": _str, "public_url": _url, "library_audiobook": _str, "library_ebook": _str},
    "indexer_options": {"minimum_age": _int, "retention": _int, "maximum_size": _int, "rss_interval": lambda v: max(0, _int(v))},
    "profile": {"allowed_audio": _list, "allowed_ebook": _list, "min_kbps": _int, "max_kbps": _int, "must_contain": _list,
                "must_not_contain": _list, "preferred_words": _list, "preferred_narrators": _list},
    "plex": {"enabled": _bool, "url": _url},
    "oidc": {"enabled": _bool, "name": _str, "issuer": _url, "client_id": _str, "client_secret": str, "scopes": _str,
             "username_claim": _str, "allowed_group": _str, "admin_group": _str, "auto_create": _bool},
    "media": {"library_audiobook": _str, "library_ebook": _str, "link_mode": _str, "path_mappings": _maps,
              "recycle_bin": _str, "recycle_days": lambda v: max(0, _int(v)), "ebook_copy_folder": _str, "merge_authors": _bool,
              "folder_series": _str, "folder_standalone": _str, "file_multi": _str, "file_single": _str},
    "rules": {"auto_score": _float, "review_score": _float, "clear_match": _bool, "retry_hours": _float,
              "audio_formats": _list, "ebook_formats": _list, "language": _str, "unsat_margin": _int, "chapter_lookup": _bool,
              "protocol": lambda v: v if v in ("torrent", "usenet", "best") else "torrent"},
    "vip": {"vip_on_demand": _bool, "vip_keep_topped": _bool, "use_wedges": _bool, "ratio_guard": _bool,
            "ratio_min": _float, "points_floor": _int},
    "users": {"default_perms": lambda v: [x for x in _list(v) if x in PERMS], "default_quota_limit": _int, "default_quota_days": _int},
}


LISTS = {"indexers": indexers, "download_clients": clients, "notifications": notify, "import_lists": lists}


def clean_item(listname, item, saved=None):
    """One indexer or download client from the UI, checked against its implementation's fields.
    Secret fields left as the mask keep their saved value."""
    mod = LISTS[listname]
    impl = item.get("implementation")
    if impl not in mod.IMPLEMENTATIONS:
        raise ValueError(f"unknown {listname[:-1].replace('_', ' ')} type {impl!r}")
    saved = saved if saved is not None else next((x for x in config.get(listname) or [] if x.get("id") == item.get("id")), {})
    out = {"id": item.get("id") if saved else mod.new_id(), "implementation": impl}
    for f in mod.schema()[impl]["fields"]:
        k, typ, v = f["key"], f["type"], item.get(f["key"], f["default"])
        if typ == "password" and v == config.MASK:
            v = saved.get(k, "")
        elif typ == "bool":
            v = _bool(v)
        elif typ == "number":
            v = _int(v or 0)
        else:
            v = _url(v) if k == "url" else _str(v)
        out[k] = v
    out["name"] = out.get("name") or mod.IMPLEMENTATIONS[impl]["label"]
    for k, v in (saved or {}).items():
        if k.startswith("prowlarr_"):            # bookkeeping for Prowlarr app sync: keep it when the item is edited here
            out[k] = v
    if out.get("url") and not re.match(r"https?://", out["url"]):
        raise ValueError(f"{out['name']}: URL must start with http:// or https://")
    if impl == "myanonamouse" and not out.get("session"):
        raise ValueError("MyAnonamouse needs a session (mam_id)")
    return out


def clean_settings(body):
    out = {}
    for listname in LISTS:
        if isinstance(body.get(listname), list):
            out[listname] = [clean_item(listname, x) for x in body[listname] if isinstance(x, dict)]
    for section, fields in EDITABLE.items():
        for key, conv in fields.items():
            if isinstance(body.get(section), dict) and key in body[section]:
                val = body[section][key]
                if val == config.MASK:
                    continue
                out.setdefault(section, {})[key] = conv(val)
    if out.get("media", {}).get("link_mode") not in (None, "hardlink", "copy"):
        raise ValueError("link mode must be hardlink or copy")
    if "plex" in out and "url" in out["plex"] and out["plex"]["url"] != config.get("plex.url"):
        out["plex"]["machine_id"] = ""          # new server: look its id up again
    return out


def pick(body, path):
    """A value from a test request, falling back to the saved one when the UI sent the mask."""
    section, key = path.split(".")
    v = (body.get(section) or {}).get(key)
    return config.get(path) if v in (None, config.MASK) else v


def test_service(name, body):
    try:
        if name == "audiobookshelf":
            libs = core.abs_call("GET", "/api/libraries", url=pick(body, "audiobookshelf.url"), token=pick(body, "audiobookshelf.token"))
            return {"ok": True, "message": f"Connected. {len(libs['libraries'])} libraries found.",
                    "libraries": [{"id": l["id"], "name": l["name"], "mediaType": l["mediaType"],
                                   "folders": [f["fullPath"] for f in l["folders"]]} for l in libs["libraries"]]}
        if name in ("indexer", "download_client", "notification", "import_list"):
            listname = name + "s"
            cfg = clean_item(listname, body.get("item") or {})
            return {"ok": True, "message": LISTS[listname].get(cfg).test()}
        if name == "oidc":
            return {"ok": True, "message": oidc.test({"issuer": pick(body, "oidc.issuer")})}
        if name == "plex":
            mid = plexauth.identity(pick(body, "plex.url"))
            return {"ok": True, "message": f"Found Plex server {mid[:8]}…"}
        if name == "paths":
            out = []
            for kind in KINDS:
                p = Path((body.get("media") or {}).get(f"library_{kind}") or config.get(f"media.library_{kind}"))
                ok = p.is_dir() and os.access(p, os.W_OK)
                out.append(f"{kind} library {p}: {'ok' if ok else 'not found or not writable'}")
            return {"ok": all("ok" in x.split(": ")[-1] for x in out), "message": " · ".join(out)}
    except Exception as e:
        return {"ok": False, "message": str(e)[:300]}
    return {"ok": False, "message": "unknown service"}


# Inline script/style are needed by the single-file UI; everything else is locked to this origin.
# Covers come from Audible's CDN and avatars from Plex, hence https: images.
CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' https: data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
       "form-action 'self'; object-src 'none'")
LOGIN_FAILS = collections.defaultdict(list)   # username -> failure times
PINS = {}                                     # Plex pin id -> (browser nonce, created)


DUMMY_HASH = hash_password(secrets.token_hex(8))


class Handler(BaseHTTPRequestHandler):
    server_version = "Bookarr"
    sys_version = ""
    timeout = 60          # drop clients that stall mid-request

    def log_message(self, *a):
        pass

    def send(self, obj, code=200, ctype="application/json", headers=None):
        body = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.send_header("Content-Security-Policy", CSP)
        if self.https():
            self.send_header("Strict-Transport-Security", "max-age=31536000")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        limit = 60 * 1024 * 1024 if urlparse(self.path).path == "/api/system/restore" else MAX_BODY
        if n < 0 or n > limit:
            raise ValueError("request too large")
        return json.loads(self.rfile.read(n) or b"{}")

    def external(self):
        """Came in through a reverse proxy or tunnel rather than straight from the LAN."""
        return bool(self.headers.get("CF-Connecting-IP") or self.headers.get("X-Forwarded-For"))

    def https(self):
        return (self.headers.get("X-Forwarded-Proto") or "").lower() == "https" or "https" in self.headers.get("CF-Visitor", "")

    def session_token(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "bk_session" and v:
                return v
        return None

    def user(self):
        key = self.headers.get("X-Api-Key")
        if key and not self.external() and secrets.compare_digest(key, config.get("api_key") or ""):
            return {"id": 0, "username": "api", "admin": 1, "auto_approve": 1}
        tok = self.session_token()
        if tok:
            rows = q("SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token=? AND s.created>?",
                     tok_hash(tok), time.time() - SESSION_DAYS * 86400)
            if rows:
                return rows[0]
        return None

    def start_session(self, uid, username):
        tok = secrets.token_urlsafe(32)
        q("INSERT INTO sessions VALUES (?,?,?)", tok_hash(tok), uid, time.time())
        log(f"{username} signed in")
        secure = "; Secure" if self.https() else ""
        return {"Set-Cookie": f"bk_session={tok}; Path=/; HttpOnly; SameSite=Lax; Max-Age={SESSION_DAYS * 86400}{secure}"}

    def static(self, p):
        name = {"/sw.js": "sw.js", "/manifest.webmanifest": "manifest.webmanifest", "/favicon.ico": "favicon.png"}.get(p, p[len("/static/"):])
        f = STATIC / name
        if "/" in name or not f.is_file():
            return self.send({"error": "not found"}, 404)
        ctype = {".png": "image/png", ".js": "text/javascript", ".webmanifest": "application/manifest+json"}.get(f.suffix, "application/octet-stream")
        extra = {"Service-Worker-Allowed": "/"} if name == "sw.js" else {"Cache-Control": "max-age=86400"}
        return self.send(f.read_bytes(), ctype=ctype, headers=extra)

    # ------------------------------------------------ first-run setup (no account exists yet)
    def first_run(self, method, p, body):
        if config.get("setup_complete"):
            return self.send({"error": "setup is already complete"}, 403)
        has_admin = bool(q("SELECT id FROM users WHERE admin=1"))
        u = self.user()
        is_admin = bool(u and u["admin"])
        # Before an admin exists only the status and "create admin" calls work; after that, everything
        # needs the admin's session (no settings changes or test calls from strangers mid-setup).
        if p == "/api/setup/status" and has_admin and not is_admin:
            return self.send({"setup": True, "version": VERSION, "has_admin": True, "signed_in": False})
        if p not in ("/api/setup/status", "/api/setup/admin") and not is_admin:
            return self.send({"error": "create or sign in to the admin account first"}, 401)
        if p == "/api/setup/status":
            if not has_admin:
                return self.send({"setup": True, "version": VERSION, "has_admin": False, "signed_in": False})
            return self.send({"setup": True, "version": VERSION, "settings": config.public(), "ready": config.ready(),
                              "has_admin": True, "signed_in": True})
        if p == "/api/setup/schema":
            return self.send({"indexers": indexers.schema(), "download_clients": clients.schema()})
        if p.startswith("/api/setup/test/") and method == "POST":
            return self.send(test_service(p.rsplit("/", 1)[1], body))
        if p == "/api/setup/admin" and method == "POST":
            if q("SELECT id FROM users WHERE admin=1"):
                return self.send({"error": "an admin already exists"}, 409)
            name, pw = _str(body.get("username")), body.get("password") or ""
            if len(name) < 2 or len(pw) < 8:
                return self.send({"error": "username of 2+ characters and a password of 8+ characters please"}, 400)
            q("INSERT INTO users (plex_id, username, admin, auto_approve, created, perms, quota_limit, quota_days, password_hash, local) VALUES (?,?,?,?,?,?,?,?,?,1)",
              "local:" + name.lower(), name, 1, 1, time.time(), json.dumps(list(PERMS)), 0, 7, hash_password(pw))
            uid = q("SELECT id FROM users WHERE plex_id=?", "local:" + name.lower())[0]["id"]
            return self.send({"ok": True}, headers=self.start_session(uid, name))
        if p == "/api/setup/save" and method == "POST":
            if not q("SELECT id FROM users WHERE admin=1"):
                return self.send({"error": "create the admin account first"}, 400)
            try:
                config.update(clean_settings(body))
            except (ValueError, TypeError) as e:
                return self.send({"error": f"invalid setting: {e}"}, 400)
            return self.send({"ok": True, "ready": config.ready()})
        if p == "/api/setup/finish" and method == "POST":
            u = self.user()
            if not u or not u["admin"]:
                return self.send({"error": "sign in as the admin first"}, 401)
            missing = [k.replace("_", " ") for k, v in config.ready().items() if not v and k in ("audiobookshelf", "download_clients")]
            if missing:
                return self.send({"error": "still to set up: " + ", ".join(missing)}, 400)
            config.update({"setup_complete": True})
            lib["refresh_due"] = True
            log("setup complete")
            return self.send({"ok": True})
        return self.send({"error": "not found"}, 404)

    def route(self, method):
        u = urlparse(self.path)
        p = u.path
        qs = {k: v[0] for k, v in parse_qs(u.query).items()}
        if method == "GET" and p == "/":
            return self.send(PAGE.read_bytes(), ctype="text/html; charset=utf-8")
        if method == "GET" and p == "/calendar.ics":
            tok = qs.get("token") or ""
            rows = q("SELECT id FROM users WHERE ical_token=?", tok_hash(tok)) if 16 <= len(tok) <= 64 else []
            if not rows:
                return self.send({"error": "unknown calendar link"}, 404)
            return self.send(ical(calendar()), ctype="text/calendar; charset=utf-8", headers={"Cache-Control": "max-age=3600"})
        if method == "GET" and p in ("/health", "/api/health"):
            return self.send({"status": "ok", "version": VERSION, "setup_complete": bool(config.get("setup_complete"))})
        if method == "GET" and (p.startswith("/static/") or p in ("/sw.js", "/manifest.webmanifest", "/favicon.ico")):
            return self.static(p)
        if method in ("POST", "PUT"):
            if not (self.headers.get("Content-Type") or "").startswith("application/json"):
                return self.send({"error": "expected JSON"}, 415)
            origin = self.headers.get("Origin")
            if origin and urlparse(origin).netloc != (self.headers.get("X-Forwarded-Host") or self.headers.get("Host")):
                return self.send({"error": "cross-site request refused"}, 403)
        try:
            body = self.body() if method in ("POST", "PUT") else {}
        except (ValueError, UnicodeDecodeError) as e:
            return self.send({"error": "request too large" if "large" in str(e) else "invalid JSON"},
                             413 if "large" in str(e) else 400)
        if not isinstance(body, dict):
            return self.send({"error": "invalid JSON"}, 400)
        if method in ("PUT", "DELETE") and not p.startswith("/api/v1/"):
            return self.send({"error": "not found"}, 404)
        if p.startswith("/api/setup/"):
            return self.first_run(method, p, body)
        if p.startswith("/api/auth/"):
            return self.auth(method, p, qs, body)
        if not config.get("setup_complete"):
            return self.send({"error": "setup", "setup": True}, 409)
        user = self.user()
        if not user:
            return self.send({"error": "sign in"}, 401)
        admin = bool(user["admin"])
        manage = can(user, "manage")
        parts = p.strip("/").split("/")
        if p.startswith("/api/v1/"):                       # Prowlarr app sync (Readarr compatible)
            if not admin:
                return self.send({"message": "Unauthorized"}, 401)
            code, out = compat.handle(method, parts, body, indexers.new_id)
            if method != "GET" and code < 300:
                log(f"Prowlarr: {method} {'/'.join(parts[2:])}")
            return self.send(out, code)
        ensure_library()

        if method == "GET":
            if p.startswith(("/img/", "/api/book/", "/api/series/")) and len(parts) >= 3:
                ok = ID_RE.match(parts[2]) if p.startswith("/img/") else ASIN_RE.match(parts[2])
                if not ok or len(parts) != 3:
                    return self.send({"error": "bad id"}, 400)
            if p == "/api/me":
                return self.send({k: user.get(k) for k in ("id", "username", "admin")} | {"thumb": user.get("thumb") or "",
                                 "perms": sorted(perms_of(user)), "quota_limit": user.get("quota_limit") or 0,
                                 "quota_days": user.get("quota_days") or 7, "local": bool(user.get("local")),
                                 "version": VERSION, "ebooks": bool(config.get("audiobookshelf.library_ebook")),
                                 "health": [h for h in state["health"] if h["level"] == "error"] if admin else [],
                                 "update": state["update"]["version"] if admin and state["update"] else None})
            if p == "/api/discover":
                d = lib["discover"]
                return self.send({k: annotate(v) for k, v in d.items()} | {"ready": bool(lib["built"]),
                                 "recent": lib["recent"], "requests": recent_requests()})
            if p == "/api/search":
                return self.send(annotate(catalog.search(qs.get("q", ""))))
            if p.startswith("/api/book/"):
                b = catalog.book(parts[2])
                if not b:
                    return self.send({"error": "not found"}, 404)
                out = {"book": annotate([b])[0]}
                out["abs"] = {k: abs_link(abs_item(k, b)) for k in KINDS}
                if b.get("series_asin"):
                    s = catalog.series(b["series_asin"])
                    out["series"] = {"asin": s["asin"], "title": s["title"], "books": annotate(s["books"]),
                                     "monitor": monitored("series", s["asin"])}
                out["more"] = annotate([x for x in catalog.author_books(b["author"])[:18] if x["asin"] != b["asin"]])
                return self.send(out)
            if p.startswith("/api/series/"):
                s = catalog.series(parts[2])
                return self.send({"asin": s["asin"], "title": s["title"], "books": annotate(s["books"]),
                                  "monitor": monitored("series", s["asin"])})
            if p == "/api/author":
                name = qs.get("name", "")
                a = next((x for x in lib["authors"] if x["name"].lower() == name.lower()), None)
                bio = ""
                if a:
                    try:
                        bio = core.abs_call("GET", f"/api/authors/{a['id']}").get("description") or ""
                    except Exception:
                        pass
                return self.send({"name": name, "abs": a, "bio": bio, "books": annotate(catalog.author_books(name)),
                                  "monitor": monitored("author", name.lower())})
            if p == "/api/library":
                return self.send({"authors": lib["authors"], "series": lib["series"], "ready": bool(lib["built"])})
            if p.startswith("/img/cover/"):
                data, ctype = core.abs_raw(f"/api/items/{parts[2]}/cover?width=400")
                return self.send(data, ctype=ctype, headers={"Cache-Control": "max-age=86400"})
            if p.startswith("/img/author/"):
                data, ctype = core.abs_raw(f"/api/authors/{parts[2]}/image?width=300")
                return self.send(data, ctype=ctype, headers={"Cache-Control": "max-age=86400"})
            if p == "/api/users" and admin:
                return self.send(q("""SELECT u.id, u.username, u.thumb, u.admin, u.perms, u.quota_limit, u.quota_days, u.created, u.local,
                                      (SELECT count(*) FROM requests r WHERE r.user_id=u.id) AS requests
                                      FROM users u ORDER BY u.username"""))
            if p == "/api/requests":
                where = "" if manage else f"WHERE r.user_id={int(user['id'])}"
                rows = q(f"SELECT r.*, u.thumb AS user_thumb FROM requests r LEFT JOIN users u ON u.id=r.user_id {where} ORDER BY r.id DESC LIMIT 300")
                return self.send([public_row(r, manage) for r in rows])
            if p == "/api/activity" and manage:
                queue = q("SELECT * FROM requests WHERE status IN ('searching','ready','downloading','importing','waiting') ORDER BY id")
                names = {c["id"]: c.get("name") for c in config.get("download_clients") or []}
                return self.send({"queue": [public_row(r) | {"client_name": names.get(r.get("client_id"), "")} for r in queue],
                                  "history": q("SELECT * FROM history ORDER BY id DESC LIMIT 200"),
                                  "blocklist": q("SELECT key, title, indexer, reason, at FROM release_blocklist ORDER BY at DESC")})
            if p == "/api/wanted" and manage:
                rows = q("SELECT * FROM requests WHERE status IN ('wanted','review','upcoming','failed','pending') ORDER BY status, id DESC")
                return self.send({"requests": [public_row(r) for r in rows], "monitors": q("SELECT * FROM monitors ORDER BY name")})
            if p == "/api/status" and admin:
                return self.send({"mam": state["mam"], "keepalive": state["keepalive"], "clients": state["clients"],
                                  "ready": config.ready(), "log": list(log_lines)[-120:], "library_built": lib["built"],
                                  "version": VERSION})
            if p == "/api/schema" and admin:
                return self.send({"indexers": indexers.schema(), "download_clients": clients.schema(), "notifications": notify.schema(),
                                  "import_lists": lists.schema(), "events": notify.EVENTS})
            if p == "/api/system/status" and admin:
                return self.send({"version": VERSION, "health": state["health"], "backups": system.backups(),
                                  "update": state["update"], "last_update_check": state["last_update_check"],
                                  "started": state["started"], "library_built": lib["built"],
                                  "api_key_hint": (config.get("api_key") or "")[:4] + "…"})
            if p == "/api/system/apikey" and admin and not self.external():
                return self.send({"api_key": config.get("api_key")})
            if p.startswith("/api/system/backup/") and admin:
                try:
                    f = system.backup_path(p.rsplit("/", 1)[1])
                except (ValueError, FileNotFoundError):
                    return self.send({"error": "not found"}, 404)
                return self.send(f.read_bytes(), ctype="application/zip",
                                 headers={"Content-Disposition": f'attachment; filename="{f.name}"', "Cache-Control": "no-store"})
            if p == "/api/me/notify":
                return self.send(json.loads(user.get("notify") or "{}"))
            if p == "/api/calendar":
                return self.send({"items": calendar()})
            if p == "/api/lists/items" and admin:
                return self.send(q("SELECT * FROM list_items ORDER BY at DESC LIMIT 500"))
            if p == "/api/issues":
                where = "" if manage else f"WHERE user_id={int(user['id'])}"
                return self.send({"issues": q(f"SELECT * FROM issues {where} ORDER BY status='resolved', id DESC LIMIT 300"),
                                  "types": ISSUE_TYPES})
            if len(parts) == 4 and parts[:2] == ["api", "requests"] and parts[3] == "files" and manage:
                rid = int(parts[2])
                rows = q("SELECT * FROM requests WHERE id=?", rid)
                if not rows:
                    return self.send({"error": "not found"}, 404)
                path = qs.get("path") or rows[0].get("download_path") or ""
                if not path:
                    return self.send({"path": "", "files": [], "error": "Bookarr doesn't know where this download is. Type its folder."})
                try:
                    core.check_source(path)
                    core.check_media_root(path)
                    src = Path(path)
                    if not src.exists():
                        return self.send({"path": path, "files": [], "error": "That folder doesn't exist inside the container."})
                    found = [src] if src.is_file() else sorted((x for x in src.rglob("*") if x.is_file()), key=lambda x: core.natkey(str(x)))[:500]
                except (RuntimeError, OSError) as e:
                    return self.send({"path": path, "files": [], "error": str(e)})
                exts = core.AUDIO if rows[0]["kind"] == "audiobook" else set(core.ebook_prefs())
                return self.send({"path": path, "files": [{"name": f.name if src.is_file() else str(f.relative_to(src)),
                                                           "size": f.stat().st_size, "use": f.suffix.lower() in exts} for f in found]})
            if p == "/api/blocklist" and manage:
                return self.send(q("SELECT key, title, indexer, reason, at FROM release_blocklist ORDER BY at DESC"))
            if p == "/api/settings" and admin:
                return self.send({"settings": config.public(), "perm_names": PERMS, "ready": config.ready(),
                                  "api_key_hint": (config.get("api_key") or "")[:4] + "…"})

        if method == "POST":
            if p == "/api/request":
                try:
                    force = bool(body.get("replace")) and can(user, "manage")   # re-download a book you already have
                    asin = str((body.get("book") or {}).get("asin") or "")
                    book = catalog.book(asin) if ASIN_RE.match(asin) else None
                    if not book:
                        return self.send({"error": "unknown book"}, 400)
                    ids = [add_request(book, k, user, force=force) for k in body.get("kinds") or ["audiobook"]]
                except PermissionError as e:
                    return self.send({"error": str(e)}, 403)
                return self.send({"ids": [i for i in ids if i]})
            if p == "/api/monitor" and can(user, "monitor"):
                if body.get("type") not in ("series", "author") or not isinstance(body.get("name"), str) \
                        or not 0 < len(body["name"]) <= 200 or not isinstance(body.get("key"), str) \
                        or (body["type"] == "series" and not ASIN_RE.match(body["key"])):
                    return self.send({"error": "bad monitor"}, 400)
                kinds = json.dumps([k for k in (body.get("kinds") or ["audiobook"]) if k in KINDS] or ["audiobook"])
                key = body["key"] if body["type"] == "series" else body["key"].lower()
                q("INSERT OR REPLACE INTO monitors (type, key, name, kinds, user_id, created, last_check) VALUES (?,?,?,?,?,?,0)",
                  body["type"], key, body["name"], kinds, user["id"], time.time())
                mid = q("SELECT id FROM monitors WHERE type=? AND key=?", body["type"], key)[0]["id"]
                threading.Thread(target=run_monitors, kwargs={"force_id": mid}, daemon=True).start()
                return self.send({"ok": True, "id": mid})
            if len(parts) == 4 and parts[:2] == ["api", "monitors"] and parts[3] == "delete" and can(user, "monitor"):
                q("DELETE FROM monitors WHERE id=?", int(parts[2]))
                return self.send({"ok": True})
            if p == "/api/interactive" and manage:
                asin, kind = str(body.get("asin") or ""), body.get("kind") or "audiobook"
                book = catalog.book(asin) if ASIN_RE.match(asin) else None
                if not book or kind not in KINDS:
                    return self.send({"error": "unknown book"}, 400)
                rows = q("SELECT id FROM requests WHERE asin=? AND kind=? AND status NOT IN ('cancelled','declined') ORDER BY id DESC", asin, kind)
                rid = rows[0]["id"] if rows else add_request(book, kind, user, force=True, manual=True)
                if not rid:
                    return self.send({"error": "couldn't make a request for that book"}, 400)
                return self.send({"id": rid})
            if p == "/api/issues":
                asin, kind, typ = str(body.get("asin") or ""), body.get("kind") or "audiobook", body.get("type")
                book = catalog.book(asin) if ASIN_RE.match(asin) else None
                if not book or kind not in KINDS or typ not in ISSUE_TYPES:
                    return self.send({"error": "pick the book and what's wrong"}, 400)
                msg = _str(body.get("message"))[:1000]
                reqs = q("SELECT * FROM requests WHERE asin=? AND kind=? ORDER BY id DESC", asin, kind)
                q("""INSERT INTO issues (request_id, asin, kind, title, author, cover, type, message, user_id, username, status, created, updated)
                     VALUES (?,?,?,?,?,?,?,?,?,?,'open',?,?)""", reqs[0]["id"] if reqs else None, asin, kind, book["title"], book["author"],
                  book.get("cover"), typ, msg, user["id"], user["username"], time.time(), time.time())
                notify.book_event("issue", {"title": book["title"], "kind": kind, "asin": asin},
                                  f"{ISSUE_TYPES[typ]}" + (f": {msg}" if msg else ""), who=user["username"])
                log(f"problem reported by {user['username']}: {book['title']} ({kind}): {ISSUE_TYPES[typ]}")
                return self.send({"ok": True})
            if len(parts) == 4 and parts[:2] == ["api", "issues"] and parts[3] == "resolve" and manage:
                rows = q("SELECT * FROM issues WHERE id=?", int(parts[2]))
                if not rows:
                    return self.send({"error": "not found"}, 404)
                iss, action, note = rows[0], body.get("action"), _str(body.get("note"))[:500]
                if action == "redownload":
                    reqs = q("SELECT * FROM requests WHERE asin=? AND kind=? AND status NOT IN ('cancelled','declined') ORDER BY id DESC", iss["asin"], iss["kind"])
                    if reqs:
                        r = reqs[0]
                        if r.get("release_key"):
                            block(r, r["release_key"], f"problem reported: {ISSUE_TYPES.get(iss['type'], iss['type'])}")
                        upd(r["id"], status="searching", release_key=None, download_id=None, hash=None, progress=0, replace=1,
                            detail="Re-downloading: a problem was reported")
                        hist(r, "re-download", ISSUE_TYPES.get(iss["type"], ""))
                    else:
                        book = catalog.book(iss["asin"])
                        rid = add_request(book, iss["kind"], user, force=True) if book else None
                        if rid:
                            upd(rid, replace=1)
                    note = note or "Re-downloading a better copy"
                q("UPDATE issues SET status='resolved', resolution=?, resolved_by=?, updated=? WHERE id=?",
                  note or "Resolved", user["username"], time.time(), iss["id"])
                reporter = q("SELECT * FROM users WHERE id=?", iss["user_id"])
                if reporter and reporter[0]["id"] != user["id"]:
                    notify.book_event("issue resolved", {"title": iss["title"], "kind": iss["kind"], "asin": iss["asin"]},
                                      note or "Resolved", requester=reporter[0])
                return self.send({"ok": True})
            if len(parts) == 4 and parts[:2] == ["api", "requests"] and parts[3] in ("search", "import") and manage:
                rows = q("SELECT * FROM requests WHERE id=?", int(parts[2]))
                if not rows:
                    return self.send({"error": "not found"}, 404)
                r = rows[0]
                if parts[3] == "search":
                    ranked, errors = find_releases(r, keep_rejected=True)
                    ranked = ranked[:80]
                    fields = {"candidates": json.dumps(ranked)}
                    if r["status"] in ("searching", "wanted", "failed", "review", "upcoming", "waiting"):
                        fields.update(status="review", detail=f"Interactive search: {len([c for c in ranked if not c.get('rejected')])} releases")
                    upd(r["id"], **fields)
                    return self.send({"releases": public_row({"candidates": json.dumps(ranked)})["candidates"], "errors": errors})
                path, files = str(body.get("path") or ""), body.get("files") or []
                if not path or not isinstance(files, list) or not files:
                    return self.send({"error": "choose the files to import"}, 400)
                try:
                    core.check_media_root(path)
                    upd(r["id"], status="importing", detail="Manual import", download_path=path)
                    rel = core.import_files(r["kind"], r, path, only=[str(f) for f in files][:500], mapped=True, replace=bool(r.get("replace")))
                except (RuntimeError, OSError) as e:
                    upd(r["id"], status="failed", detail=f"Manual import failed: {e}")
                    return self.send({"error": str(e)}, 400)
                upd(r["id"], rel=rel, detail="Waiting for Audiobookshelf")
                hist(r, "manual import", rel)

                def attach():
                    try:
                        iid = core.abs_attach(r["kind"], r, rel, narrators=r.get("torrent_narrators"))
                        upd(r["id"], status="done", abs_id=iid, progress=1, replace=0, detail=f"In Audiobookshelf: {rel}")
                        hist(r, "imported", rel)
                        lib["refresh_due"] = True
                    except Exception as e:
                        upd(r["id"], status="failed", detail=f"Imported to {rel} but Audiobookshelf didn't pick it up: {e}")
                threading.Thread(target=attach, daemon=True).start()
                return self.send({"ok": True, "rel": rel})
            if len(parts) == 4 and parts[:2] == ["api", "requests"]:
                rid, action = int(parts[2]), parts[3]
                rows = q("SELECT * FROM requests WHERE id=?", rid)
                if not rows:
                    return self.send({"error": "not found"}, 404)
                r = rows[0]
                if not manage and (r["user_id"] != user["id"] or action not in ("cancel",)):
                    return self.send({"error": "not allowed"}, 403)
                if action == "cancel":
                    upd(rid, status="cancelled"); hist(r, "cancelled", f"by {user['username']}")
                elif action == "approve":
                    upd(rid, status="searching" if released(r) else "upcoming", detail="Approved")
                    hist(r, "approved", f"by {user['username']}")
                elif action == "decline":
                    upd(rid, status="declined", detail=f"Declined by {user['username']}"); hist(r, "declined", "")
                elif action == "retry":
                    upd(rid, status="searching", detail="Searching", next_try=0)
                elif action == "pick":
                    key = str(body.get("key") or (f"mam:{int(body['tid'])}" if body.get("tid") else ""))
                    c = next((c for c in json.loads(r["candidates"] or "[]")
                              if (c.get("key") or (f"mam:{c['tid']}" if c.get("tid") else "")) == key), None)   # pre-1.1 rows have no key
                    if c and (c.get("rejected") == "blocklisted" or str(c.get("rejected") or "").startswith("no ")):
                        return self.send({"error": f"can't grab that release: {c['rejected']}"}, 400)
                    if r["status"] == "done":
                        upd(rid, replace=1)                 # grabbing again for a book you have: replace the old copy
                    if c and not c.get("key"):
                        mam = indexers.mam()
                        c.update(key=key, protocol="torrent", indexer=mam["id"] if mam else "", release=c.get("title"))
                    if not c:
                        return self.send({"error": "that release isn't in the list any more"}, 400)
                    upd(rid, status="ready", release_key=key, protocol=c["protocol"], indexer_id=c.get("indexer"), tid=c.get("tid"),
                        torrent_title=c.get("release") or c.get("title"), torrent_narrators=", ".join(c.get("narrators") or []),
                        detail=f"Picked by hand: {describe(c)}")
                elif action == "block":
                    cands = json.loads(r["candidates"] or "[]")
                    c = next((c for c in cands if c.get("key") == r.get("release_key")), None) or r.get("release_key")
                    block(r, c, str(body.get("reason") or "blocked by hand")[:200])
                    ccfg = clients.by_id(r.get("client_id"))
                    if ccfg and r.get("download_id") and r["status"] in ("downloading", "ready", "importing"):
                        try:
                            clients.get(ccfg).remove(r["download_id"], delete_files=True)
                        except Exception as e:
                            log(f"block: could not remove the download: {e}")
                    upd(rid, status="searching", tid=None, hash=None, release_key=None, download_id=None, progress=0,
                        detail="Blocked that release, searching again")
                    hist(r, "blocked", r.get("torrent_title") or "")
                return self.send({"ok": True})
            if p == "/api/users" and admin:
                perms = [x for x in body.get("perms", []) if x in PERMS]
                q("UPDATE users SET perms=?, quota_limit=?, quota_days=?, auto_approve=? WHERE id=? AND admin=0",
                  json.dumps(perms), max(0, int(body.get("quota_limit") or 0)), max(1, int(body.get("quota_days") or 7)),
                  int("auto_audiobook" in perms), int(body["id"]))
                return self.send({"ok": True})
            if p == "/api/users/create" and admin:
                name, pw = _str(body.get("username")), body.get("password") or ""
                if len(name) < 2 or len(pw) < 8:
                    return self.send({"error": "username of 2+ characters and a password of 8+ characters please"}, 400)
                if q("SELECT id FROM users WHERE lower(username)=lower(?)", name):
                    return self.send({"error": "that username is taken"}, 409)
                perms, ql, qd = new_user_defaults()
                q("INSERT INTO users (plex_id, username, admin, auto_approve, created, perms, quota_limit, quota_days, password_hash, local) VALUES (?,?,?,?,?,?,?,?,?,1)",
                  "local:" + name.lower(), name, 0, 0, time.time(), perms, ql, qd, hash_password(pw))
                return self.send({"ok": True})
            if len(parts) == 4 and parts[:2] == ["api", "users"] and parts[3] in ("password", "delete"):
                uid = int(parts[2])
                if parts[3] == "password" and (admin or uid == user["id"]):
                    pw = str(body.get("password") or "")
                    if uid == user["id"] and user.get("password_hash") and not check_password(str(body.get("current") or ""), user["password_hash"]):
                        return self.send({"error": "Your current password is wrong."}, 403)
                    if len(pw) < 8:
                        return self.send({"error": "8+ characters please"}, 400)
                    q("UPDATE users SET password_hash=?, local=1 WHERE id=?", hash_password(pw), uid)
                    q("DELETE FROM sessions WHERE user_id=? AND token!=?", uid, tok_hash(self.session_token() or ""))
                    return self.send({"ok": True})
                if parts[3] == "delete" and admin and uid != user["id"]:
                    q("DELETE FROM sessions WHERE user_id=?", uid)
                    q("DELETE FROM users WHERE id=? AND admin=0", uid)
                    return self.send({"ok": True})
                return self.send({"error": "not allowed"}, 403)
            if p == "/api/refresh" and admin:
                lib["refresh_due"] = True
                return self.send({"ok": True})
            if p == "/api/settings" and admin:
                try:
                    changes = clean_settings(body)
                except (ValueError, TypeError) as e:
                    return self.send({"error": f"invalid setting: {e}"}, 400)
                old_session = core.mam_session()
                config.update(changes)
                if core.mam_session() != old_session:
                    state["last_keepalive"] = state["last_user"] = 0
                    state["mam"] = {}
                    log("MAM session updated")
                for listname in LISTS:
                    if listname in changes:
                        log(f"{listname.replace('_', ' ')} saved: " + ", ".join(f"{x['name']} ({x['implementation']})" for x in changes[listname]))
                if "audiobookshelf" in changes or "general" in changes:
                    lib["refresh_due"] = True
                return self.send({"ok": True, "ready": config.ready()})
            if p == "/api/me/ical":
                if not q("SELECT id FROM users WHERE id=?", user.get("id")):
                    return self.send({"error": "sign in as a user to get a calendar link"}, 400)
                tok = secrets.token_urlsafe(24)
                q("UPDATE users SET ical_token=? WHERE id=?", tok_hash(tok), user["id"])
                return self.send({"token": tok})
            if p == "/api/kindle" :
                asin = str(body.get("asin") or "")
                if not ASIN_RE.match(asin):
                    return self.send({"error": "bad book"}, 400)
                try:
                    return self.send({"ok": True, "file": send_to_kindle(user, asin)})
                except Exception as e:
                    return self.send({"error": str(e)}, 400)
            if p == "/api/rss/sync" and admin:
                threading.Thread(target=rss_sync, kwargs={"force": True}, daemon=True).start()
                return self.send({"ok": True})
            if p == "/api/lists/sync" and admin:
                state.setdefault("list_checked", {}).clear()
                threading.Thread(target=sync_lists, daemon=True).start()
                return self.send({"ok": True})
            if p == "/api/system/backup" and admin:
                try:
                    name = system.create_backup(db, "manual")
                except Exception as e:
                    return self.send({"error": f"backup failed: {e}"}, 500)
                log(f"backup created: {name}")
                return self.send({"ok": True, "name": name})
            if len(parts) == 5 and parts[:3] == ["api", "system", "backup"] and parts[4] == "delete" and admin:
                try:
                    system.backup_path(parts[3]).unlink()
                except (ValueError, FileNotFoundError):
                    return self.send({"error": "not found"}, 404)
                return self.send({"ok": True})
            if p == "/api/system/restore" and admin:
                import base64
                try:
                    system.stage_restore(base64.b64decode(str(body.get("data") or ""), validate=True))
                except (ValueError, base64.binascii.Error) as e:
                    return self.send({"error": str(e)}, 400)
                system.create_backup(db, "prerestore")
                log(f"restore uploaded by {user['username']}: restarting to apply it")
                threading.Timer(1.0, restart).start()
                return self.send({"ok": True})
            if p == "/api/system/update-check" and admin:
                state["last_update_check"] = 0
                try:
                    state["update"] = system.check_update(VERSION)
                    state["last_update_check"] = time.time()
                except Exception as e:
                    return self.send({"error": f"couldn't check: {e}"}, 502)
                return self.send({"update": state["update"]})
            if p == "/api/system/health-check" and admin:
                state["last_health"] = 0
                state["health"] = system.checks(state, lib, indexers, clients, last_backup_time())
                return self.send({"health": state["health"]})
            if p == "/api/me/notify":
                clean = {}
                for k in list(notify.USER_FIELDS) + ["kindle"]:
                    v = _str(body.get(k))[:200]
                    if k in ("email", "kindle") and v and not re.match(r"^[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+$", v):
                        return self.send({"error": f"that {'Kindle ' if k == 'kindle' else ''}email address doesn't look right"}, 400)
                    if v and k == "discord_id" and not re.fullmatch(r"\d{5,25}", v):
                        return self.send({"error": "a Discord user id is a long number (Discord: Settings, Advanced, Developer Mode, then right click your name, Copy User ID)"}, 400)
                    if v and k == "telegram_chat" and not re.fullmatch(r"-?\d{3,20}", v):
                        return self.send({"error": "a Telegram chat id is a number"}, 400)
                    if v and k in ("pushover_user", "ntfy_topic") and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", v):
                        return self.send({"error": f"that {'Pushover key' if k == 'pushover_user' else 'ntfy topic'} has characters it can't contain"}, 400)
                    if v:
                        clean[k] = v
                if body.get("kindle_auto") and clean.get("kindle"):
                    clean["kindle_auto"] = True
                q("UPDATE users SET notify=? WHERE id=?", json.dumps(clean), user["id"])
                return self.send({"ok": True})
            if p.startswith("/api/settings/test/") and admin:
                return self.send(test_service(p.rsplit("/", 1)[1], body))
            if p == "/api/settings/api-key" and admin:
                config.update({"api_key": secrets.token_urlsafe(24)})
                return self.send({"ok": True})
        return self.send({"error": "not found"}, 404)

    def auth(self, method, p, qs, body):
        ip = self.headers.get("CF-Connecting-IP") or self.client_address[0]
        hits = [t for t in auth_hits[ip] if time.time() - t < 600]
        auth_hits[ip] = hits + [time.time()]
        if len(hits) > 300:
            return self.send({"error": "too many sign in attempts, try again later"}, 429)
        if p == "/api/auth/methods":
            return self.send({"local": True, "plex": bool(config.get("plex.enabled") and config.get("plex.url")),
                              "oidc": (config.get("oidc.name") or "SSO") if oidc.enabled() else "",
                              "setup": not config.get("setup_complete"), "version": VERSION})
        if p == "/api/auth/oidc/start" and oidc.enabled():
            try:
                state_, url = oidc.start(self.base_url())
            except Exception as e:
                return self.redirect("/?sso_error=" + urllib.parse.quote(f"Couldn't reach the sign in provider: {e}"[:200]))
            secure = "; Secure" if self.https() else ""
            return self.redirect(url, {"Set-Cookie": f"bk_oidc={state_}; Path=/api/auth/oidc/; HttpOnly; SameSite=Lax; Max-Age=600{secure}"})
        if p == "/api/auth/oidc/callback" and oidc.enabled():
            cookie = next((v for k, _, v in (c.strip().partition("=") for c in (self.headers.get("Cookie") or "").split(";")) if k == "bk_oidc"), "")
            try:
                if qs.get("error"):
                    raise PermissionError(qs.get("error_description") or qs["error"])
                who = oidc.finish(qs.get("state", ""), cookie, qs.get("code", ""))
            except PermissionError as e:
                return self.redirect("/?sso_error=" + urllib.parse.quote(str(e)[:200]))
            rows = q("SELECT * FROM users WHERE plex_id=?", "oidc:" + who["sub"])
            if rows:
                q("UPDATE users SET username=?, admin=max(admin, ?) WHERE id=?", who["username"], int(who["admin"]), rows[0]["id"])
                uid = rows[0]["id"]
            elif config.get("oidc.auto_create", True):
                perms, ql, qd = new_user_defaults()
                if who["admin"]:
                    perms = json.dumps(list(PERMS))
                name = who["username"]
                if q("SELECT id FROM users WHERE lower(username)=lower(?)", name):
                    name = f"{name} (sso)"
                q("INSERT INTO users (plex_id, username, admin, auto_approve, created, perms, quota_limit, quota_days, notify) VALUES (?,?,?,?,?,?,?,?,?)",
                  "oidc:" + who["sub"], name, int(who["admin"]), int(who["admin"]), time.time(), perms, ql, qd,
                  json.dumps({"email": who["email"]} if who["email"] else {}))
                uid = q("SELECT id FROM users WHERE plex_id=?", "oidc:" + who["sub"])[0]["id"]
            else:
                return self.redirect("/?sso_error=" + urllib.parse.quote("You don't have a Bookarr account yet. Ask the admin to add you."))
            return self.redirect("/", self.start_session(uid, who["username"]))
        if p == "/api/auth/login" and method == "POST":
            name, pw = _str(body.get("username"))[:100], str(body.get("password") or "")[:200]
            key = name.lower()
            fails = [t for t in LOGIN_FAILS[key] if time.time() - t < 900]
            LOGIN_FAILS[key] = fails
            if len(fails) >= 10:
                return self.send({"error": "Too many failed attempts for this account. Try again in 15 minutes."}, 429)
            rows = q("SELECT * FROM users WHERE lower(username)=lower(?) AND password_hash IS NOT NULL", name)
            ok = check_password(pw, rows[0]["password_hash"] if rows else DUMMY_HASH)   # same work either way
            if not rows or not ok:
                LOGIN_FAILS[key].append(time.time())
                log(f"failed sign in for {name[:40]!r} from {ip}")
                time.sleep(1)   # slow down guessing
                return self.send({"error": "Wrong username or password."}, 401)
            LOGIN_FAILS.pop(key, None)
            return self.send({"ok": True}, headers=self.start_session(rows[0]["id"], rows[0]["username"]))
        if p == "/api/auth/pin" and method == "POST":
            if not config.get("plex.enabled"):
                return self.send({"error": "Plex sign-in is turned off"}, 403)
            base = config.get("general.app_url")
            if not base:
                host = re.sub(r"[^A-Za-z0-9.:-]", "", self.headers.get("Host") or f"localhost:{PORT}")
                base = f"{'https' if self.https() else 'http'}://{host}"
            pin = plexauth.new_pin(base.rstrip("/") + "/#/signed-in")
            nonce = secrets.token_urlsafe(24)
            for k in [k for k, v in PINS.items() if time.time() - v[1] > 900]:
                PINS.pop(k, None)
            PINS[str(pin["id"])] = (nonce, time.time())
            secure = "; Secure" if self.https() else ""
            return self.send(pin, headers={"Set-Cookie": f"bk_pin={nonce}; Path=/api/auth/; HttpOnly; SameSite=Lax; Max-Age=900{secure}"})
        if p.startswith("/api/auth/pin/") and method == "GET":
            if not config.get("plex.enabled"):
                return self.send({"error": "Plex sign-in is turned off"}, 403)
            pin_id = p.rsplit("/", 1)[1]
            nonce = next((v for k, _, v in (c.strip().partition("=") for c in (self.headers.get("Cookie") or "").split(";")) if k == "bk_pin"), "")
            saved = PINS.get(pin_id)
            if not pin_id.isdigit() or not saved or not secrets.compare_digest(saved[0], nonce):
                return self.send({"error": "This sign in wasn't started in this browser. Try again."}, 403)
            token = plexauth.check_pin(pin_id)
            if not token:
                return self.send({"waiting": True})
            try:
                who = plexauth.identify(token)
            except PermissionError as e:
                return self.send({"error": str(e)}, 403)
            existing = q("SELECT * FROM users WHERE plex_id=?", who["plex_id"])
            if existing:
                q("UPDATE users SET username=?, thumb=?, admin=max(admin, ?) WHERE plex_id=?", who["username"], who["thumb"],
                  int(who["admin"]), who["plex_id"])
            else:
                perms, ql, qd = new_user_defaults()
                if who["admin"]:
                    perms = json.dumps(list(PERMS))
                q("INSERT INTO users (plex_id, username, thumb, admin, auto_approve, created, perms, quota_limit, quota_days) VALUES (?,?,?,?,?,?,?,?,?)",
                  who["plex_id"], who["username"], who["thumb"], int(who["admin"]), int(who["admin"]), time.time(), perms, ql, qd)
            uid = q("SELECT id FROM users WHERE plex_id=?", who["plex_id"])[0]["id"]
            PINS.pop(pin_id, None)
            return self.send({"ok": True}, headers=self.start_session(uid, who["username"]))
        if p == "/api/auth/logout":
            tok = self.session_token()
            if tok:
                q("DELETE FROM sessions WHERE token=?", tok_hash(tok))
            return self.send({"ok": True}, headers={"Set-Cookie": "bk_session=; Path=/; Max-Age=0"})
        return self.send({"error": "not found"}, 404)

    def do_GET(self):
        self._safe("GET")

    def do_POST(self):
        self._safe("POST")

    def do_PUT(self):
        self._safe("PUT")

    def do_DELETE(self):
        self._safe("DELETE")

    def base_url(self):
        host = re.sub(r"[^A-Za-z0-9.:-]", "", self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or f"localhost:{PORT}")
        return f"{'https' if self.https() else 'http'}://{host}"

    def redirect(self, url, headers=None):
        self.send_response(302)
        self.send_header("Location", url)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()

    def _safe(self, method):
        try:
            self.route(method)
        except Exception as e:
            traceback.print_exc()
            try:
                u = None
                try:
                    u = self.user()
                except Exception:
                    pass
                msg = str(e) if (u and u.get("admin")) else "Something went wrong."
                self.send({"error": msg}, 500)
            except Exception:
                pass


def restart():
    """Replace this process with a fresh one (used after a restore). The container keeps running."""
    log("restarting")
    try:
        db.close()
    except Exception:
        pass
    os.execv(sys.executable, [sys.executable] + sys.argv)


def main():
    notify.set_logger(log)
    config.load()   # creates or migrates the settings file and the API key
    load_library()
    threading.Thread(target=worker, daemon=True).start()
    log(f"Bookarr {VERSION} listening on port {PORT}" + ("" if config.get("setup_complete") else " (open it in a browser to finish setup)"))
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
