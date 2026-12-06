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
os.environ["DATA_DIR"] = str(TMP)
DL = TMP / "downloads"
LIB = TMP / "library"
for d in (DL, LIB / "audiobooks", LIB / "ebooks"):
    d.mkdir(parents=True)

NZB = b'<?xml version="1.0"?><nzb xmlns="http://www.newzbin.com/DTD/2003/nzb"><file subject="x"></file></nzb>'
SAB = {"jobs": {}, "fail_next": False, "deleted": []}
OIDC = {"nonce": "", "groups": ["bookarr-admins"]}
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
                RESULTS.append(qs.get("q", "<rss>"))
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
        if u.path == "/oidc/.well-known/openid-configuration":     # OpenID Connect provider
            return self.reply({"issuer": BASE + "/oidc", "authorization_endpoint": BASE + "/oidc/auth",
                               "token_endpoint": BASE + "/oidc/token", "userinfo_endpoint": BASE + "/oidc/userinfo"})
        if u.path == "/oidc/token":
            import base64 as b64
            enc = lambda d: b64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
            idt = enc({"alg": "RS256"}) + "." + enc({"iss": BASE + "/oidc", "aud": "bookarr", "sub": "u-42", "nonce": OIDC["nonce"],
                                                      "exp": time.time() + 300, "preferred_username": "sso-user"}) + ".sig"
            return self.reply({"access_token": "AT", "id_token": idt, "token_type": "Bearer"})
        if u.path == "/oidc/userinfo":
            return self.reply({"sub": "u-42", "preferred_username": "sso-user", "email": "sso@example.com", "groups": OIDC["groups"]})
        if u.path == "/gr/review/list_rss/123":                    # Goodreads shelf
            return self.reply(b"""<?xml version="1.0"?><rss><channel>
<item><title>The Way of Kings (The Stormlight Archive, #1)</title><author_name>Brandon Sanderson</author_name><book_id>7235533</book_id></item>
<item><title>Some Unknown Book</title><author_name>Nobody</author_name><book_id>1</book_id></item></channel></rss>""", "text/xml")
        if u.path == "/sab/api":                                   # SABnzbd
            if qs.get("apikey") != "SABKEY":
                return self.reply({"status": False, "error": "API Key Incorrect"})
            mode = qs["mode"]
            if mode == "version":
                return self.reply({"version": "4.9.9"})
            if mode == "get_cats":
                return self.reply({"categories": ["*", "audiobooks", "ebooks"]})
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
FAKE_BOOK = {"asin": "B003P2WO5E", "title": "The Way of Kings", "author": "Brandon Sanderson", "narrator": "Michael Kramer, Kate Reading",
             "minutes": 2729, "cover": "", "series": "", "series_seq": "", "abridged": False, "region": "us"}
import catalog  # noqa: E402
catalog.book = lambda asin: dict(FAKE_BOOK) if asin == "B003P2WO5E" else None   # no Audible in this test
results = []


def check(name, ok, detail=""):
    results.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + (f"  ({detail})" if detail else ""))


def req():
    server.q("""INSERT INTO requests (kind, asin, title, author, narrator, minutes, status, detail, created, updated)
                VALUES ('audiobook','B003P2WO5E','The Way of Kings','Brandon Sanderson','Michael Kramer, Kate Reading',
                2729,'searching','',?,?)""", time.time(), time.time())
    return server.q("SELECT max(id) AS i FROM requests")[0]["i"]


def row(rid):
    return server.q("SELECT * FROM requests WHERE id=?", rid)[0]


# catalogue filter: Audible's newer books are "original_recording", not "unabridged" (Bobiverse 4+)
import catalog as _cat  # noqa: E402
check("original recordings count as books", bool(_cat.good({"author": "Dennis E. Taylor", "language": "english", "format": "original_recording"})))
check("podcasts are still left out", not _cat.good({"author": "x", "language": "english", "format": "podcast"}))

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

# 8: interactive search, quality profile, manual import, problem reports (through the real HTTP API)
import urllib.request as _ur  # noqa: E402
from http.server import ThreadingHTTPServer as _TS  # noqa: E402
config.update({"indexer_options": {"maximum_size": 0, "retention": 0}, "rules": {"protocol": "torrent"}})
api_srv = _TS(("127.0.0.1", 0), server.Handler)
threading.Thread(target=api_srv.serve_forever, daemon=True).start()
API = f"http://127.0.0.1:{api_srv.server_address[1]}"


