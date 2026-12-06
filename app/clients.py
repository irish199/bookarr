"""Download clients, Sonarr style: a list of configured clients, each one of these implementations.

Every client takes a payload from an indexer ("torrent" bytes, "magnet" link or "nzb" bytes) and reports
progress in one shape:
  {"state": queued|downloading|seeding|processing|completed|failed|missing, "progress": 0..1,
   "path": finished files as the client sees them, "message": text, "eta": seconds or None, "seeds": int}
"""
import base64
import http.cookiejar
import json
import re
import secrets
import urllib.error
import urllib.parse
import urllib.request
import uuid

import config
import core

COMMON = [
    ("name", "Name", "text", "", ""),
    ("enabled", "Enable", "bool", "", True),
    ("priority", "Priority", "number", "1 to 50. With several clients for one protocol, the lowest number is used.", 1),
]
CATS = [
    ("category_audiobook", "Audiobook category", "text", "", "audiobooks"),
    ("category_ebook", "Ebook category", "text", "", "ebooks"),
]
IMPLEMENTATIONS = {
    "qbittorrent": {"label": "qBittorrent", "protocol": "torrent", "fields": [
        ("url", "URL", "text", "Web UI address, e.g. http://qbittorrent:8080", ""),
        ("username", "Username", "text", "", ""), ("password", "Password", "password", "", ""), *CATS,
        ("save_path_audiobook", "Audiobook save path", "text", "Optional. Empty uses the category's own folder.", ""),
        ("save_path_ebook", "Ebook save path", "text", "Optional.", "")]},
    "transmission": {"label": "Transmission", "protocol": "torrent", "fields": [
        ("url", "URL", "text", "e.g. http://transmission:9091 (the RPC path /transmission/rpc is added for you)", ""),
        ("username", "Username", "text", "", ""), ("password", "Password", "password", "", ""), *CATS,
        ("save_path_audiobook", "Audiobook download folder", "text", "Optional. Empty uses Transmission's default.", ""),
        ("save_path_ebook", "Ebook download folder", "text", "Optional.", "")]},
    "deluge": {"label": "Deluge", "protocol": "torrent", "fields": [
        ("url", "URL", "text", "Web UI address, e.g. http://deluge:8112", ""),
        ("password", "Web UI password", "password", "", ""), *CATS,
        ("save_path_audiobook", "Audiobook download folder", "text", "Optional.", ""),
        ("save_path_ebook", "Ebook download folder", "text", "Optional.", "")]},
    "sabnzbd": {"label": "SABnzbd", "protocol": "usenet", "fields": [
        ("url", "URL", "text", "e.g. http://sabnzbd:8080", ""),
        ("api_key", "API key", "password", "SABnzbd: Config, General, Security, API Key.", ""), *CATS,
        ("remove_completed", "Remove completed", "bool", "Delete the job folder and history entry after a successful import.", True)]},
    "nzbget": {"label": "NZBGet", "protocol": "usenet", "fields": [
        ("url", "URL", "text", "e.g. http://nzbget:6789", ""),
        ("username", "Username", "text", "", "nzbget"), ("password", "Password", "password", "", ""), *CATS,
        ("remove_completed", "Remove completed", "bool", "Delete the job folder and history entry after a successful import.", True)]},
}


def schema():
    return {k: {"label": v["label"], "protocol": v["protocol"],
                "fields": [dict(key=f[0], label=f[1], type=f[2], help=f[3], default=f[4]) for f in COMMON + v["fields"]]}
            for k, v in IMPLEMENTATIONS.items()}


def configured(enabled_only=True):
    return [c for c in config.get("download_clients") or [] if c.get("implementation") in IMPLEMENTATIONS and (c.get("enabled") or not enabled_only)]


def by_id(cid):
    return next((c for c in config.get("download_clients") or [] if c.get("id") == cid), None)


def for_protocol(protocol):
    """The enabled client to use for a protocol (lowest priority number wins), or None."""
    cs = sorted((c for c in configured() if IMPLEMENTATIONS[c["implementation"]]["protocol"] == protocol),
                key=lambda c: int(c.get("priority") or 1))
    return cs[0] if cs else None


