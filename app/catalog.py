"""Audible catalogue with a local cache: books, series, authors, bestsellers."""
import json
import re
import sqlite3
import threading
import time
import urllib.parse

import core

RG = "contributors,media,product_attrs,product_desc,product_extended_attrs,series,relationships,rating,category_ladders"
TTL = 7 * 86400
_lock = threading.Lock()
_db = sqlite3.connect(core.CONFIG_DIR / "catalog.db", check_same_thread=False)
_db.execute("CREATE TABLE IF NOT EXISTS products (asin TEXT PRIMARY KEY, data TEXT, fetched REAL)")
_db.execute("CREATE TABLE IF NOT EXISTS lists (key TEXT PRIMARY KEY, data TEXT, fetched REAL)")
_db.commit()


HOSTS = {"us": "com", "uk": "co.uk", "au": "com.au", "ca": "ca", "de": "de", "fr": "fr", "it": "it", "es": "es", "jp": "co.jp", "in": "in"}
LANGS = {"ENG": "english", "GER": "german", "FRE": "french", "SPA": "spanish", "ITA": "italian", "JPN": "japanese"}


def _host(region=None):
    return HOSTS.get(region or core.region(), "com")


def _get(path, region=None, **params):
    params.setdefault("response_groups", RG)
    return core._req(f"https://api.audible.{_host(region)}/1.0/catalog/{path}?{urllib.parse.urlencode(params)}", timeout=30)


def _cache_list(key, ttl, fn):
    with _lock:
        row = _db.execute("SELECT data, fetched FROM lists WHERE key=?", (key,)).fetchone()
    if row and time.time() - row[1] < ttl:
        return json.loads(row[0])
    data = fn()
    with _lock:
        _db.execute("REPLACE INTO lists VALUES (?,?,?)", (key, json.dumps(data), time.time()))
        _db.commit()
    return data


def _store(products):
    with _lock:
        for p in products:
            _db.execute("REPLACE INTO products VALUES (?,?,?)", (p["asin"], json.dumps(p), time.time()))
        _db.commit()


def simplify(p):
    """Audible product -> the book dict used everywhere in Bookarr."""
    authors = [a["name"] for a in p.get("authors") or [] if " - " not in a["name"]]
    series = [r for r in p.get("relationships") or [] if r.get("relationship_type") == "series"
              and r.get("relationship_to_product") == "parent"]
    ser = next((r for r in series if r.get("sequence")), series[0] if series else None)   # numbered series first
    series_all = [(r.get("asin"), r.get("sequence") or "", r.get("title") or "") for r in series if r.get("asin")]
    if not ser and p.get("series"):
        s0 = p["series"][0]
        ser = {"asin": s0.get("asin"), "title": s0.get("title"), "sequence": s0.get("sequence")}
    desc = re.sub(r"<[^>]+>", " ", p.get("publisher_summary") or p.get("merchandising_summary") or "")
    rating = ((p.get("rating") or {}).get("overall_distribution") or {})
    genres = []
    for lad in p.get("category_ladders") or []:
        for step in lad.get("ladder") or []:
            if step.get("name") and step["name"] not in genres:
                genres.append(step["name"])
    title = p.get("title") or ""
    if ser and ser.get("title"):   # "Wicked: Rutshire Chronicles, Book 8" -> "Wicked"
        title = re.sub(r"\s*[:(,-]\s*" + re.escape(ser["title"]) + r",?\s*(book|novel|volume|vol\.?)?\s*[\d.]+\)?\s*$", "", title, flags=re.I)
    title = re.sub(r"\s*\((unabridged|abridged)\)\s*$", "", title, flags=re.I).strip() or (p.get("title") or "")
    return dict(
        asin=p["asin"], title=title, subtitle=p.get("subtitle") or "",
        author=authors[0] if authors else "", authors=authors,
        narrator=", ".join(n["name"] for n in p.get("narrators") or []),
        minutes=p.get("runtime_length_min") or 0, abridged=p.get("format_type") == "abridged",
        format=p.get("format_type") or "", language=(p.get("language") or "").lower(),
        series=(ser or {}).get("title") or "", series_seq=(ser or {}).get("sequence") or "",
        series_asin=(ser or {}).get("asin") or "", series_all=series_all,
        cover=(p.get("product_images") or {}).get("500", ""), release=p.get("release_date") or "",
        year=(p.get("release_date") or "")[:4], publisher=p.get("publisher_name") or "",
        description=re.sub(r"\s+", " ", desc).strip(),
        genres=genres[:10], rating=round(float(rating.get("display_average_rating") or 0), 1),
        ratings=int(rating.get("num_ratings") or 0), region=p.get("_region") or core.region())


def good(b):
    want = LANGS.get((core.config.get("rules.language") or "ENG").upper())
    # Audible marks newer and exclusive books "original_recording" rather than "unabridged" (e.g. Bobiverse 4 onwards),
    # so allow every real book format; only podcasts and the like are left out.
    return b["author"] and (not want or b["language"] in (want, "")) and b["format"] in BOOK_FORMATS


