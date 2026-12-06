"""End-to-end test of the indexer/download client pipeline against fake services (no network, no real accounts).

Mock Newznab indexer + mock Prowlarr + mock SABnzbd run on localhost. A request goes through
search -> pick -> download -> import -> cleanup, then a failed download is blocklisted and searched again.
Run: python tests/providers_flow_test.py
"""
import json
import os
import sys
import tempfile
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "app"
TMP = Path(tempfile.mkdtemp(prefix="bookarr-test-"))
os.environ["CONFIG_DIR"] = str(TMP / "config")
DL = TMP / "downloads"
LIB = TMP / "library"
for d in (DL, LIB / "audiobooks", LIB / "ebooks"):
    d.mkdir(parents=True)

NZB = b'<?xml version="1.0"?><nzb xmlns="http://www.newzbin.com/DTD/2003/nzb"><file subject="x"></file></nzb>'
SAB = {"jobs": {}, "fail_next": False, "deleted": []}
HOOKS = []
RESULTS = []


def rss(items):
    out = ['<?xml version="1.0"?><rss xmlns:newznab="http://www.newznab.com/DTD/2010/feeds/attributes/"><channel>']
    for title, guid, size, grabs in items:
        out.append(f"<item><title>{title}</title><guid>https://idx/details/{guid}</guid><link>https://idx/getnzb/{guid}</link>"
                   f"<pubDate>Mon, 01 Dec 2025 10:00:00 +0000</pubDate>"
                   f'<newznab:attr name="size" value="{size}"/><newznab:attr name="grabs" value="{grabs}"/>'
                   f'<newznab:attr name="guid" value="{guid}"/></item>')
    return "".join(out + ["</channel></rss>"]).encode()


class Mock(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, body, ctype="application/json", code=200):
        body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.route()

    def do_POST(self):
        data = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path == "/hook":
            HOOKS.append((json.loads(data), self.headers.get("Authorization")))
            return self.reply({"ok": True})
        self.route()

    def route(self):
        u = urllib.parse.urlparse(self.path)
        qs = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        if u.path == "/nz/api":                                   # Newznab
            if qs.get("apikey") != "NZKEY":
                return self.reply(b'<error code="100" description="Incorrect user credentials"/>', "text/xml")
            if qs["t"] == "caps":
                return self.reply(b'<caps><server title="MockNZB"/></caps>', "text/xml")
            if qs["t"] == "search":
                RESULTS.append(qs["q"])
                return self.reply(rss([
                    ("Brandon Sanderson - The Way of Kings (Read by Michael Kramer, Kate Reading) [m4b]", "good1", 2_000_000_000, 40),
                    ("Brandon Sanderson - Stormlight Archive 1-4 Collection [mp3]", "bundle", 9_000_000_000, 5),
                    ("Brandon Sanderson - The Way of Kings (abridged) [mp3]", "abr", 200_000_000, 3)]), "text/xml")
            if qs["t"] == "get":
                return self.reply(NZB, "application/x-nzb")
        if u.path.startswith("/pr/api/v1/"):                        # Prowlarr
            if self.headers.get("X-Api-Key") != "PRKEY":
                return self.reply({"error": "unauthorised"}, code=401)
            if u.path.endswith("/system/status"):
                return self.reply({"version": "1.99"})
            if u.path.endswith("/indexer"):
                return self.reply([{"id": 1, "enable": True}, {"id": 2, "enable": True}])
            if u.path.endswith("/search"):
                return self.reply([{"title": "The Way of Kings - Brandon Sanderson [m4b]", "guid": "pg1", "protocol": "torrent",
                                    "seeders": 12, "size": 1_900_000_000, "indexer": "SomeTracker", "indexerId": 2,
                                    "downloadUrl": f"http://127.0.0.1:{PORT}/pr/dl/1?apikey=PRKEY", "publishDate": "2025-12-01T10:00:00Z"}])
        if u.path == "/sab/api":                                   # SABnzbd
            if qs.get("apikey") != "SABKEY":
                return self.reply({"status": False, "error": "API Key Incorrect"})
            mode = qs["mode"]
            if mode == "version":
                return self.reply({"version": "4.9.9"})
            if mode == "addfile":
                nzo = f"SABnzbd_nzo_{len(SAB['jobs']) + 1}"
                SAB["jobs"][nzo] = {"polls": 0, "fail": SAB["fail_next"], "name": qs.get("nzbname")}
                SAB["fail_next"] = False
                return self.reply({"status": True, "nzo_ids": [nzo]})
            if mode in ("queue", "history") and qs.get("name") == "delete":
                SAB["deleted"].append(qs["value"])
                return self.reply({"status": True})
            if mode == "queue":
                slots = []
                for nzo, j in SAB["jobs"].items():
                    if qs.get("nzo_ids") in (None, nzo) and j["polls"] == 0:
                        j["polls"] += 1
                        slots.append({"nzo_id": nzo, "status": "Downloading", "mb": "100", "mbleft": "40"})
                return self.reply({"queue": {"slots": slots}})
            if mode == "history":
                slots = []
                for nzo, j in SAB["jobs"].items():
                    if qs.get("nzo_ids") in (None, nzo) and j["polls"] >= 1:
                        if j["fail"]:
                            slots.append({"nzo_id": nzo, "status": "Failed", "fail_message": "Repair failed, not enough blocks"})
                        else:
                            job = DL / "usenet" / "complete" / "audiobooks" / j["name"]
                            job.mkdir(parents=True, exist_ok=True)
                            (job / "The Way of Kings.m4b").write_bytes(b"audio" * 1000)
                            (job / "cover.jpg").write_bytes(b"jpg")
                            slots.append({"nzo_id": nzo, "status": "Completed", "storage": str(job)})
                return self.reply({"history": {"slots": slots}})
        return self.reply({"error": "not found"}, code=404)


