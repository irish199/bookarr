"""Run Bookarr with made-up data for screenshots: a fake Audiobookshelf library built from real Audible titles,
some requests, users, issues and monitors. Nothing real is downloaded (no indexer or client is reachable).

    python docs/demo.py          # then open http://localhost:8790 (sign in: demo / demopassword)
"""
import json
import os
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "app"
CFG = Path(tempfile.mkdtemp(prefix="bookarr-demo-"))
os.environ["CONFIG_DIR"] = str(CFG)
os.environ["PORT"] = os.environ.get("PORT", "8790")
(CFG / "config.json").write_text(json.dumps({
    "version": 3, "setup_complete": True, "api_key": "demo-api-key-not-real",
    "general": {"audible_region": "us", "fallback_regions": ["us"], "check_updates": False},
    "audiobookshelf": {"url": "http://abs.demo", "token": "x", "library_audiobook": "lib-a", "library_ebook": "lib-e",
                       "public_url": "https://abs.example.com"},
    "media": {"library_audiobook": str(CFG / "audiobooks"), "library_ebook": str(CFG / "ebooks")},
    "indexers": [
        {"id": "i1", "implementation": "myanonamouse", "name": "MyAnonamouse", "enabled": True, "priority": 25, "session": "demo", "keepalive": False, "rss": True},
        {"id": "i2", "implementation": "newznab", "name": "NZBgeek", "enabled": True, "priority": 25, "url": "https://api.nzbgeek.info",
         "api_path": "/api", "api_key": "demo", "cat_audiobook": "3030", "cat_ebook": "7020", "daily_limit": 0, "rss": True},
        {"id": "i3", "implementation": "prowlarr", "name": "Prowlarr", "enabled": True, "priority": 30, "url": "http://prowlarr:9696",
         "api_key": "demo", "cat_audiobook": "3030", "cat_ebook": "7020", "indexer_ids": "", "rss": True}],
    "download_clients": [
        {"id": "c1", "implementation": "qbittorrent", "name": "qBittorrent", "enabled": True, "priority": 1, "url": "http://qbittorrent:8080",
         "username": "admin", "password": "demo", "category_audiobook": "audiobooks", "category_ebook": "ebooks"},
        {"id": "c2", "implementation": "sabnzbd", "name": "SABnzbd", "enabled": True, "priority": 1, "url": "http://sabnzbd:8080",
         "api_key": "demo", "category_audiobook": "audiobooks", "category_ebook": "ebooks", "remove_completed": True}],
    "notifications": [{"id": "n1", "implementation": "discord", "name": "Discord", "enabled": True, "webhook_url": "https://example.invalid/x",
                       "on_request": True, "on_available": True, "on_failed": True, "on_issue": True, "on_health": True, "notify_requester": True}],
    "import_lists": [{"id": "l1", "implementation": "goodreads", "name": "Want to Read", "enabled": False, "kinds": "audiobook",
                      "interval_hours": 6, "user_id": "1", "shelf": "to-read"}],
    "backup": {"enabled": False}, "indexer_options": {"rss_interval": 0}}))
for d in ("audiobooks", "ebooks"):
    (CFG / d).mkdir()

sys.path.insert(0, str(ROOT))
import catalog  # noqa: E402
import core  # noqa: E402

print("looking up demo books on Audible…", flush=True)
OWNED, COVERS = [], {}
for q in ("The Way of Kings Brandon Sanderson", "Mistborn The Final Empire", "Project Hail Mary Andy Weir", "The Martian Andy Weir",
          "Guards! Guards! Terry Pratchett", "Mort Terry Pratchett", "Dungeon Crawler Carl", "The Hobbit Tolkien",
          "Red Rising Pierce Brown", "Golden Son Pierce Brown", "Leviathan Wakes", "Caliban's War"):
    try:
        b = next(iter(catalog.search(q)), None)
    except Exception:
        b = None
    if b:
        OWNED.append(b)
        COVERS["demo-" + b["asin"]] = COVERS["demoe-" + b["asin"]] = b.get("cover")


def abs_call(method, path, body=None, timeout=60, url=None, token=None):
    if path.endswith("/authors"):
        names = sorted({b["author"] for b in OWNED})
        return {"authors": [{"id": f"a{i}", "name": n, "numBooks": sum(b["author"] == n for b in OWNED), "imagePath": None}
                            for i, n in enumerate(names)]}
    if path.startswith("/api/libraries/") and path.count("/") == 3:
        return {"folders": [{"fullPath": "/ebooks"}]}
    if path == "/api/libraries":
        return {"libraries": [{"id": "lib-a", "name": "Audiobooks", "mediaType": "book", "folders": [{"fullPath": "/audiobooks"}]},
                              {"id": "lib-e", "name": "Ebooks", "mediaType": "book", "folders": [{"fullPath": "/ebooks"}]}]}
    return {"results": []}