def get(cfg):
    return {"qbittorrent": QBittorrent, "transmission": Transmission, "deluge": Deluge,
            "sabnzbd": SABnzbd, "nzbget": NZBGet}[cfg["implementation"]](cfg)


def new_id():
    return secrets.token_hex(4)


def host_of(cfg):
    return urllib.parse.urlparse(cfg.get("url") or "").hostname or ""


def _magnet_hash(link):
    m = re.search(r"xt=urn:btih:([0-9a-zA-Z]+)", link)
    if not m:
        raise RuntimeError("magnet link has no info hash")
    h = m.group(1)
    if len(h) == 32:                                   # base32 form
        h = base64.b32decode(h.upper()).hex()
    return h.lower()


def payload_hash(kind, payload):
    return core.infohash(payload) if kind == "torrent" else _magnet_hash(payload.decode())


def _multipart(fields, files):
    boundary = uuid.uuid4().hex
    parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode() for k, v in fields.items()]
    for k, (fname, ctype, data) in files.items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"; filename="{fname}"\r\n'
                     f"Content-Type: {ctype}\r\n\r\n".encode() + data + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


class Base:
    def __init__(self, cfg):
        self.cfg = cfg
        self.url = (cfg.get("url") or "").rstrip("/")
        self.name = cfg.get("name") or IMPLEMENTATIONS[cfg["implementation"]]["label"]
        if not self.url:
            raise RuntimeError(f"{self.name}: no URL set")

    def category(self, kind):
        return self.cfg.get(f"category_{kind}") or ("audiobooks" if kind == "audiobook" else "ebooks")

    def save_path(self, kind):
        return self.cfg.get(f"save_path_{kind}") or ""

    def finished(self, download_id):
        """Called after a successful import (usenet clients clean up here)."""


# ---------------------------------------------------------------- torrent clients

class QBittorrent(Base):
    def __init__(self, cfg):
        super().__init__(cfg)
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        body = urllib.parse.urlencode({"username": cfg.get("username") or "", "password": cfg.get("password") or ""}).encode()
        r = self.op.open(urllib.request.Request(self.url + "/api/v2/auth/login", data=body, headers={"Referer": self.url}), timeout=20).read()
        if b"Fails" in r:
            raise RuntimeError(f"{self.name}: login failed")

    def _get(self, path, **params):
        return json.loads(self.op.open(self.url + path + ("?" + urllib.parse.urlencode(params) if params else ""), timeout=30).read() or b"null")

    def _post(self, path, fields):
        return self.op.open(urllib.request.Request(self.url + path, data=urllib.parse.urlencode(fields).encode()), timeout=30).read()

    def test(self):
        return f"Connected to qBittorrent {self.op.open(self.url + '/api/v2/app/version', timeout=10).read().decode()}."

    def add(self, kind, ptype, payload, name):
        h = payload_hash(ptype, payload)
        if self._get("/api/v2/torrents/info", hashes=h):
            return h
        cat = self.category(kind)
        if cat not in (self._get("/api/v2/torrents/categories") or {}):
            self._post("/api/v2/torrents/createCategory", {"category": cat, "savePath": self.save_path(kind)})
        fields = {"category": cat, "autoTMM": "true"}
        if ptype == "magnet":
            fields["urls"] = payload.decode()
            body, ctype = _multipart(fields, {})
        else:
            body, ctype = _multipart(fields, {"torrents": ("book.torrent", "application/x-bittorrent", payload)})
        r = self.op.open(urllib.request.Request(self.url + "/api/v2/torrents/add", data=body, headers={"Content-Type": ctype}), timeout=60).read()
        if b"Fails" in r:
            raise RuntimeError(f"{self.name} refused the torrent")
        return h

    def status(self, h):
        t = self._get("/api/v2/torrents/info", hashes=h)
        if not t:
            return {"state": "missing", "progress": 0, "message": "not in qBittorrent"}
        t = t[0]
        bad = t["state"] in ("error", "missingFiles")
        busy = t["state"] in ("moving", "checkingUP", "checkingDL", "checkingResumeData", "metaDL")
        done = t["progress"] >= 1 and not busy and not bad
        eta = t.get("eta") or 0
        return {"state": "failed" if bad else ("completed" if done else "downloading"), "progress": t["progress"],
                "path": t.get("content_path"), "message": t["state"], "eta": eta if 0 < eta < 8640000 else None,
                "seeds": t.get("num_seeds", 0)}

    def remove(self, h, delete_files=True):
        self._post("/api/v2/torrents/delete", {"hashes": h, "deleteFiles": "true" if delete_files else "false"})