def call(path, body=None):
    req = _ur.Request(API + path, data=json.dumps(body).encode() if body is not None else None,
                      headers={"X-Api-Key": "k", "Content-Type": "application/json"}, method="POST" if body is not None else "GET")
    try:
        with _ur.urlopen(req, timeout=60) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


import urllib.error  # noqa: E402
rid4 = req()
server.block(row(rid4), "new:nz1:good1", "test")
code, d = call(f"/api/requests/{rid4}/search", {})
rels = d.get("releases") or []
check("interactive search returns releases", code == 200 and len(rels) >= 3, (code, len(rels)))
check("blocklisted release shown as rejected", any(c.get("rejected") == "blocklisted" for c in rels))
check("rejected releases listed after usable ones", not rels[0].get("rejected"))
check("no private fields in interactive results", all(not k.startswith("_") for c in rels for k in c))
code, d = call(f"/api/requests/{rid4}/pick", {"key": "new:nz1:good1"})
check("grabbing a blocklisted release refused", code == 400, (code, d))
server.q("DELETE FROM release_blocklist")
config.update({"profile": {"allowed_audio": ["m4b"], "min_kbps": 0}})
ranked, _ = server.find_releases(row(rid4), keep_rejected=True)
rej = {c["release"][:40]: c.get("rejected") for c in ranked}
check("profile rejects mp3 when only m4b allowed", any("isn't an allowed format" in str(v) for v in rej.values()), rej)
config.update({"profile": {"allowed_audio": [], "must_not_contain": ["abridged"]}})
ranked, _ = server.find_releases(row(rid4), keep_rejected=True)
rej = {c["release"][:40]: c.get("rejected") for c in ranked}
check("profile rejects must-not-contain words", any("abridged" in str(v) for v in rej.values()), rej)
config.update({"profile": {"allowed_audio": [], "must_not_contain": [], "min_kbps": 999}})
ranked, _ = server.find_releases(row(rid4), keep_rejected=True)
check("profile minimum bitrate", all("kbps minimum" in str(c.get("rejected")) for c in ranked if c["protocol"] == "usenet"), [c.get("rejected") for c in ranked])
config.update({"profile": {"min_kbps": 0, "preferred_narrators": ["kate reading"]}})
ranked, _ = server.find_releases(row(rid4))
check("preferred narrator raises the score", any("preferred narrator" in w for w in ranked[0]["why"]), ranked[0]["why"])
config.update({"profile": {"preferred_narrators": []}})
# manual import of a chosen subset, replacing the existing copy (old one goes to the recycle bin)
job = DL / "manual" / "job1"
job.mkdir(parents=True)
(job / "The Way of Kings.m4b").write_bytes(b"NEW" * 1000)
(job / "sample.mp3").write_bytes(b"x")
code, d = call(f"/api/requests/{rid4}/files?path=" + urllib.parse.quote(str(job)))
check("manual import lists files", code == 200 and {f["name"] for f in d["files"]} == {"The Way of Kings.m4b", "sample.mp3"}, d)
check("manual import pre-ticks the audio book", [f["name"] for f in d["files"] if f["use"]] == ["The Way of Kings.m4b", "sample.mp3"] or
      any(f["use"] for f in d["files"]))
code, d = call(f"/api/requests/{rid4}/files?path=" + urllib.parse.quote(os.environ["CONFIG_DIR"]))
check("manual import refuses Bookarr's own folders", "refusing" in str(d.get("error")), d)
server.upd(rid4, replace=1)
code, d = call(f"/api/requests/{rid4}/import", {"path": str(job), "files": ["The Way of Kings.m4b"]})
check("manual import works", code == 200 and (dest / "The Way of Kings.m4b").read_bytes().startswith(b"NEW"), (code, d))
check("replaced copy went to the recycle bin", any(core.recycle_dir().rglob("The Way of Kings.m4b")))
check("unticked file not imported", not (dest / "sample.mp3").exists())
time.sleep(1)
check("request done after manual import", row(rid4)["status"] == "done", row(rid4)["detail"])
# problem report and re-download
code, d = call("/api/issues", {"asin": "B003P2WO5E", "kind": "audiobook", "type": "bad_audio", "message": "chapter 12 skips"})
code2, d2 = call("/api/issues")
iss = (d2.get("issues") or [{}])[0]
check("problem report saved", code == 200 and iss.get("type") == "bad_audio" and iss.get("status") == "open", (code, d, iss))
code, d = call("/api/issues", {"asin": "../../x", "kind": "audiobook", "type": "bad_audio"})
check("problem report with a bad ASIN refused", code == 400)
code, d = call(f"/api/issues/{iss['id']}/resolve", {"action": "redownload"})
r4 = server.q("SELECT * FROM requests WHERE asin='B003P2WO5E' AND kind='audiobook' AND status NOT IN ('cancelled','declined') ORDER BY id DESC")[0]
check("re-download sets the request searching with replace", code == 200 and r4["status"] == "searching" and r4["replace"] == 1, (code, r4["status"], r4["replace"]))
check("issue marked resolved", call("/api/issues")[1]["issues"][0]["status"] == "resolved")
api_srv.shutdown()

