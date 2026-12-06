"""Indexers, Sonarr style: a list of configured indexers, each one of these implementations.

Every implementation returns candidates in one shape so core.score() can rank them together:
  key, protocol (torrent|usenet), indexer, indexer_name, title, release, authors, narrators, series,
  filetype, size, seeders, lang, free, vip, minutes, age_days
Fields starting with "_" (download links, which can carry API keys) are private: the API strips them.
"""
import json
import re
import secrets
import time
import urllib.parse
import xml.etree.ElementTree as ET

import config
import core

NS = {"newznab": "http://www.newznab.com/DTD/2010/feeds/attributes/",
      "torznab": "http://torznab.com/schemas/2015/feed"}
CATS = {"audiobook": "3030", "ebook": "7020"}
AUDIO_TYPES = ("m4b", "mp3", "m4a", "flac", "ogg", "opus", "aac")
EBOOK_TYPES = ("epub", "azw3", "mobi", "pdf", "azw", "cbz")
LANGS = {"english": "ENG", "en": "ENG", "eng": "ENG", "german": "GER", "deutsch": "GER", "french": "FRE",
         "spanish": "SPA", "dutch": "DUT", "italian": "ITA"}

# Field types: text, password (secret), number, bool, select:a,b
COMMON = [
    ("name", "Name", "text", "", ""),
    ("enabled", "Enable", "bool", "Use this indexer for searches.", True),
    ("priority", "Priority", "number", "1 to 50, lower is preferred when two releases score the same.", 25),
    ("rss", "RSS sync", "bool", "Check this indexer's newest releases every few minutes for books you're waiting for.", True),
]
IMPLEMENTATIONS = {
    "myanonamouse": {
        "label": "MyAnonamouse", "protocol": "torrent", "info": "Private audiobook and ebook tracker. Adds MAM's unsatisfied limit guard, VIP and wedge options and IP keepalive.",
        "fields": [("session", "Session (mam_id)", "password", "MAM: Preferences, Security. Create a session locked to your ASN and tick “Allow session to set dynamic seedbox”.", ""),
                   ("keepalive", "Keep my IP registered", "bool", "Tells MAM your current IP once an hour (dynamic seedbox).", True)],
    },
    "prowlarr": {
        "label": "Prowlarr", "protocol": "both", "info": "Searches every indexer you have in Prowlarr (Usenet and torrent) in one go.",
        "fields": [("url", "URL", "text", "e.g. http://prowlarr:9696", ""),
                   ("api_key", "API key", "password", "Prowlarr: Settings, General, API Key.", ""),
                   ("cat_audiobook", "Audiobook categories", "text", "Comma separated Newznab categories.", "3030"),
                   ("cat_ebook", "Ebook categories", "text", "", "7020"),
                   ("indexer_ids", "Only these Prowlarr indexer ids", "text", "Optional, comma separated. Empty searches all of them.", "")],
    },
    "newznab": {
        "label": "Newznab", "protocol": "usenet", "info": "Any Usenet indexer (NZBGeek, DrunkenSlug, NZBFinder, nzb.su...) or a Prowlarr Newznab feed.",
        "fields": [("url", "URL", "text", "The indexer's address, e.g. https://api.nzbgeek.info", ""),
                   ("api_path", "API path", "text", "Almost always /api.", "/api"),
                   ("api_key", "API key", "password", "", ""),
                   ("cat_audiobook", "Audiobook categories", "text", "Comma separated, usually 3030.", "3030"),
                   ("cat_ebook", "Ebook categories", "text", "Usually 7020.", "7020"),
                   ("daily_limit", "API calls per day", "number", "0 for no limit. Set this if your indexer caps API hits.", 0)],
    },
    "torznab": {
        "label": "Torznab", "protocol": "torrent", "info": "Any torrent tracker through Prowlarr or Jackett (their Torznab feed address).",
        "fields": [("url", "URL", "text", "Feed address, e.g. http://prowlarr:9696/5/", ""),
                   ("api_path", "API path", "text", "", "/api"),
                   ("api_key", "API key", "password", "", ""),
                   ("cat_audiobook", "Audiobook categories", "text", "", "3030"),
                   ("cat_ebook", "Ebook categories", "text", "", "7020"),
                   ("min_seeders", "Minimum seeders", "number", "", 1)],
    },
}
_hits = {}


class IndexerError(RuntimeError):
    pass