class Transmission(Base):
    def __init__(self, cfg):
        super().__init__(cfg)
        self.rpc = self.url if self.url.endswith("/rpc") else self.url + "/transmission/rpc"
        self.sid = ""

    def _call(self, method, **args):
        auth = base64.b64encode(f"{self.cfg.get('username') or ''}:{self.cfg.get('password') or ''}".encode()).decode()
        body = json.dumps({"method": method, "arguments": args}).encode()
        for _ in range(2):
            req = urllib.request.Request(self.rpc, data=body, headers={"X-Transmission-Session-Id": self.sid,
                                                                       "Authorization": "Basic " + auth, "Content-Type": "application/json"})
            try:
                d = json.loads(urllib.request.urlopen(req, timeout=30).read())
            except urllib.error.HTTPError as e:
                if e.code == 409:                       # session id handshake
                    self.sid = e.headers.get("X-Transmission-Session-Id", "")
                    continue
                raise RuntimeError(f"{self.name}: HTTP {e.code}") from None
            if d.get("result") != "success":
                raise RuntimeError(f"{self.name}: {d.get('result')}")
            return d.get("arguments") or {}
        raise RuntimeError(f"{self.name}: session handshake failed")

    def test(self):
        return f"Connected to Transmission {self._call('session-get').get('version', '?')}."

    def add(self, kind, ptype, payload, name):
        args = {"labels": [self.category(kind)]}
        if self.save_path(kind):
            args["download-dir"] = self.save_path(kind)
        if ptype == "magnet":
            args["filename"] = payload.decode()
        else:
            args["metainfo"] = base64.b64encode(payload).decode()
        d = self._call("torrent-add", **args)
        t = d.get("torrent-added") or d.get("torrent-duplicate") or {}
        return (t.get("hashString") or payload_hash(ptype, payload)).lower()

    def status(self, h):
        ts = self._call("torrent-get", ids=[h], fields=["percentDone", "status", "downloadDir", "name", "eta", "error",
                                                         "errorString", "peersSendingToUs", "leftUntilDone"]).get("torrents") or []
        if not ts:
            return {"state": "missing", "progress": 0, "message": "not in Transmission"}
        t = ts[0]
        if t.get("error") and t.get("error") >= 3:
            return {"state": "failed", "progress": t["percentDone"], "message": t.get("errorString")}
        done = t["percentDone"] >= 1 and t.get("leftUntilDone", 0) == 0 and t["status"] not in (1, 2)   # not checking
        return {"state": "completed" if done else "downloading", "progress": t["percentDone"],
                "path": f"{t['downloadDir'].rstrip('/')}/{t['name']}", "message": ["stopped", "check queued", "checking", "queued",
                                                                                   "downloading", "seed queued", "seeding"][t["status"]],
                "eta": t["eta"] if t.get("eta", -1) > 0 else None, "seeds": t.get("peersSendingToUs", 0)}

    def remove(self, h, delete_files=True):
        self._call("torrent-remove", ids=[h], **{"delete-local-data": delete_files})


