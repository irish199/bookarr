"""Import lists, Sonarr style: books on a reading list (Goodreads shelf, Hardcover "Want to Read", any RSS feed)
are matched to Audible and requested automatically."""
import json
import re
import secrets
import urllib.parse
import xml.etree.ElementTree as ET

import config
import core

COMMON = [
    ("name", "Name", "text", "", ""),
    ("enabled", "Enable", "bool", "Check this list for new books.", True),
    ("kinds", "Request", "text", "audiobook, ebook, or audiobook,ebook", "audiobook"),
    ("interval_hours", "Check every (hours)", "number", "", 6),
]
IMPLEMENTATIONS = {
    "goodreads": {"label": "Goodreads shelf", "info": "Any Goodreads shelf, e.g. your Want to Read. The profile must be public.",
                  "fields": [("user_id", "Goodreads user id", "text", "The number in your profile address: goodreads.com/user/show/12345678-name", ""),
                             ("shelf", "Shelf", "text", "to-read is Want to Read.", "to-read")]},
    "hardcover": {"label": "Hardcover", "info": "Your Want to Read list on hardcover.app.",
                  "fields": [("token", "API token", "password", "hardcover.app: Settings, Hardcover API. Paste the token (with or without “Bearer”).", "")]},
    "rss": {"label": "RSS feed", "info": "Any RSS feed of books (title and author in each item), e.g. a StoryGraph or library export.",
            "fields": [("url", "Feed URL", "text", "", "")]},
}


def schema():
    return {k: {"label": v["label"], "protocol": "", "info": v["info"],
                "fields": [dict(key=f[0], label=f[1], type=f[2], help=f[3], default=f[4]) for f in COMMON + v["fields"]]}
            for k, v in IMPLEMENTATIONS.items()}


def new_id():
    return secrets.token_hex(4)


def configured(enabled_only=True):
    return [x for x in config.get("import_lists") or [] if x.get("implementation") in IMPLEMENTATIONS and (x.get("enabled") or not enabled_only)]


def get(cfg):
    return ImportList(cfg)


def kinds(cfg):
    return [k for k in re.split(r"[,\s]+", str(cfg.get("kinds") or "audiobook")) if k in ("audiobook", "ebook")] or ["audiobook"]


class ImportList:
    def __init__(self, cfg):
        self.cfg = cfg
        self.name = cfg.get("name") or IMPLEMENTATIONS[cfg["implementation"]]["label"]

    def test(self):
        items = self.items()
        sample = ", ".join(f"{i['title']}" for i in items[:3])
        return f"{len(items)} books on {self.name}" + (f": {sample}…" if sample else ".")

    def items(self):
        """[{title, author, isbn, key}]"""
        impl = self.cfg["implementation"]
        if impl == "goodreads":
            uid = re.sub(r"\D.*$", "", str(self.cfg.get("user_id") or "").strip())
            if not uid:
                raise RuntimeError("Goodreads user id is the number in your profile address")
            url = f"https://www.goodreads.com/review/list_rss/{uid}?" + urllib.parse.urlencode({"shelf": self.cfg.get("shelf") or "to-read"})
            return self._rss(url, author_tag="author_name")
        if impl == "rss":
            return self._rss(self.cfg.get("url") or "")
        if impl == "hardcover":
            tok = str(self.cfg.get("token") or "").strip()
            tok = tok if tok.lower().startswith("bearer ") else "Bearer " + tok
            q = {"query": "query { me { user_books(where: {status_id: {_eq: 1}}, limit: 500) "
                          "{ book { id title contributions(limit: 2) { author { name } } } } } }"}
            body = core._req("https://api.hardcover.app/v1/graphql", data=json.dumps(q).encode(), method="POST", raw=True,
                             headers={"Authorization": tok, "Content-Type": "application/json"}, timeout=30)
            d = json.loads(body)
            if d.get("errors"):
                raise RuntimeError("Hardcover: " + str(d["errors"][0].get("message"))[:150])
            me = (d.get("data") or {}).get("me") or []
            out = []
            for ub in (me[0].get("user_books") if me else []) or []:
                b = ub.get("book") or {}
                authors = [c["author"]["name"] for c in b.get("contributions") or [] if c.get("author")]
                out.append({"title": b.get("title") or "", "author": authors[0] if authors else "", "isbn": "", "key": f"hc:{b.get('id')}"})
            return [x for x in out if x["title"]]
        return []

    def _rss(self, url, author_tag=None):
        if not re.match(r"https?://", url):
            raise RuntimeError("feed URL must start with http:// or https://")
        root = ET.fromstring(core._req(url, raw=True, timeout=30, limit=10 * 1048576))
        out = []
        for it in root.iter("item"):
            title = (it.findtext("title") or "").strip()
            author = (it.findtext(author_tag) if author_tag else "") or it.findtext("author") or \
                it.findtext("{http://purl.org/dc/elements/1.1/}creator") or ""
            if not author_tag and " by " in title and not author:
                title, author = title.rsplit(" by ", 1)
            isbn = (it.findtext("isbn13") or it.findtext("isbn") or "").strip()
            key = (it.findtext("book_id") or it.findtext("guid") or f"{title}|{author}").strip()
            if title:
                out.append({"title": re.sub(r"\s*\(.*?#\d+.*?\)\s*$", "", title), "author": author.strip(), "isbn": isbn, "key": key[:200]})
        return out


def match(item, search):
    """Best Audible match for a list item, or None. search: catalog.search."""
    title = re.sub(r":.*$", "", item["title"])
    surname = core.norm(core.clean_author(item["author"])).split(" ")[-1] if item["author"] else ""
    best, best_s = None, 0
    for b in search(f"{title} {item['author']}".strip())[:25]:
        ts = core.sim(title, b["title"])
        au = bool(surname) and surname in core.norm(" ".join(b.get("authors") or [b.get("author", "")]))
        s = ts + (0.3 if au else 0) - (0.2 if b.get("abridged") else 0)
        if s > best_s:
            best, best_s = b, s
    return best if best and best_s >= 1.15 else None