def schema():
    return {k: {"label": v["label"], "protocol": v["protocol"], "info": v["info"],
                "fields": [dict(key=f[0], label=f[1], type=f[2], help=f[3], default=f[4]) for f in COMMON + v["fields"]]}
            for k, v in IMPLEMENTATIONS.items()}


def configured(enabled_only=True):
    return [i for i in config.get("indexers") or [] if i.get("implementation") in IMPLEMENTATIONS and (i.get("enabled") or not enabled_only)]


def by_id(iid):
    return next((i for i in config.get("indexers") or [] if i.get("id") == iid), None)


def new_id():
    return secrets.token_hex(4)


def get(cfg):
    return {"myanonamouse": MyAnonamouse, "prowlarr": Prowlarr, "newznab": Newznab, "torznab": Torznab}[cfg["implementation"]](cfg)


def mam():
    """The first enabled MyAnonamouse indexer (for the guard, VIP and keepalive), or None."""
    return next((i for i in configured() if i["implementation"] == "myanonamouse" and i.get("session")), None)


# ---------------------------------------------------------------- release name parsing

def _fmt_size(n):
    n = float(n or 0)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or unit == "TiB":
            return f"{n:.1f} {unit}"
        n /= 1024


def _age(date):
    try:
        from email.utils import parsedate_to_datetime
        from datetime import datetime
        ts = parsedate_to_datetime(date).timestamp() if "," in date else datetime.fromisoformat(date.replace("Z", "+00:00")).timestamp()
        return round((time.time() - ts) / 86400, 2)
    except (TypeError, ValueError, AttributeError):
        return None


def parse(name, kind, attrs=None, book=None):
    """Release name -> title, authors, narrators, filetype, language. The requested book decides which part of
    "A - B" is the author, since releases come as "Author - Title" and "Title - Series" alike."""
    attrs = attrs or {}
    raw = (name or "").strip()
    text = raw
    if " " not in raw:                                                     # Author.Name-Title.Words-2010-GROUP
        text = re.sub(r"-[A-Za-z0-9]{2,12}$", "", text)
        text = re.sub(r"[._]+", " ", text).replace("-", " - ")
    types = AUDIO_TYPES if kind == "audiobook" else EBOOK_TYPES
    ft = next((t for t in types if re.search(rf"\b{t}\b", text, re.I)), "")
    narr = re.search(r"\((?:read|narrated|narr\.?|performed)\s+by\s+([^)]+)\)|\b(?:read|narrated)\s+by\s+([^\[\](){}-]+)", text, re.I)
    narrators = [x.strip() for x in re.split(r",|&| and ", (narr.group(1) or narr.group(2)))] if narr else []
    t = re.sub(r"\((?:read|narrated|narr\.?|performed)\s+by[^)]*\)|\b(?:read|narrated)\s+by\s+[^\[\](){}-]+", " ", text, flags=re.I)
    # Usenet posts often carry file names and encoder notes: "... .vol003+04.PAR2 UA NMR 64 44 m", "01.mp3"
    t = re.sub(r"\.?\bvol\d+\+\d+\b", " ", t, flags=re.I)
    t = re.sub(r"\.(?:par2|nzb|rar|zip|r\d\d|sfv|nfo|" + "|".join(AUDIO_TYPES + EBOOK_TYPES) + r")\b", " ", t, flags=re.I)
    t = re.sub(r"\b(?:UA|NMR|MP3|AAC|\d{2}\s\d{2}\s[msj])\b|\b\d{2,3}\s?k(?:bps)?\b", " ", t, flags=re.I)
    t = re.sub(r"\s\d{1,3}\s*$", "", t.strip())                                    # trailing part number "01"
    t = re.sub(r"\[[^\]]*\]|\{[^}]*\}", " ", t)
    t = re.sub(r"\b(?:unabridged|retail|audiobook|ebook|" + "|".join(AUDIO_TYPES + EBOOK_TYPES) +
               r"|\d{2,3}\s?kbps|vbr|cbr)\b", " ", t, flags=re.I)
    t = re.sub(r"\(\s*(?:19|20)\d\d\s*\)", " ", t)
    t = re.sub(r"\(\s*\)", " ", t)
    t = re.sub(r"(?:\s+-)?\s+(?:19|20)\d\d\s*$", "", re.sub(r"\s+", " ", t).strip(" -_."))
    t = re.sub(r"\s+", " ", t).strip(" -_.")
    authors = [a.strip() for a in re.split(r",|&| and ", attrs.get("author") or "") if a.strip()]
    title = attrs.get("booktitle") or ""
    surname = core.norm(core.clean_author(book.get("author"))).split(" ")[-1] if book and book.get("author") else ""
    if not title:
        parts = [p.strip() for p in re.split(r"\s+-\s+", t) if p.strip()]
        by = re.match(r"(.+?)\s+by\s+(.+)$", t, re.I)
        if len(parts) < 2 and re.search(r"\w-\w", t):
            # "Andy Weir-Project Hail Mary": a dash without spaces, split only if one side is the author
            dash = [p.strip() for p in t.split("-", 1)]
            if surname and any(surname in core.norm(p).split() and len(p.split()) <= 5 for p in dash):
                parts = dash
        a_idx = next((i for i, p in enumerate(parts) if surname and surname in core.norm(p).split()
                      and len(p.split()) <= 5), None) if len(parts) >= 2 else None
        if a_idx is not None:
            authors = authors or [parts[a_idx]]
            title = " - ".join(p for i, p in enumerate(parts) if i != a_idx)
        elif by and (not surname or surname in core.norm(by.group(2))):
            title, authors = by.group(1), authors or [by.group(2)]
        elif len(parts) >= 2 and not book and len(parts[0].split()) <= 5 and not re.search(r"\d", parts[0]):
            authors, title = authors or [parts[0]], " - ".join(parts[1:])
        else:
            title = t
            if surname and surname in core.norm(raw):
                authors = authors or [book["author"]]
    lang = LANGS.get((attrs.get("language") or "").strip().lower(), (attrs.get("language") or "")[:3].upper())
    return dict(title=title.strip(" -"), authors=authors, narrators=narrators, filetype=ft, lang=lang)