# 9: import lists, calendar + iCal, Send to Kindle errors, extra ebook folder
import lists as L  # noqa: E402
api_srv = _TS(("127.0.0.1", 0), server.Handler)
threading.Thread(target=api_srv.serve_forever, daemon=True).start()
API = f"http://127.0.0.1:{api_srv.server_address[1]}"
server.q("UPDATE requests SET status='cancelled'")
catalog.search = lambda q: [dict(FAKE_BOOK, authors=["Brandon Sanderson"])] if "Kings" in q else []
L.IMPLEMENTATIONS["goodreads"]  # exists
orig_items = L.ImportList.items
def fake_items(self):
    if self.cfg["implementation"] == "goodreads":
        return self._rss(BASE + "/gr/review/list_rss/123", author_tag="author_name")
    return orig_items(self)
L.ImportList.items = fake_items
config.update({"import_lists": [{"id": "l1", "implementation": "goodreads", "name": "Shelf", "enabled": True, "kinds": "audiobook",
                                 "interval_hours": 6, "user_id": "123", "shelf": "to-read"}]})
check("list test reads the shelf", "2 books" in L.get(config.get("import_lists")[0]).test())
server.sync_lists(force_id="l1")
got = server.q("SELECT * FROM requests WHERE requested_by='List: Shelf'")
check("list requested the matching book", len(got) == 1 and got[0]["title"] == "The Way of Kings", [g["title"] for g in got])
check("list request skips approval", got and got[0]["status"] in ("searching", "upcoming"), got and got[0]["status"])
items = {r["title"]: r["status"] for r in server.q("SELECT * FROM list_items")}
check("unmatched list book remembered as no match", items.get("Some Unknown Book") == "no match", items)
server.q("UPDATE requests SET status='cancelled' WHERE requested_by='List: Shelf'")
server.sync_lists(force_id="l1")
check("cancelled list book isn't requested again", len(server.q("SELECT * FROM requests WHERE requested_by='List: Shelf' AND status!='cancelled'")) == 0)
# calendar from a monitored series
catalog.series = lambda key: {"asin": key, "title": "Stormlight", "books": [dict(FAKE_BOOK, asin="B0FUTURE01", title="Wind, and Truth; Part 2",
                                                                                    release=(datetime.date.today() + datetime.timedelta(days=30)).isoformat())]}
import datetime  # noqa: E402
server.q("INSERT INTO monitors (type, key, name, kinds, user_id, created, last_check) VALUES ('series','B0SERIES01','Stormlight','[\"audiobook\"]',0,?,?)", time.time(), time.time())
server.state.pop("calendar", None)
code, d = call("/api/calendar")
check("calendar shows the monitored release", code == 200 and any(b["asin"] == "B0FUTURE01" for b in d["items"]), d)
server.q("INSERT OR IGNORE INTO users (id, plex_id, username, admin, created) VALUES (0, 'api', 'api', 1, ?)", time.time())
code, d = call("/api/me/ical", {})
tok = d.get("token", "")
with _ur.urlopen(API + "/calendar.ics?token=" + tok) as r:
    ics = r.read().decode()
check("iCal feed works with the token", "BEGIN:VEVENT" in ics and "SUMMARY:Wind\\, and Truth\\; Part 2" in ics, ics[:300])
try:
    _ur.urlopen(API + "/calendar.ics?token=wrongwrongwrongwrong"); check("iCal refuses a bad token", False)
except urllib.error.HTTPError as e:
    check("iCal refuses a bad token", e.code == 404)
code, d = call("/api/kindle", {"asin": "B003P2WO5E"})
check("Send to Kindle explains what's missing", code == 400 and "Kindle email" in d.get("error", ""), d)
# extra ebook folder
extra = TMP / "calibre"
config.update({"media": {"ebook_copy_folder": str(extra)}})
job = DL / "eb" / "job"; job.mkdir(parents=True)
(job / "The Way of Kings.epub").write_bytes(b"EPUB")
core.import_files("ebook", dict(FAKE_BOOK, kind="ebook"), str(job), mapped=True)
check("ebook also placed in the extra folder", any(extra.rglob("*.epub")))
api_srv.shutdown()