BOOK_FORMATS = ("unabridged", "abridged", "original_recording", "dramatized", "dramatized_adaptation", "")


def products(asins):
    """Batch lookup with cache. Returns {asin: book}."""
    asins = [a for a in dict.fromkeys(asins) if a]
    out, missing = {}, []
    with _lock:
        for a in asins:
            row = _db.execute("SELECT data, fetched FROM products WHERE asin=?", (a,)).fetchone()
            data = json.loads(row[0]) if row else None
            if data and data.get("title") and time.time() - row[1] < TTL:
                out[a] = data
            else:
                missing.append(a)
    for region in core.regions():   # libraries often mix editions from several Audible stores
        todo = [a for a in missing if not (out.get(a) or {}).get("title")]
        for i in range(0, len(todo), 40):
            chunk = todo[i:i + 40]
            try:
                got = _get("products", region=region, asins=",".join(chunk)).get("products") or []
            except Exception:
                got = []
            got = [dict(p, _region=region) for p in got if p.get("title")]
            _store(got)
            for p in got:
                out[p["asin"]] = p
    return {a: simplify(out[a]) for a in asins if a in out and out[a].get("title")}


def book(asin):
    return products([asin]).get(asin)


def search(q, limit=50):
    """Keyword search, plus the author's full catalogue when the query is an author's name."""
    d = _get("products", keywords=q, num_results=limit, products_sort_by="Relevance")
    _store(d.get("products") or [])
    books = [b for b in (simplify(p) for p in d.get("products") or []) if good(b)]
    qn = core.norm(q)
    authors = {b["author"] for b in books if core.norm(b["author"]) and (core.norm(b["author"]) in qn or qn in core.norm(b["author"]))}
    seen = {(core.norm(b["title"]), b["abridged"]) for b in books}
    for name in list(authors)[:2]:
        for b in author_books(name):
            key = (core.norm(b["title"]), b["abridged"])
            if key not in seen:
                seen.add(key)
                books.append(b)
    return books


def series(series_asin):
    """Ordered list of the best English edition per position in a series."""
    def fetch():
        p = {}
        for region in core.regions():
            p = _get("products/" + series_asin, region=region, response_groups="relationships,product_attrs,media").get("product") or {}
            if any(r.get("relationship_to_product") == "child" for r in p.get("relationships") or []):
                break
        kids = [r for r in p.get("relationships") or [] if r.get("relationship_to_product") == "child"]
        # "sequence" is the real book number; "sort" is only Audible's display order (anthologies and
        # companions have a sort but no number, and must not be filed as "book 7").
        return {"title": p.get("title") or "", "kids": [(r["asin"], r.get("sequence") or "", r.get("sort") or "") for r in kids]}
    meta = _cache_list("series3:" + series_asin, 86400, fetch)
    books = products([k[0] for k in meta["kids"]])
    by_seq = {}
    for a, seq, sort in meta["kids"]:
        b = books.get(a)
        if not b or not good(b):
            continue
        if seq:
            b["series"], b["series_asin"], b["series_seq"] = meta["title"], series_asin, seq
        b["_sort"] = sort
        # unnumbered editions of one book ("Ice & Fire" / "Ice and Fire", "HBO Tie-In Edition") count once
        key = seq or re.sub(r"[^a-z0-9]", "", re.sub(r"\s*\([^)]*\)", "", b["title"]).lower().replace("&", "and"))
        cur = by_seq.get(key)
        # prefer unabridged, then longer (full cast trimmed versions are shorter)
        if not cur or (cur["abridged"], -cur["minutes"]) > (b["abridged"], -b["minutes"]):
            by_seq[key] = b
    def order(b):
        for v in (b["series_seq"] if b.get("series_asin") == series_asin else "", b.get("_sort")):
            try:
                return float(v)
            except (TypeError, ValueError):
                pass
        return 9999
    return {"asin": series_asin, "title": meta["title"], "books": sorted(by_seq.values(), key=order)}


def author_books(name, limit=50, max_pages=8):
    def fetch():
        asins = []
        for page in range(max_pages):   # Audible pages are 0-based; prolific authors have hundreds of editions
            d = _get("products", author=name, num_results=limit, page=page, products_sort_by="-ReleaseDate")
            got = d.get("products") or []
            _store(got)
            asins += [p["asin"] for p in got]
            if len(got) < limit:
                break
        return asins
    asins = _cache_list("author:" + name.lower(), 86400, fetch)
    found = products(asins)
    seen, out = set(), []
    for a in asins:
        b = found.get(a)
        if not b or not good(b) or name.split()[-1].lower() not in b["author"].lower():
            continue
        key = (core.norm(b["title"]), b["abridged"])
        if key in seen:
            continue
        seen.add(key)
        out.append(b)
    return out


def bestsellers(limit=30):
    def fetch():
        d = _get("products", num_results=limit, products_sort_by="BestSellers")
        _store(d.get("products") or [])
        return [p["asin"] for p in d.get("products") or []]
    asins = _cache_list("bestsellers", 6 * 3600, fetch)
    found = products(asins)
    return [found[a] for a in asins if a in found and good(found[a])]