def _query_words(book):
    words = core.norm(re.sub(r":.*$", "", book["title"]))
    surname = core.norm(core.clean_author(book.get("author"))).split(" ")[-1] if book.get("author") else ""
    return words, surname


# ---------------------------------------------------------------- implementations

class Base:
    protocol = "torrent"

    def __init__(self, cfg):
        self.cfg = cfg
        self.id = cfg["id"]
        self.name = cfg.get("name") or IMPLEMENTATIONS[cfg["implementation"]]["label"]

    def cand(self, **kw):
        c = dict(indexer=self.id, indexer_name=self.name, indexer_impl=self.cfg["implementation"],
                 priority=int(self.cfg.get("priority") or 25), series=[], free=False, vip=False,
                 snatched=False, minutes=0, age_days=None, narrators=[], authors=[], lang="")
        c.update(kw)
        return c

    def can_grab(self, kind):
        """None if a download may start now, else the reason to wait."""
        return None

    def rss(self, kind):
        """Newest releases, without search words (for RSS sync). Raw items for cands_for()."""
        return []

    def cands_for(self, raw, kind, book):
        return raw


class MyAnonamouse(Base):
    protocol = "torrent"

    def test(self):
        d = core.mam_call("/jsonLoad.php", session=self.cfg.get("session"))
        return f"Signed in as {d.get('username')} ({d.get('classname')}), ratio {d.get('ratio')}."

    def search(self, kind, book):
        out = []
        for t in core.mam_search(kind, book, session=self.cfg.get("session")):
            out.append(self.cand(key=f"mam:{t['tid']}", protocol="torrent", release=t["title"], _tid=t["tid"], **t))
        return out

    def download(self, cand, wedge=False):
        return "torrent", core.mam_torrent(cand["_tid"], wedge=wedge, session=self.cfg.get("session"))

    def rss(self, kind):
        """MAM's newest torrents in the category (one call), already in candidate form."""
        out = []
        for t in core.mam_latest(kind, session=self.cfg.get("session")):
            out.append(self.cand(key=f"mam:{t['tid']}", protocol="torrent", release=t["title"], _tid=t["tid"], **t))
        return out