class Deluge(Base):
    def __init__(self, cfg):
        super().__init__(cfg)
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.n = 0
        if not self._call("auth.login", cfg.get("password") or ""):
            raise RuntimeError(f"{self.name}: login failed")
        if not self._call("web.connected"):
            hosts = self._call("web.get_hosts") or []
            if hosts:
                self._call("web.connect", hosts[0][0])

    def _call(self, method, *params):
        self.n += 1
        req = urllib.request.Request(self.url + "/json", data=json.dumps({"method": method, "params": list(params), "id": self.n}).encode(),
                                     headers={"Content-Type": "application/json"})
        d = json.loads(self.op.open(req, timeout=30).read())
        if d.get("error"):
            raise RuntimeError(f"{self.name}: {d['error'].get('message')}")
        return d.get("result")

    def test(self):
        return f"Connected to Deluge {self._call('daemon.get_version') or ''}".strip() + "."

    def add(self, kind, ptype, payload, name):
        opts = {"download_location": self.save_path(kind)} if self.save_path(kind) else {}
        if ptype == "magnet":
            h = self._call("core.add_torrent_magnet", payload.decode(), opts)
        else:
            h = self._call("core.add_torrent_file", "book.torrent", base64.b64encode(payload).decode(), opts)
        h = (h or payload_hash(ptype, payload)).lower()
        try:
            label = self.category(kind).lower()
            if label not in (self._call("label.get_labels") or []):
                self._call("label.add", label)
            self._call("label.set_torrent", h, label)
        except RuntimeError:
            pass                                       # Label plugin not enabled: fine
        return h

    def status(self, h):
        t = self._call("core.get_torrent_status", h, ["progress", "state", "save_path", "name", "eta", "num_seeds", "is_finished"]) or {}
        if not t:
            return {"state": "missing", "progress": 0, "message": "not in Deluge"}
        if t.get("state") == "Error":
            return {"state": "failed", "progress": t["progress"] / 100, "message": "error"}
        done = t.get("is_finished") and t.get("state") not in ("Checking", "Moving")
        return {"state": "completed" if done else "downloading", "progress": t["progress"] / 100,
                "path": f"{t['save_path'].rstrip('/')}/{t['name']}", "message": t.get("state"),
                "eta": t.get("eta") or None, "seeds": t.get("num_seeds", 0)}

    def remove(self, h, delete_files=True):
        self._call("core.remove_torrent", h, delete_files)


# ---------------------------------------------------------------- usenet clients

class SABnzbd(Base):
    def _call(self, mode, body=None, ctype=None, **params):
        key = self.cfg.get("api_key") or ""
        url = f"{self.url}/api?" + urllib.parse.urlencode({"mode": mode, "output": "json", "apikey": key, **params})
        try:
            res = core._req(url, data=body, headers={"Content-Type": ctype} if ctype else None,
                            method="POST" if body else None, timeout=60, raw=True)
        except urllib.error.HTTPError as e:
            text = e.read()[:200].decode("utf-8", "replace").strip()     # SABnzbd says why, e.g. "API Key Incorrect"
            raise RuntimeError(f"{self.name}: {text or 'HTTP ' + str(e.code)}") from None
        except Exception as e:
            raise RuntimeError(f"{self.name}: {str(e).replace(key or '§', '…')}") from None
        d = json.loads(res or b"{}")
        if isinstance(d, dict) and d.get("status") is False:
            raise RuntimeError(f"{self.name}: {d.get('error') or 'refused'}")
        return d

    def test(self):
        v = self._call("version").get("version", "?")
        self._call("queue", limit=1)                    # checks the API key (version doesn't need one)
        cats = self._call("get_cats").get("categories", [])
        missing = [self.category(k) for k in ("audiobook", "ebook") if self.category(k) not in cats]
        warn = f" Warning: SABnzbd has no {', '.join(missing)} categor{'y' if len(missing) == 1 else 'ies'} (it has: {', '.join(c for c in cats if c != '*')}). " \
               "Add them in SABnzbd (Config, Categories) or use an existing one here." if missing else ""
        return f"Connected to SABnzbd {v}.{warn}"

    def add(self, kind, ptype, payload, name):
        if ptype != "nzb":
            raise RuntimeError(f"{self.name} only takes NZBs")
        nzbname = re.sub(r"[^\w .()\-]", "", name)[:120] or "bookarr"
        body, ctype = _multipart({}, {"name": (nzbname + ".nzb", "application/x-nzb", payload)})
        ids = self._call("addfile", body, ctype, cat=self.category(kind), nzbname=nzbname).get("nzo_ids") or []
        if not ids:
            raise RuntimeError(f"{self.name} didn't accept the NZB")
        return ids[0]

    def status(self, nzo):
        for s in self._call("queue", nzo_ids=nzo).get("queue", {}).get("slots", []):
            if s.get("nzo_id") == nzo:
                mb, left = float(s.get("mb") or 0), float(s.get("mbleft") or 0)
                return {"state": "queued" if s.get("status") in ("Queued", "Paused", "Grabbing", "Propagating") else "downloading",
                        "progress": (1 - left / mb) if mb else 0, "message": s.get("status"), "eta": None}
        for s in self._call("history", nzo_ids=nzo).get("history", {}).get("slots", []):
            if s.get("nzo_id") == nzo:
                st = s.get("status")
                if st == "Completed":
                    return {"state": "completed", "progress": 1, "path": s.get("storage"), "message": "Completed"}
                if st == "Failed":
                    return {"state": "failed", "progress": 0, "message": s.get("fail_message") or "failed"}
                return {"state": "processing", "progress": 1, "message": st}
        return {"state": "missing", "progress": 0, "message": "not in SABnzbd"}

    def remove(self, nzo, delete_files=True):
        for mode in ("queue", "history"):
            try:
                self._call(mode, name="delete", value=nzo, del_files=1 if delete_files else 0)
            except RuntimeError:
                pass

    def finished(self, nzo):
        if self.cfg.get("remove_completed", True):
            self.remove(nzo, delete_files=True)