srv = ThreadingHTTPServer(("127.0.0.1", 0), Mock)
PORT = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{PORT}"

(TMP / "config").mkdir()
(TMP / "config" / "config.json").write_text(json.dumps({
    "version": 3, "setup_complete": True, "api_key": "k",
    "audiobookshelf": {"url": "http://unused", "token": "t", "library_audiobook": "L"},
    "media": {"library_audiobook": str(LIB / "audiobooks"), "library_ebook": str(LIB / "ebooks")},
    "indexers": [{"id": "nz1", "implementation": "newznab", "name": "MockNZB", "enabled": True, "priority": 25,
                  "url": BASE + "/nz", "api_path": "/api", "api_key": "NZKEY", "cat_audiobook": "3030", "cat_ebook": "7020"}],
    "download_clients": [{"id": "sab1", "implementation": "sabnzbd", "name": "SABnzbd", "enabled": True, "priority": 1,
                          "url": BASE + "/sab", "api_key": "SABKEY", "category_audiobook": "audiobooks", "remove_completed": True}],
    "notifications": [{"id": "n1", "implementation": "webhook", "name": "Hook", "enabled": True, "url": BASE + "/hook",
                       "token": "HOOKTOKEN", "on_available": True, "on_failed": True, "on_grab": False}],
    "rules": {"protocol": "torrent"}}))

sys.path.insert(0, str(ROOT))
import clients  # noqa: E402
import config  # noqa: E402
import core  # noqa: E402
import indexers  # noqa: E402
import server  # noqa: E402

core.abs_attach = lambda kind, req, rel, **kw: "abs-item-1"          # no Audiobookshelf in this test
results = []


def check(name, ok, detail=""):
    results.append(ok)
    print(("PASS " if ok else "FAIL ") + name + (f"  ({detail})" if detail else ""))


def req():
    server.q("""INSERT INTO requests (kind, asin, title, author, narrator, minutes, status, detail, created, updated)
                VALUES ('audiobook','B003P2WO5E','The Way of Kings','Brandon Sanderson','Michael Kramer, Kate Reading',
                2729,'searching','',?,?)""", time.time(), time.time())
    return server.q("SELECT max(id) AS i FROM requests")[0]["i"]


def row(rid):
    return server.q("SELECT * FROM requests WHERE id=?", rid)[0]


# tests of each service's Test button
check("newznab test", "MockNZB" in indexers.get(indexers.by_id("nz1")).test())
check("sabnzbd test", "4.9.9" in clients.get(clients.by_id("sab1")).test())
bad = dict(indexers.by_id("nz1"), api_key="WRONG")
try:
    indexers.get(bad).test(); check("bad indexer key reported", False)