class _Feed(Base):
    """Newznab and Torznab share the API; only the protocol and download handling differ."""

    def _api(self, params, raw=False, timeout=30):
        base = self.cfg["url"].rstrip("/")
        path = (self.cfg.get("api_path") or "/api").strip()
        if not base.endswith(path.rstrip("/")):
            base += "/" + path.strip("/")
        url = base + "?" + urllib.parse.urlencode({**params, "apikey": self.cfg.get("api_key") or ""})
        try:
            body = core._req(url, timeout=timeout, raw=True)
        except Exception as e:
            raise IndexerError(f"{self.name}: {str(e).replace(self.cfg.get('api_key') or '§', '…')}") from None
        try:
            root = ET.fromstring(body)
        except ET.ParseError:
            if raw:
                return body
            raise IndexerError(f"{self.name}: not a {self.cfg['implementation']} response") from None
        if root.tag == "error":
            raise IndexerError(f"{self.name}: {root.get('description') or 'error ' + str(root.get('code'))}")
        if raw:
            return body                                   # an NZB is XML too: hand back the bytes
        return root

    def _budget_ok(self):
        limit = int(self.cfg.get("daily_limit") or 0)
        day = time.strftime("%Y-%m-%d")
        d, n = _hits.get(self.id, [day, 0])
        if d != day:
            d, n = day, 0
        if limit and n >= limit:
            return False
        _hits[self.id] = [d, n + 1]
        return True

    def test(self):
        root = self._api({"t": "caps"})
        srv = root.find("server")
        # caps often works without a key, so run a tiny search too: that's what checks the API key (as Sonarr does)
        self._api({"t": "search", "q": "test", "cat": self.cfg.get("cat_audiobook") or CATS["audiobook"], "limit": 1})
        return f"{(srv.get('title') if srv is not None else '') or self.name} answered and accepted the API key."

    def search(self, kind, book):
        words, surname = _query_words(book)
        cat = (self.cfg.get("cat_" + kind) or CATS[kind]).replace(" ", "")
        found = []
        for qtext in (f"{words} {surname}".strip(), words):
            if not self._budget_ok():
                raise IndexerError(f"{self.name}: daily API limit reached")
            root = self._api({"t": "search", "q": qtext, "cat": cat, "extended": 1, "limit": 100})
            found = root.findall("./channel/item")
            if found or not surname:
                break
        return self.cands_for(found, kind, book)

    def rss(self, kind):
        """Newest releases in the category (no search words): Sonarr's RSS sync."""
        if not self._budget_ok():
            return []
        cat = (self.cfg.get("cat_" + kind) or CATS[kind]).replace(" ", "")
        return self._api({"t": "search", "cat": cat, "extended": 1, "limit": 100}).findall("./channel/item")

    def cands_for(self, found, kind, book):
        out = []
        for item in found:
            a = {x.get("name"): x.get("value") for x in item.findall("newznab:attr", NS) + item.findall("torznab:attr", NS)}
            name = item.findtext("title") or ""
            guid = a.get("guid") or (item.findtext("guid") or "").rstrip("/").rsplit("/", 1)[-1]
            enc = item.find("enclosure")
            link = item.findtext("link") or (enc.get("url") if enc is not None else "")
            size = int(a.get("size") or (enc.get("length") if enc is not None else 0) or item.findtext("size") or 0)
            p = parse(name, kind, a, book)
            c = self.cand(key=f"{self.cfg['implementation'][:3]}:{self.id}:{guid or link[-40:]}", protocol=self.protocol,
                          release=name, guid=guid, size=_fmt_size(size), age_days=_age(a.get("usenetdate") or item.findtext("pubDate")),
                          _link=a.get("magneturl") or link, **p)
            if self.protocol == "usenet":
                c["grabs"] = int(a.get("grabs") or 0)
                c["seeders"] = max(1, min(c["grabs"], 50))
            else:
                c["seeders"] = int(a.get("seeders") or 0)
                if c["seeders"] < int(self.cfg.get("min_seeders") or 1):
                    continue
                c["free"] = a.get("downloadvolumefactor") == "0"
            out.append(c)
        return out


class Newznab(_Feed):
    protocol = "usenet"

    def download(self, cand, wedge=False):
        data = self._api({"t": "get", "id": cand["guid"]}, raw=True, timeout=60) if cand.get("guid") \
            else core._req(safe_link(self.cfg, cand["_link"]), raw=True, timeout=60, limit=20 * 1048576)
        if isinstance(data, ET.Element) or b"<nzb" not in data[:5000]:
            raise IndexerError(f"{self.name}: didn't return an NZB")
        return "nzb", data