# 10: RSS sync
server.q("UPDATE requests SET status='cancelled'")
server.q("DELETE FROM release_blocklist")
config.update({"rules": {"protocol": "usenet"}, "profile": {}, "indexer_options": {"rss_interval": 0}})
rid5 = req()
server.upd(rid5, status="wanted")
server.rss_sync()
check("RSS sync off when the interval is 0", row(rid5)["status"] == "wanted")
before = RESULTS.count("<rss>")
server.rss_sync(force=True)
r5 = row(rid5)
check("RSS sync read the feed", RESULTS.count("<rss>") > before)
check("RSS sync grabbed the waiting book", r5["status"] == "ready" and "RSS sync" in r5["detail"], r5["detail"])

# 11: Prowlarr app sync (Readarr compatible API) and single sign-on
api_srv = _TS(("127.0.0.1", 0), server.Handler)
threading.Thread(target=api_srv.serve_forever, daemon=True).start()
API = f"http://127.0.0.1:{api_srv.server_address[1]}"


def call2(method, path, body=None, headers=None):
    req = _ur.Request(API + path, data=json.dumps(body).encode() if body is not None else None, method=method,
                      headers={"X-Api-Key": "k", "Content-Type": "application/json", **(headers or {})})
    try:
        with _ur.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


code, d = call2("GET", "/api/v1/system/status")
check("Prowlarr: status", code == 200 and d.get("version"))
code, d = call2("GET", "/api/v1/indexer/schema")
tz = next((x for x in d if x["implementation"] == "Torznab"), {})
check("Prowlarr: schema has Newznab and Torznab with sync fields", {x["implementation"] for x in d} == {"Newznab", "Torznab"}
      and {"baseUrl", "apiPath", "apiKey", "categories", "minimumSeeders", "seedCriteria.seedRatio"} <= {f["name"] for f in tz["fields"]})
push = {"name": "TrackerX (Prowlarr)", "implementation": "Torznab", "enableRss": True, "enableAutomaticSearch": True, "priority": 20,
        "fields": [{"name": "baseUrl", "value": "http://prowlarr:9696/7/"}, {"name": "apiPath", "value": "/api"},
                   {"name": "apiKey", "value": "PROWKEY"}, {"name": "categories", "value": [3030, 7020]},
                   {"name": "minimumSeeders", "value": 2}, {"name": "seedCriteria.seedRatio", "value": None}]}
check("Prowlarr: test", call2("POST", "/api/v1/indexer/test", push)[0] == 200)
code, d = call2("POST", "/api/v1/indexer", push)
pid = d.get("id")
check("Prowlarr: create", code == 201 and pid, (code, d))
ours = next((i for i in config.get("indexers") if i.get("prowlarr_id") == pid), {})
check("Prowlarr: indexer added as Torznab with categories split", ours.get("implementation") == "torznab" and ours.get("cat_audiobook") == "3030"
      and ours.get("cat_ebook") == "7020" and ours.get("api_key") == "PROWKEY" and ours.get("min_seeders") == 2, ours)
code, d = call2("GET", "/api/v1/indexer")
check("Prowlarr: list echoes fields with the key hidden", code == 200 and len(d) == 1 and
      {f["name"]: f["value"] for f in d[0]["fields"]}.get("apiKey") == "********" and
      {f["name"]: f["value"] for f in d[0]["fields"]}.get("baseUrl") == "http://prowlarr:9696/7/")
push2 = dict(push, priority=10, fields=[dict(f, value="********") if f["name"] == "apiKey" else f for f in push["fields"]])
code, d = call2("PUT", f"/api/v1/indexer/{pid}", push2)
ours = next((i for i in config.get("indexers") if i.get("prowlarr_id") == pid), {})
check("Prowlarr: update keeps the saved key", code == 202 and ours.get("priority") == 10 and ours.get("api_key") == "PROWKEY", (code, ours.get("priority")))
saved = server.clean_settings({"indexers": config.public()["indexers"]})
check("editing in Settings keeps Prowlarr's link", any(i.get("prowlarr_id") == pid for i in saved["indexers"]))
code, _ = call2("GET", "/api/v1/indexer", headers={"X-Api-Key": "wrong"})
check("Prowlarr: wrong API key refused", code == 401)
check("Prowlarr: delete", call2("DELETE", f"/api/v1/indexer/{pid}")[0] == 200 and not any(i.get("prowlarr_id") for i in config.get("indexers")))
check("PUT outside the Prowlarr API refused", call2("PUT", "/api/settings", {})[0] == 404)
# single sign-on
import oidc  # noqa: E402
config.update({"general": {"app_url": API}, "oidc": {"enabled": True, "name": "MockID", "issuer": BASE + "/oidc", "client_id": "bookarr",
                                                       "client_secret": "s3cret", "admin_group": "bookarr-admins", "auto_create": True}})