def abs_items(kind):
    books = OWNED if kind == "audiobook" else OWNED[:4]
    prefix = "demo-" if kind == "audiobook" else "demoe-"
    return [{"id": prefix + b["asin"], "addedAt": int(time.time() * 1000) - i * 86400000,
             "media": {"metadata": {"asin": b["asin"], "title": b["title"], "authorName": b["author"]}}} for i, b in enumerate(books)]


def abs_raw(path, timeout=20):
    iid = path.split("/")[3]
    url = COVERS.get(iid)
    if not url:
        raise RuntimeError("no cover")
    with urllib.request.urlopen(url, timeout=15) as r:
        return r.read(), "image/jpeg"


core.abs_call, core.abs_items, core.abs_raw = abs_call, abs_items, abs_raw
import server  # noqa: E402

server.q("INSERT INTO users (plex_id, username, admin, auto_approve, created, perms, password_hash, local) VALUES (?,?,1,1,?,?,?,1)",
         "local:demo", "demo", time.time(), json.dumps(list(server.PERMS)), server.hash_password("demopassword"))
server.q("INSERT INTO users (plex_id, username, admin, auto_approve, created, perms, local) VALUES (?,?,0,0,?,?,0)",
         "plex:1", "Sam", time.time() - 86400 * 30, json.dumps(["request", "auto_audiobook"]))
want = []
for q in ("Words of Radiance", "Oathbringer Brandon Sanderson", "The Well of Ascension", "Morning Star Pierce Brown",
          "Abaddon's Gate", "Small Gods Terry Pratchett", "Artemis Andy Weir", "The Fellowship of the Ring"):
    try:
        b = next(iter(catalog.search(q)), None)
    except Exception:
        b = None
    if b:
        want.append(b)
states = [("downloading", 0.62, "62% · downloading · 41 seeds · 6 min left", "MyAnonamouse"),
          ("done", 1, "In Audiobookshelf: Brandon Sanderson/The Stormlight Archive/03 - Oathbringer", ""),
          ("pending", 0, "Waiting for approval", ""), ("review", 0, "3 possible matches, none certain (title only 0.91)", ""),
          ("wanted", 0, "Not found yet. Checking every 6 hours.", ""), ("downloading", 0.18, "18% · Downloading", "SABnzbd"),
          ("upcoming", 0, "Comes out soon", ""), ("done", 1, "In Audiobookshelf", "")]
for b, (st, prog, detail, client) in zip(want, states):
    server.q("""INSERT INTO requests (kind, asin, region, title, author, narrator, series, series_seq, minutes, cover, year, release, status,
                detail, progress, requested_by, user_id, created, updated, protocol, client_id) VALUES ('audiobook',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
             b["asin"], "us", b["title"], b["author"], b.get("narrator"), b.get("series"), b.get("series_seq"), b.get("minutes"), b.get("cover"),
             b.get("year"), b.get("release"), st, detail, prog, "Sam" if st in ("pending", "done") else "demo", 2 if st == "pending" else 1,
             time.time() - 3600, time.time(), "usenet" if client == "SABnzbd" else "torrent", "c2" if client == "SABnzbd" else "c1")
if OWNED:
    b = OWNED[2]
    server.q("""INSERT INTO issues (asin, kind, title, author, cover, type, message, user_id, username, status, created, updated)
                VALUES (?,?,?,?,?,?,?,?,?,'open',?,?)""", b["asin"], "audiobook", b["title"], b["author"], b.get("cover"), "bad_audio",
             "Chapter 12 skips about two minutes in.", 2, "Sam", time.time() - 7200, time.time())
    s = catalog.book(OWNED[0]["asin"])
    if s and s.get("series_asin"):
        server.q("INSERT INTO monitors (type, key, name, kinds, user_id, created, last_check) VALUES ('series',?,?,?,1,?,?)",
                 s["series_asin"], s["series"], '["audiobook"]', time.time(), time.time())
server.state["mam"] = {"username": "demo", "classname": "VIP", "ratio": "4.1", "unsat": 38, "unsat_limit": 150,
                       "vip_until": "2027-03-04 19:45:00", "seedbonus": 51234, "wedges": 131}
server.state["clients"] = {"c1": "ok", "c2": "ok"}
server.worker = lambda: None          # nothing to download in a demo: no background worker
server.build_library()
server.main()