except indexers.IndexerError as e:
    check("bad indexer key reported", "Incorrect user credentials" in str(e) and "WRONG" not in str(e), e)

# 1: a full usenet grab and import
rid = req()
server.step_search(row(rid))
r = row(rid)
cands = json.loads(r["candidates"])
check("picked the right release", r["status"] == "ready" and r["release_key"] == "new:nz1:good1", r["detail"])
check("bundle and abridged ranked lower", [c["guid"] for c in cands][0] == "good1")
check("parsed narrators from release name", "Michael Kramer" in cands[0]["narrators"])
check("API key not stored in candidates", "NZKEY" not in r["candidates"])
public = server.public_row(r)
check("private fields stripped for the browser", all(not k.startswith("_") for c in public["candidates"] for k in c))
server.step_download(row(rid))
r = row(rid)
check("sent to SABnzbd", r["status"] == "downloading" and r["download_id"] == "SABnzbd_nzo_1" and r["client_id"] == "sab1", r["detail"])
server.step_progress(row(rid))
check("progress reported", abs(row(rid)["progress"] - 0.6) < 0.01, row(rid)["detail"])
server.step_progress(row(rid))
r = row(rid)
dest = LIB / "audiobooks" / "Brandon Sanderson" / "The Way of Kings"
check("imported into the library", r["status"] == "done" and (dest / "The Way of Kings.m4b").exists(), r["detail"])
check("cover imported", (dest / "cover.jpg").exists())
check("SABnzbd job removed after import", "SABnzbd_nzo_1" in SAB["deleted"])

time.sleep(1.5)
check("webhook told about the import", any(h[0]["title"] == "Available" and "The Way of Kings" in h[0]["message"] for h in HOOKS), [h[0]["title"] for h in HOOKS])
check("webhook got its bearer token", any(h[1] == "Bearer HOOKTOKEN" for h in HOOKS))
check("grab not sent (switched off)", not any(h[0]["title"] == "Grabbed" for h in HOOKS))

# 2: failed download handling
rid2 = req()
server.step_search(row(rid2))
SAB["fail_next"] = True
server.step_download(row(rid2))
server.step_progress(row(rid2))      # queue poll
server.step_progress(row(rid2))      # history: Failed
r = row(rid2)
check("failed download blocklisted", "new:nz1:good1" in server.blocked())
check("searching again after failure", r["status"] == "searching" and "Repair failed" in r["detail"], r["detail"])
server.step_search(row(rid2))
r = row(rid2)
check("next search skips the blocklisted release", r["release_key"] != "new:nz1:good1", f"{r['status']} {r['release_key']}")

# 3: protocol preference and Prowlarr
cfg = config.load()
config.update({"indexers": cfg["indexers"] + [{"id": "pr1", "implementation": "prowlarr", "name": "Prowlarr", "enabled": True,
                                                 "priority": 25, "url": BASE + "/pr", "api_key": "PRKEY",
                                                 "cat_audiobook": "3030", "cat_ebook": "7020", "indexer_ids": ""}]})
check("prowlarr test", "2 enabled" in indexers.get(indexers.by_id("pr1")).test())
server.q("DELETE FROM release_blocklist")
rid3 = req()
ranked, errs = server.find_releases(row(rid3))
check("torrent results hidden when no torrent client", all(c["protocol"] == "usenet" for c in ranked), [c["protocol"] for c in ranked])
config.update({"download_clients": config.get("download_clients") + [{"id": "tr1", "implementation": "transmission", "name": "Transmission",
                                                                       "enabled": True, "priority": 1, "url": BASE + "/tr"}]})
ranked, errs = server.find_releases(row(rid3))
check("prowlarr torrent results included", any(c["indexer_name"] == "Prowlarr: SomeTracker" for c in ranked))
best, why = server.choose(row(rid3), ranked)
check("prefer torrent picks the torrent", best and best["protocol"] == "torrent", best and best["release"])
config.update({"rules": {"protocol": "usenet"}})
best, why = server.choose(row(rid3), ranked)
check("prefer usenet picks the NZB", best and best["protocol"] == "usenet", best and best["release"])