check("SSO test finds the provider", "Found" in oidc.test({"issuer": BASE + "/oidc"}))
code, d = call2("GET", "/api/auth/methods")
check("login page offers SSO", d.get("oidc") == "MockID")


class NoRedirect(_ur.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


opener = _ur.build_opener(NoRedirect)
try:
    opener.open(API + "/api/auth/oidc/start"); start = None
except urllib.error.HTTPError as e:
    start = e
loc = start.headers["Location"]; ck = start.headers["Set-Cookie"].split(";")[0]
qd = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(loc).query))
check("SSO start redirects to the provider with PKCE", loc.startswith(BASE + "/oidc/auth") and qd.get("code_challenge_method") == "S256" and ck.startswith("bk_oidc="))
OIDC["nonce"] = qd["nonce"]
try:
    opener.open(_ur.Request(API + f"/api/auth/oidc/callback?state={qd['state']}&code=abc", headers={"Cookie": ck}))
except urllib.error.HTTPError as e:
    cb = e
sess = (cb.headers.get("Set-Cookie") or "").split(";")[0]
check("SSO callback signs you in", cb.code == 302 and cb.headers["Location"] == "/" and sess.startswith("bk_session="), cb.headers.get("Location"))
with _ur.urlopen(_ur.Request(API + "/api/me", headers={"Cookie": sess})) as r:
    me = json.loads(r.read())
check("SSO user created as admin from the group", me.get("username") == "sso-user" and me.get("admin") == 1, me)
try:
    opener.open(_ur.Request(API + f"/api/auth/oidc/callback?state=forged&code=abc", headers={"Cookie": "bk_oidc=forged"}))
except urllib.error.HTTPError as e:
    bad = e
check("SSO refuses a sign in it didn't start", "sso_error" in bad.headers.get("Location", ""))
config.update({"oidc": {"allowed_group": "readers"}})
OIDC["groups"] = ["others"]
try:
    opener.open(API + "/api/auth/oidc/start")
except urllib.error.HTTPError as e:
    st2 = e
q2 = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(st2.headers["Location"]).query)); OIDC["nonce"] = q2["nonce"]
try:
    opener.open(_ur.Request(API + f"/api/auth/oidc/callback?state={q2['state']}&code=abc", headers={"Cookie": st2.headers["Set-Cookie"].split(";")[0]}))
except urllib.error.HTTPError as e:
    cb2 = e
check("SSO allowed-group rule enforced", "isn%27t%20in%20the%20group" in cb2.headers.get("Location", "") or "group" in urllib.parse.unquote(cb2.headers.get("Location", "")))
check("client secret masked", config.public()["oidc"]["client_secret"] == config.MASK)
api_srv.shutdown()

# 12: security regressions (OWASP review of 1.2)
api_srv = _TS(("127.0.0.1", 0), server.Handler)
threading.Thread(target=api_srv.serve_forever, daemon=True).start()
API = f"http://127.0.0.1:{api_srv.server_address[1]}"
code, d = call2("POST", "/api/me/notify", {"discord_id": "1> @everyone <"})
check("Discord id must be a number", code == 400, (code, d))
code, d = call2("POST", "/api/me/notify", {"telegram_chat": "@somechannel"})
check("Telegram chat id must be a number", code == 400)
code, d = call2("POST", "/api/me/notify", {"discord_id": "123456789012345678", "telegram_chat": "-100123"})
check("valid ids accepted", code == 200, d)
rid9 = req()
code, d = call2("GET", f"/api/requests/{rid9}/files?path=/etc")
check("manual import can't list folders outside the media share", "only looks inside" in str(d.get("error")), d)
code, d = call2("POST", f"/api/requests/{rid9}/import", {"path": "/etc", "files": ["passwd"]})
check("manual import can't import from outside the media share", code == 400 and "only looks inside" in str(d.get("error")), d)
api_srv.shutdown()

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