def safe_link(cfg, link):
    """Download links come from the indexer's reply. Only fetch http(s) links on the indexer's own host
    (Prowlarr and Jackett proxy every download), so a bad indexer can't make Bookarr call other machines."""
    if link.startswith("magnet:"):
        return link
    u, home = urllib.parse.urlparse(link), urllib.parse.urlparse(cfg.get("url") or "")
    if u.scheme not in ("http", "https") or not u.hostname or u.hostname.lower() != (home.hostname or "").lower():
        raise IndexerError(f"{cfg.get('name')}: refused a download link on another host ({u.hostname or u.scheme})")
    return link


class Torznab(_Feed):
    protocol = "torrent"

    def download(self, cand, wedge=False):
        link = safe_link(self.cfg, cand["_link"])
        if link.startswith("magnet:"):
            return "magnet", link.encode()
        data = core._req(link, raw=True, timeout=60, limit=20 * 1048576)
        if not data.startswith(b"d"):
            raise IndexerError(f"{self.name}: didn't return a .torrent file")
        return "torrent", data


class Prowlarr(Base):
    protocol = "both"

    def _get(self, path, **params):
        url = self.cfg["url"].rstrip("/") + path + ("?" + urllib.parse.urlencode(params, doseq=True) if params else "")
        try:
            return json.loads(core._req(url, headers={"X-Api-Key": self.cfg.get("api_key") or ""}, raw=True, timeout=90) or b"null")
        except Exception as e:
            raise IndexerError(f"{self.name}: {e}") from None

    def test(self):
        st = self._get("/api/v1/system/status")
        ixs = self._get("/api/v1/indexer")
        on = [i for i in ixs if i.get("enable")]
        return f"Prowlarr {st.get('version')}, {len(on)} enabled indexers."

    def search(self, kind, book):
        words, surname = _query_words(book)
        cats = [c.strip() for c in (self.cfg.get("cat_" + kind) or CATS[kind]).split(",") if c.strip()]
        params = {"query": f"{words} {surname}".strip(), "type": "search", "categories": cats, "limit": 100}
        ids = [x.strip() for x in str(self.cfg.get("indexer_ids") or "").split(",") if x.strip()]
        if ids:
            params["indexerIds"] = ids
        res = self._get("/api/v1/search", **params) or []
        if not res and surname:
            params["query"] = words
            res = self._get("/api/v1/search", **params) or []
        return self.cands_for(res, kind, book)

    def rss(self, kind):
        cats = [c.strip() for c in (self.cfg.get("cat_" + kind) or CATS[kind]).split(",") if c.strip()]
        params = {"query": "", "type": "search", "categories": cats, "limit": 100}
        ids = [x.strip() for x in str(self.cfg.get("indexer_ids") or "").split(",") if x.strip()]
        if ids:
            params["indexerIds"] = ids
        return self._get("/api/v1/search", **params) or []

    def cands_for(self, res, kind, book):
        out = []
        for r in res:
            proto = "usenet" if r.get("protocol") == "usenet" else "torrent"
            p = parse(r.get("title") or "", kind, {}, book)
            c = self.cand(key=f"pro:{self.id}:{r.get('indexerId')}:{r.get('guid')}", protocol=proto, release=r.get("title") or "",
                          guid=r.get("guid"), size=_fmt_size(r.get("size")), age_days=_age(r.get("publishDate")),
                          _link=r.get("magnetUrl") or r.get("downloadUrl") or "", **p)
            c["indexer_name"] = f"{self.name}: {r.get('indexer') or '?'}"
            c["seeders"] = int(r.get("seeders") or 0) if proto == "torrent" else max(1, min(int(r.get("grabs") or 0), 50))
            if proto == "torrent" and c["seeders"] < 1:
                continue
            out.append(c)
        return out

    def download(self, cand, wedge=False):
        link = safe_link(self.cfg, cand["_link"])
        if link.startswith("magnet:"):
            return "magnet", link.encode()
        data = core._req(link, raw=True, timeout=60, limit=20 * 1048576)
        if cand["protocol"] == "usenet":
            if b"<nzb" not in data[:5000]:
                raise IndexerError(f"{self.name}: didn't return an NZB")
            return "nzb", data
        if data.startswith(b"magnet:"):
            return "magnet", data
        if not data.startswith(b"d"):
            raise IndexerError(f"{self.name}: didn't return a .torrent file")
        return "torrent", data