class NZBGet(Base):
    def _call(self, method, *params):
        auth = base64.b64encode(f"{self.cfg.get('username') or ''}:{self.cfg.get('password') or ''}".encode()).decode()
        req = urllib.request.Request(self.url + "/jsonrpc", data=json.dumps({"method": method, "params": list(params)}).encode(),
                                     headers={"Authorization": "Basic " + auth, "Content-Type": "application/json"})
        try:
            d = json.loads(urllib.request.urlopen(req, timeout=60).read())
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"{self.name}: HTTP {e.code}" + (" (check username and password)" if e.code == 401 else "")) from None
        if d.get("error"):
            raise RuntimeError(f"{self.name}: {d['error']}")
        return d.get("result")

    def test(self):
        v = self._call("version")
        cats = [o["Value"] for o in self._call("config") or [] if re.fullmatch(r"Category\d+\.Name", o.get("Name", ""))]
        missing = [self.category(k) for k in ("audiobook", "ebook") if cats and self.category(k) not in cats]
        warn = f" Warning: NZBGet has no {', '.join(missing)} category (it has: {', '.join(cats)})." if missing else ""
        return f"Connected to NZBGet {v}.{warn}"

    def add(self, kind, ptype, payload, name):
        if ptype != "nzb":
            raise RuntimeError(f"{self.name} only takes NZBs")
        nzbname = re.sub(r"[^\w .()\-]", "", name)[:120] or "bookarr"
        nid = self._call("append", nzbname + ".nzb", base64.b64encode(payload).decode(), self.category(kind), 0, False, False, "", 0, "SCORE", [])
        if not nid or nid <= 0:
            raise RuntimeError(f"{self.name} didn't accept the NZB")
        return str(nid)

    def status(self, nid):
        for g in self._call("listgroups", 0) or []:
            if str(g.get("NZBID")) == str(nid):
                size, left = g.get("FileSizeMB") or 0, g.get("RemainingSizeMB") or 0
                st = g.get("Status", "")
                state = "processing" if st.startswith("PP_") or st in ("LOADING_PARS", "VERIFYING_SOURCES", "REPAIRING", "UNPACKING", "MOVING") \
                    else ("queued" if st in ("QUEUED", "PAUSED") else "downloading")
                return {"state": state, "progress": (1 - left / size) if size else 0, "message": st, "eta": None}
        for h in self._call("history", False) or []:
            if str(h.get("NZBID")) == str(nid):
                st = h.get("Status", "")
                if st.startswith("SUCCESS"):
                    return {"state": "completed", "progress": 1, "path": h.get("DestDir") or h.get("FinalDir"), "message": st}
                return {"state": "failed", "progress": 0, "message": st}
        return {"state": "missing", "progress": 0, "message": "not in NZBGet"}

    def remove(self, nid, delete_files=True):
        for cmd in ("GroupFinalDelete", "HistoryFinalDelete"):
            try:
                self._call("editqueue", cmd, "", [int(nid)])
            except (RuntimeError, ValueError):
                pass

    def finished(self, nid):
        if self.cfg.get("remove_completed", True):
            self.remove(nid)