# 4: indexer options
config.update({"indexer_options": {"maximum_size": 1000}})
ranked, _ = server.find_releases(row(rid3))
check("maximum size filters big releases", all(core._size_mb(c["size"]) <= 1000 for c in ranked), [c["size"] for c in ranked])
config.update({"indexer_options": {"maximum_size": 0, "retention": 1}})
ranked, _ = server.find_releases(row(rid3))
check("retention filters old NZBs", not any(c["protocol"] == "usenet" for c in ranked))

# 5: settings: secrets masked and kept on save
pub = config.public()
check("indexer and client secrets masked", all(x.get(k) in (None, "", config.MASK) for x in pub["indexers"] + pub["download_clients"]
                                               for k in ("api_key", "password", "session")) and "NZKEY" not in json.dumps(pub))
saved = server.clean_settings({"indexers": pub["indexers"]})
check("masked secrets keep their saved value on save", saved["indexers"][0]["api_key"] == "NZKEY")
try:
    server.clean_settings({"download_clients": [{"implementation": "evil"}]}); check("unknown client type refused", False)
except ValueError:
    check("unknown client type refused", True)

# 6: security regressions (OWASP review of 1.1)
pr = indexers.by_id("pr1")
for link in ("http://169.254.169.254/latest/meta-data", "file:///etc/passwd", "http://evil.example/x.torrent"):
    try:
        indexers.safe_link(pr, link); check(f"download link refused: {link}", False)
    except indexers.IndexerError:
        check(f"download link refused: {link}", True)
check("download link on the indexer's own host allowed", indexers.safe_link(pr, BASE + "/pr/dl/1") == BASE + "/pr/dl/1")
check("magnet links allowed", indexers.safe_link(pr, "magnet:?xt=urn:btih:abc").startswith("magnet:"))
try:
    core._req(BASE + "/nz/api?t=caps&apikey=NZKEY", raw=True, limit=10); check("oversized reply refused", False)
except RuntimeError as e:
    check("oversized reply refused", "larger than" in str(e))
for bad in (os.environ["CONFIG_DIR"], str(LIB / "audiobooks"), "/"):
    try:
        core.import_files("audiobook", dict(row(rid)), bad); check(f"import from {bad} refused", False)
    except RuntimeError as e:
        check(f"import from {bad} refused", "refusing" in str(e), str(e)[:60])

# 7: backups, restore validation, health
import io, zipfile  # noqa: E402
import system  # noqa: E402
name = server.system.create_backup(server.db, "manual")
z = zipfile.ZipFile(system.backup_path(name))
check("backup has config and database", set(z.namelist()) >= {"config.json", "bookarr.db"})
check("backup file is owner only", oct(os.stat(system.backup_path(name)).st_mode)[-3:] == "600")
data = system.backup_path(name).read_bytes()
cfg, dbb = system.validate_backup(data)
check("backup validates", b'"version"' in cfg and dbb.startswith(b"SQLite format 3"))
for label, blob in (("not a zip", b"hello"), ("missing db", None), ("extra file", "extra")):
    if blob is None or blob == "extra":
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zz:
            zz.writestr("config.json", "{}")
            if blob == "extra":
                zz.writestr("bookarr.db", "SQLite format 3\x00")
                zz.writestr("../../evil.sh", "x")
        blob = buf.getvalue()
    try:
        system.validate_backup(blob); check(f"bad backup refused ({label})", False)
    except ValueError:
        check(f"bad backup refused ({label})", True)
for bad in ("../config.json", "bookarr_backup_x.zip", "/etc/passwd"):
    try:
        system.backup_path(bad); check(f"backup name refused: {bad}", False)
    except (ValueError, FileNotFoundError):
        check(f"backup name refused: {bad}", True)
h = system.checks(server.state, server.lib, indexers, clients, server.last_backup_time())
check("health checks run", isinstance(h, list), h)
server.state["indexer_errors"]["nz1"] = ("HTTP 500", time.time())
h = system.checks(server.state, server.lib, indexers, clients, server.last_backup_time())
check("failing indexer shows in health", any("MockNZB is failing" in x["message"] for x in h), [x["message"] for x in h])

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
