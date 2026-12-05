"""Bookarr core: Audible metadata, MyAnonamouse search, qBittorrent, Audiobookshelf import."""
import difflib
import hashlib
import http.cookiejar
import json
import os
import re
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

import config

CONFIG_DIR = config.CONFIG_DIR


def library_dir(kind):
    return Path(config.get(f"media.library_{kind}"))


def category(kind):
    return config.get(f"qbittorrent.category_{kind}") or ("audiobooks" if kind == "audiobook" else "ebooks")


def save_path(kind):
    return config.get(f"qbittorrent.save_path_{kind}") or ""


def map_path(remote):
    """qBittorrent reports paths as it sees them; translate to Bookarr's view (like Sonarr's remote path mappings)."""
    for m in sorted(config.get("media.path_mappings") or [], key=lambda m: -len(m.get("remote", ""))):
        r, l = m.get("remote", "").rstrip("/"), m.get("local", "").rstrip("/")
        if r and (remote == r or remote.startswith(r + "/")):
            return l + remote[len(r):]
    return remote


def region():
    return config.get("general.audible_region") or "us"


def regions():
    out = [region()]
    for r in config.get("general.fallback_regions") or []:
        if r not in out:
            out.append(r)
    return out
MAM_CAT = {"audiobook": "13", "ebook": "14"}
AUDIO = {".m4b", ".m4a", ".mp3", ".flac", ".ogg", ".opus", ".aac", ".wma"}
def ebook_prefs():
    return ["." + f.strip(".").lower() for f in (config.get("rules.ebook_formats") or ["epub", "azw3", "mobi", "pdf"])]


def lang_ok(code):
    want = (config.get("rules.language") or "ENG").upper()
    return not code or code.upper() == want or (want == "ENG" and code.upper() == "EN")
MAM = "https://www.myanonamouse.net"
UA = "Bookarr/1.0 (home library)"




def _req(url, data=None, headers=None, method=None, timeout=60, raw=False):
    req = urllib.request.Request(url, data=data, method=method, headers={"User-Agent": UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = r.read()
    return body if raw else json.loads(body or b"null")


# ---------------------------------------------------------------- text helpers

def norm(s):
    s = (s or "").lower().replace("&", " and ").replace("’", "'")
    s = re.sub(r"\(.*?\)|\[.*?\]", " ", s)
    s = re.sub(r"[^a-z0-9 ]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def sim(a, b):
    a, b = norm(a), norm(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if a in b or b in a:
        return 0.85 * min(len(a), len(b)) / max(len(a), len(b)) + 0.15
    return difflib.SequenceMatcher(None, a, b).ratio()


def safe(s):
    s = (s or "").replace("’", "'").replace("‘", "'").replace("“", "").replace("”", "")
    s = re.sub(r"\s*:\s*", " - ", s)
    s = re.sub(r'[\\/*?"<>|]', "", s)
    return re.sub(r"\s+", " ", s).strip(" .")


def seqfmt(q):
    try:
        f = float(q)
    except (TypeError, ValueError):
        return None
    frac = str(q).split(".", 1)[1] if "." in str(q) else ""
    return f"{int(f):02d}" + (f".{frac}" if frac else "")


def natkey(s):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


# ---------------------------------------------------------------- Audible metadata

def audible_search(q, region=None, limit=24):
    region = region or globals()["region"]()
    host = {"us": "com", "uk": "co.uk", "au": "com.au", "ca": "ca"}.get(region, "com")
    params = urllib.parse.urlencode({
        "keywords": q, "num_results": limit, "products_sort_by": "Relevance",
        "response_groups": "contributors,media,product_desc,product_attrs,series,product_extended_attrs"})
    d = _req(f"https://api.audible.{host}/1.0/catalog/products?{params}", timeout=30)
    out = []
    for p in d.get("products", []):
        authors = [a["name"] for a in p.get("authors") or []]
        if not authors or p.get("format_type") not in ("unabridged", "abridged"):
            continue
        if (p.get("language") or "english").lower() != "english":
            continue
        ser = (p.get("series") or [None])[0]
        out.append(dict(
            asin=p["asin"], title=p.get("title") or "", subtitle=p.get("subtitle") or "",
            author=authors[0], authors=authors, narrator=", ".join(n["name"] for n in p.get("narrators") or []),
            minutes=p.get("runtime_length_min") or 0, abridged=p.get("format_type") == "abridged",
            series=ser["title"] if ser else "", series_seq=(ser or {}).get("sequence") or "",
            cover=(p.get("product_images") or {}).get("500", ""), year=(p.get("release_date") or "")[:4],
            language=p.get("language") or "", region=region))
    return out


# ---------------------------------------------------------------- Audiobookshelf

def abs_call(method, path, body=None, timeout=60, url=None, token=None):
    data = json.dumps(body).encode() if body is not None else None
    base = (url or config.get("audiobookshelf.url") or "").rstrip("/")
    if not base:
        raise RuntimeError("Audiobookshelf isn't set up yet (Settings > Services)")
    return _req(base + path, data=data, method=method, timeout=timeout,
                headers={"Authorization": "Bearer " + (token or config.get("audiobookshelf.token")), "Content-Type": "application/json"})


def abs_raw(path, timeout=20):
    """Binary GET from Audiobookshelf (covers, author photos)."""
    req = urllib.request.Request(config.get("audiobookshelf.url").rstrip("/") + path,
                                 headers={"Authorization": "Bearer " + config.get("audiobookshelf.token"), "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(), r.headers.get("Content-Type", "image/jpeg")


def abs_items(kind):
    lib = config.get(f"audiobookshelf.library_{kind}")
    if not lib:
        return []
    return abs_call("GET", f"/api/libraries/{lib}/items?limit=0&minified=1")["results"]


def owned_index():
    """{kind: (asins, [(normtitle, normauthor)])} for the 'already have it' badges."""
    idx = {}
    for kind in ("audiobook", "ebook"):
        asins, pairs = set(), []
        try:
            for it in abs_items(kind):
                md = it["media"]["metadata"]
                if md.get("asin"):
                    asins.add(md["asin"])
                pairs.append((norm(md.get("title")), norm(md.get("authorName"))))
        except Exception:
            pass
        idx[kind] = (asins, pairs)
    return idx


def is_owned(idx, kind, book):
    asins, pairs = idx.get(kind, (set(), []))
    if book["asin"] in asins:
        return True
    t, a = norm(book["title"]), norm(book["author"])
    a_last = a.split(" ")[-1] if a else ""
    return any((pt == t or (len(t) > 6 and pt.startswith(t))) and a_last and a_last in pa for pt, pa in pairs)


# ---------------------------------------------------------------- MyAnonamouse

def mam_call(path, body=None, raw=False, timeout=45, session=None):
    sess = session or config.get("mam.session")
    if not sess:
        raise RuntimeError("MyAnonamouse isn't set up yet (Settings > Services)")
    headers = {"Cookie": "mam_id=" + sess}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(MAM + path, data=data, headers={"User-Agent": UA, **headers})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        payload = r.read()
        # MAM can rotate the session cookie; keep the newest one.
        for h in r.headers.get_all("Set-Cookie") or []:
            m = re.match(r"mam_id=([^;]+)", h)
            if m and m.group(1) != sess and not session:
                config.update({"mam": {"session": m.group(1)}})
    if raw:
        return payload
    text = payload.decode("utf-8", "replace")
    if text.lstrip().startswith("Error"):
        raise RuntimeError("MAM: " + re.sub(r"<[^>]+>", " ", text).strip()[:200])
    return json.loads(text)


def mam_keepalive():
    """Register the current public IP with MAM (dynamic seedbox). MAM asks for at most one call per hour."""
    req = urllib.request.Request("https://t.myanonamouse.net/json/dynamicSeedbox.php",
                                 headers={"User-Agent": UA, "Cookie": "mam_id=" + config.get("mam.session")})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def mam_user():
    """Ratio and unsatisfied torrent count/limit, used to stay inside MAM's rules."""
    d = mam_call("/jsonLoad.php?snatch_summary")
    ss = d.get("snatch_summary") or {}
    unsat = ss.get("unsat") or {}
    return dict(username=d.get("username"), ratio=d.get("ratio"), classname=d.get("classname"),
                vip_until=d.get("vip_until"), seedbonus=d.get("seedbonus"), wedges=d.get("wedges"),
                unsat=unsat.get("count"), unsat_limit=unsat.get("limit"), connectable=ss.get("connectable"),
                not_seeding_unsat=(ss.get("inactUnsat") or {}).get("count"))


def _names(field):
    if not field:
        return []
    try:
        v = json.loads(field) if isinstance(field, str) else field
        return list(v.values()) if isinstance(v, dict) else [str(x) for x in v]
    except ValueError:
        return [str(field)]


def _series(field):
    """series_info is {id: [name, number]}; number can be '6' or a range like '01-16, 13.5'."""
    try:
        v = json.loads(field) if isinstance(field, str) else (field or {})
    except ValueError:
        return []
    out = []
    for x in (v.values() if isinstance(v, dict) else v):
        if isinstance(x, list) and x:
            out.append((str(x[0]), str(x[1]) if len(x) > 1 else ""))
        else:
            out.append((str(x), ""))
    return out


def mam_search(kind, book, perpage=40):
    words = norm(re.sub(r":.*$", "", book["title"]))
    surname = norm(clean_author(book["author"])).split(" ")[-1] if book.get("author") else ""
    body = {"tor": {"text": f"{words} {surname}".strip(), "srchIn": ["title", "author", "series"],
                    "searchType": "all", "main_cat": [MAM_CAT[kind]], "sortType": "seedersDesc",
                    "startNumber": "0"}, "perpage": perpage}
    res = mam_call("/tor/js/loadSearchJSONbasic.php", body).get("data") or []
    if not res and surname:  # retry title only
        body["tor"]["text"] = words
        res = mam_call("/tor/js/loadSearchJSONbasic.php", body).get("data") or []
    return [dict(tid=int(t["id"]), title=t.get("title") or "", authors=_names(t.get("author_info")),
                 narrators=_names(t.get("narrator_info")), series=_series(t.get("series_info")),
                 filetype=(t.get("filetype") or "").lower(), size=t.get("size") or "",
                 seeders=int(t.get("seeders") or 0), lang=(t.get("lang_code") or "").upper(),
                 free=bool(int(t.get("free") or 0) or int(t.get("personal_freeleech") or 0) or int(t.get("fl_vip") or 0)),
                 snatched=bool(t.get("my_snatched")), catname=t.get("catname") or "",
                 minutes=_mediainfo_minutes(t.get("mediainfo")), vip=bool(int(t.get("vip") or 0)))
            for t in res]


def _mediainfo_minutes(mi):
    try:
        dur = json.loads(mi or "{}").get("General", {}).get("Duration", "")
        h, m, sec = (int(x) for x in dur.split(":"))
        return h * 60 + m + sec / 60
    except (ValueError, AttributeError, TypeError):
        return 0


def _size_mb(s):
    m = re.match(r"([\d.]+)\s*([KMGT]i?B)", str(s), re.I)
    if not m:
        return 0
    mult = {"K": 1 / 1024, "M": 1, "G": 1024, "T": 1024 * 1024}[m.group(2)[0].upper()]
    return float(m.group(1)) * mult


def score(kind, book, t):
    """0..1 score plus reasons. Hard rejects return 0."""
    why = []
    if t["seeders"] < 1:
        return 0, ["no seeders"]
    if not lang_ok(t["lang"]):
        return 0, [f"language {t['lang']}"]
    title_t = norm(re.sub(r":.*$", "", book["title"]))
    ts = max(sim(title_t, t["title"]), sim(book["title"], t["title"]))
    a = max([sim(clean_author(book["author"]), x) for x in t["authors"]] or [0])
    if a < 0.6:
        surname = norm(clean_author(book["author"])).split(" ")[-1]
        a = 0.8 if surname and any(surname in norm(x) for x in t["authors"]) else a
    bundle = re.search(r"\b(books?\s*\d+\s*[-–&]\s*\d+|collection|box\s*set|omnibus|series\s*\d+\s*-\s*\d+|complete)\b",
                       t["title"], re.I) and not re.search(r"collection|omnibus|box", book["title"], re.I)
    s = ts * 0.55 + a * 0.25
    why += [f"title {ts:.2f}", f"author {a:.2f}"]
    for sname, snum in t.get("series") or []:
        if re.search(r"\d\s*-\s*\d|,", snum) and not re.search(r"collection|omnibus|box", book["title"], re.I):
            bundle = True                      # MAM's own series numbers say this is several books
        elif book.get("series_seq") and snum and sim(sname, book.get("series") or "") > 0.7:
            try:
                if float(snum) == float(book["series_seq"]):
                    s += 0.05; why.append("series number matches")
                elif ts < 0.9:   # stores number series differently; only trust the number when titles differ
                    s -= 0.4; why.append(f"different book in the series (#{snum})")
                else:
                    why.append(f"numbered #{snum} on MAM")
            except ValueError:
                pass
    if bundle:
        s -= 0.35; why.append("looks like a bundle")
    if kind == "audiobook":
        ft = t["filetype"]
        prefs = [f.lower() for f in (config.get("rules.audio_formats") or ["m4b", "mp3"])]
        rank_ = next((i for i, f in enumerate(prefs) if f in ft), None)
        s += 0.0 if rank_ is None else max(0.0, 0.08 - 0.04 * rank_)
        if book.get("narrator") and t["narrators"]:
            n = max(sim(x, book["narrator"].split(",")[0]) for x in t["narrators"])
            s += 0.07 * n; why.append(f"narrator {n:.2f}")
        if re.search(r"\babridged\b", t["title"], re.I) and not book.get("abridged"):
            s -= 0.3; why.append("abridged")
        mb, mins = _size_mb(t["size"]), book.get("minutes") or 0
        if mins and t.get("minutes"):
            ratio = t["minutes"] / mins
            if 0.9 <= ratio <= 1.1:
                s += 0.08; why.append("length matches")
            elif ratio < 0.7:
                s -= 0.3; why.append(f"only {ratio:.0%} of the length")
        elif mins and mb and mb < mins * 0.12:   # under ~16 kbps: partial or junk
            s -= 0.3; why.append("too small for length")
    else:
        prefs = ebook_prefs()
        idx = next((i for i, e in enumerate(prefs) if e.strip(".") in t["filetype"]), None)
        s += -0.1 if idx is None else max(0.0, 0.12 - 0.04 * idx)
        why.append(f"type {t['filetype'] or '?'}")
    s += min(t["seeders"], 50) / 50 * 0.04
    if t["free"]:
        s += 0.02; why.append("freeleech")
    return round(max(0.0, min(1.0, s)), 3), why


def rank(kind, book, results):
    ranked = []
    for t in results:
        sc, why = score(kind, book, t)
        ranked.append({**t, "score": sc, "why": why})
    ranked.sort(key=lambda x: -x["score"])
    return ranked


def mam_torrent(tid, wedge=False):
    """wedge=True adds &fl: MAM spends a freeleech wedge on it (no refunds). Caller decides when that is worth it."""
    data = mam_call(f"/tor/download.php?tid={int(tid)}" + ("&fl" if wedge else ""), raw=True)
    if not data.startswith(b"d"):
        raise RuntimeError("MAM did not return a torrent file: " + data[:120].decode("utf-8", "replace"))
    return data


# ---------------------------------------------------------------- torrent helpers

def _bdec(b, i=0):
    c = b[i:i + 1]
    if c == b"i":
        j = b.index(b"e", i); return int(b[i + 1:j]), j + 1
    if c in (b"l", b"d"):
        i += 1; out = [] if c == b"l" else {}
        while b[i:i + 1] != b"e":
            if c == b"l":
                v, i = _bdec(b, i); out.append(v)
            else:
                k, i = _bdec(b, i); v, i = _bdec(b, i); out[k] = v
        return out, i + 1
    j = b.index(b":", i); n = int(b[i:j]); return b[j + 1:j + 1 + n], j + 1 + n


def infohash(torrent):
    """sha1 of the raw bencoded info dict, located by walking the top-level dict."""
    i = 1
    while torrent[i:i + 1] != b"e":
        k, i = _bdec(torrent, i)
        start = i
        _, i = _bdec(torrent, i)
        if k == b"info":
            return hashlib.sha1(torrent[start:i]).hexdigest()
    raise ValueError("no info dict")


# ---------------------------------------------------------------- qBittorrent

class Qbit:
    def __init__(self, url=None, username=None, password=None):
        self.url = (url or config.get("qbittorrent.url") or "").rstrip("/")
        if not self.url:
            raise RuntimeError("qBittorrent isn't set up yet (Settings > Services)")
        self.jar = http.cookiejar.CookieJar()
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        body = urllib.parse.urlencode({"username": username if username is not None else config.get("qbittorrent.username"),
                                       "password": password if password is not None else config.get("qbittorrent.password")}).encode()
        r = self.op.open(urllib.request.Request(self.url + "/api/v2/auth/login", data=body,
                                                headers={"Referer": self.url}), timeout=20).read()
        if b"Fails" in r:
            raise RuntimeError("qBittorrent login failed")

    def get(self, path, **params):
        q = ("?" + urllib.parse.urlencode(params)) if params else ""
        return json.loads(self.op.open(self.url + path + q, timeout=30).read() or b"null")

    def post(self, path, fields):
        return self.op.open(urllib.request.Request(self.url + path, data=urllib.parse.urlencode(fields).encode()),
                            timeout=30).read()

    def ensure_category(self, name, path=""):
        cats = self.get("/api/v2/torrents/categories")
        if name not in cats:
            self.post("/api/v2/torrents/createCategory", {"category": name, "savePath": path or ""})

    def version(self):
        return self.op.open(self.url + "/api/v2/app/version", timeout=10).read().decode()

    def add(self, torrent, category):
        boundary = uuid.uuid4().hex
        parts = []
        for k, v in (("category", category), ("autoTMM", "true")):
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="torrents"; filename="b.torrent"\r\n'
                     f'Content-Type: application/x-bittorrent\r\n\r\n'.encode() + torrent + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        req = urllib.request.Request(self.url + "/api/v2/torrents/add", data=b"".join(parts),
                                     headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        r = self.op.open(req, timeout=60).read()
        if b"Fails" in r:
            raise RuntimeError("qBittorrent refused the torrent")

    def info(self, h):
        t = self.get("/api/v2/torrents/info", hashes=h)
        return t[0] if t else None


# ---------------------------------------------------------------- import

HONOURS = re.compile(r"(^(sir|dame|dr\.?|professor)\s+)|(\s*,?\s+(obe|cbe|mbe|kbe|dbe|frsl|phd)\.?)+$", re.I)


ROLES = re.compile(r"\s*(?:[-–—,:]\s*|\()\s*(?:editor|editors|ed\.|foreword|introduction|translator|contributor|compiler|adaptation)s?\)?\s*$", re.I)
INITIALS = re.compile(r"\b([A-Z])\.\s+(?=[A-Z]\.)")


def clean_author(name):
    """Drop honours (OBE, Sir...) and write initials one way ("George R. R. Martin" -> "George R.R. Martin"),
    so one author never ends up split across two folders when Audible spells them differently."""
    raw = (name or "").strip()
    out = HONOURS.sub("", raw).strip() or raw
    out = ROLES.sub("", out).strip(" ,-–—") or out
    return re.sub(r"\s+", " ", INITIALS.sub(r"\1.", out))


def _author_folder(kind, author):
    """Reuse an existing author folder that differs only in spacing or punctuation."""
    key = re.sub(r"[^a-z0-9]", "", author.lower())
    try:
        for d in library_dir(kind).iterdir():
            if d.is_dir() and re.sub(r"[^a-z0-9]", "", d.name.lower()) == key:
                return d.name
    except OSError:
        pass
    return author


def _fill(template, **tokens):
    """Naming templates: {author} {series} {seq} {title} {year} {narrator} {part}. Each token is made filesystem safe."""
    out = template
    for k, v in tokens.items():
        out = out.replace("{" + k + "}", safe(str(v)) if k != "part" else str(v))
    return re.sub(r"/{2,}", "/", out).strip("/ ")


def target_dir(kind, req):
    tokens = dict(author=_author_folder(kind, safe(clean_author(req["author"]) or "Unknown Author")), title=req["title"],
                  series=req.get("series") or "", seq=seqfmt(req.get("series_seq")) or "", year=req.get("year") or "",
                  narrator=(req.get("torrent_narrators") or "").split(",")[0].strip())
    if tokens["series"] and tokens["seq"]:
        rel = _fill(config.get("media.folder_series"), **tokens)
    else:
        rel = _fill(config.get("media.folder_standalone"), **tokens)
    return library_dir(kind) / rel, rel


def _link(src, dst):
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        return
    if config.get("media.link_mode") == "copy":
        import shutil
        shutil.copy2(src, dst)
        return
    try:
        os.link(src, dst)
    except OSError:   # different filesystem: fall back to a copy
        import shutil
        shutil.copy2(src, dst)


def import_files(kind, req, content_path):
    """Hard link the finished download into the library with the standard names. Returns rel path."""
    src = Path(map_path(content_path))
    if not src.exists():
        raise RuntimeError(f"download not found at {src}. Check Settings > Media > path mappings")
    files = [src] if src.is_file() else sorted((p for p in src.rglob("*") if p.is_file()),
                                               key=lambda p: natkey(str(p.relative_to(src))))
    dest, rel = target_dir(kind, req)
    if not dest.resolve().is_relative_to(library_dir(kind).resolve()):
        raise RuntimeError(f"refusing to import outside the library folder: {rel}")
    tok = dict(title=req["title"], author=clean_author(req["author"]), series=req.get("series") or "",
               seq=seqfmt(req.get("series_seq")) or "", year=req.get("year") or "",
               narrator=(req.get("torrent_narrators") or "").split(",")[0].strip())
    if kind == "audiobook":
        audio = [p for p in files if p.suffix.lower() in AUDIO]
        if not audio:
            raise RuntimeError("no audio files in the download")
        width = max(2, len(str(len(audio))))
        for k, p in enumerate(audio, 1):
            stem = _fill(config.get("media.file_single"), **tok) if len(audio) == 1 else \
                _fill(config.get("media.file_multi"), part=f"{k:0{width}d}", **tok)
            _link(p, dest / (stem.replace("/", " ") + p.suffix.lower()))
    else:
        prefs = ebook_prefs()
        books = sorted((p for p in files if p.suffix.lower() in prefs), key=lambda p: prefs.index(p.suffix.lower()))
        if not books:
            raise RuntimeError("no ebook file in the download")
        _link(books[0], dest / (_fill(config.get("media.file_single"), **tok).replace("/", " ") + books[0].suffix.lower()))
    covers = [p for p in files if p.suffix.lower() in (".jpg", ".jpeg", ".png")]
    if covers:
        best = max(covers, key=lambda p: p.stat().st_size)
        _link(best, dest / ("cover" + best.suffix.lower()))
    os.chmod(dest, 0o777)
    return rel


def abs_attach(kind, req, rel, wait=240, narrators=None):
    """Wait for Audiobookshelf to pick up the folder, then match it to the requested Audible edition."""
    lib = config.get(f"audiobookshelf.library_{kind}")
    deadline, scanned = time.time() + wait, False
    while time.time() < deadline:
        hits = [i for i in abs_items(kind) if i["relPath"] == rel]
        if hits:
            iid = hits[0]["id"]
            if req.get("asin"):
                reg = req.get("region") or region()
                prov = "audible" if reg == "us" else "audible." + reg
                abs_call("POST", f"/api/items/{iid}/match",
                         {"provider": prov, "asin": req["asin"], "overrideCover": True, "overrideDetails": True},
                         timeout=120)
            md = {"title": req["title"]}
            cur = abs_call("GET", f"/api/items/{iid}?expanded=1")["media"]["metadata"].get("authors") or []
            if any(clean_author(a["name"]) != a["name"] for a in cur):
                md["authors"] = [{"name": clean_author(a["name"])} for a in cur]
            if narrators:  # the copy we downloaded may have a different reader than the Audible edition
                md["narrators"] = [n.strip() for n in narrators.split(",") if n.strip()]
            if req.get("series"):
                md["series"] = [{"name": req["series"], "sequence": req.get("series_seq") or None}]
            abs_call("PATCH", f"/api/items/{iid}/media", {"metadata": md})
            try:
                add_chapters(iid, req.get("asin"))
            except Exception as e:
                print(f"chapter lookup failed for {req['title']}: {e}", flush=True)
            return iid
        if not scanned and time.time() > deadline - wait / 2:
            abs_call("POST", f"/api/libraries/{lib}/scan", {})  # watcher missed it
            scanned = True
        time.sleep(10)
    raise RuntimeError("Audiobookshelf did not pick up the new folder")


def vip_active(u):
    """MAM reports times in UTC, e.g. '2026-12-05 19:45:05'."""
    import datetime
    try:
        until = datetime.datetime.strptime(u.get("vip_until") or "", "%Y-%m-%d %H:%M:%S").replace(tzinfo=datetime.timezone.utc)
    except ValueError:
        return (u.get("classname") or "").upper() == "VIP", None
    left = (until - datetime.datetime.now(datetime.timezone.utc)).total_seconds()
    return left > 0, left


def mam_buy_vip():
    """Buy VIP up to MAM's 90 day limit (the API only accepts duration=max). State changing: NEVER retry.
    MAM answers a refusal with HTTP 200 and success=false, so check the body."""
    d = mam_call(f"/json/bonusBuy.php/?spendtype=VIP&duration=max&_={int(time.time() * 1000)}")
    if not isinstance(d, dict) or not d.get("success"):
        raise RuntimeError("MAM refused the VIP purchase: " + str((d or {}).get("error") or d)[:200])
    return d


def mam_ratio(u):
    try:
        return float(u.get("ratio"))
    except (TypeError, ValueError):
        return None


def mam_buy_upload(gib=50):
    """Buy upload credit with bonus points (MAM minimum 50 GiB). State changing: NEVER retry."""
    d = mam_call(f"/json/bonusBuy.php/?spendtype=upload&amount={int(gib)}&_={int(time.time() * 1000)}")
    if not isinstance(d, dict) or not d.get("success"):
        raise RuntimeError("MAM refused the upload credit purchase: " + str((d or {}).get("error") or d)[:200])
    return d


BUNDLE_RE = re.compile(r"\b(books?\s*\d+\s*[-–&]\s*\d+|collection|box\s*set|omnibus|complete series)\b", re.I)


def clear_winner(kind, book, ranked):
    """A copy that obviously is the book, even if a minor detail (series number, narrator) disagrees.
    Returns (candidate, reason) or (None, why not)."""
    if not ranked:
        return None, "no copies"
    best = ranked[0]
    title = norm(re.sub(r":.*$", "", book["title"]))
    ts = max(sim(title, best["title"]), sim(book["title"], best["title"]))
    if ts < 0.95:
        return None, f"title only {ts:.2f}"
    surname = norm(clean_author(book.get("author"))).split(" ")[-1] if book.get("author") else ""
    if not surname or not any(surname in norm(a) for a in best["authors"]):
        return None, "author not confirmed"
    if BUNDLE_RE.search(best["title"]) or any(re.search(r"\d\s*-\s*\d|,", n) for _, n in best.get("series") or []):
        return None, "looks like a bundle"
    if best["seeders"] < 1 or not lang_ok(best["lang"]):
        return None, "no seeders or not English"
    if kind == "audiobook":
        if re.search(r"\babridged\b", best["title"], re.I) and not book.get("abridged"):
            return None, "abridged"
        mins = book.get("minutes") or 0
        if mins and best.get("minutes"):
            ratio = best["minutes"] / mins
            if not 0.85 <= ratio <= 1.15:
                return None, f"length {ratio:.0%} of Audible's"
            length_note = f"length {ratio:.0%}"
        else:
            mb = _size_mb(best["size"])
            if mins and mb and mb < mins * 0.25:      # under ~34 kbps with no length info: too risky
                return None, "too small to be sure it's complete"
            length_note = "size plausible"
    else:
        if not any(e.strip(".") in best["filetype"] for e in ebook_prefs()):
            return None, "no epub/azw3/mobi"
        length_note = best["filetype"]
    return best, f"clear match: title {ts:.2f}, author ok, {length_note}"


def add_chapters(iid, asin, tolerance=0.005):
    """Files without chapter markers: borrow Audible's chapters, but only for the same recording
    (running time within 0.5%)."""
    media = abs_call("GET", f"/api/items/{iid}?expanded=1")["media"]
    if len(media.get("chapters") or []) >= 3 or not asin:
        return 0
    dur = media.get("duration") or 0
    if not config.get("rules.chapter_lookup"):
        return 0
    for reg in regions():
        c = abs_call("GET", f"/api/search/chapters?asin={asin}&region={reg}") or {}
        if not c.get("chapters"):
            continue
        if not dur or abs(dur - c.get("runtimeLengthMs", 0) / 1000) / dur > tolerance:
            return 0
        chs = []
        for n, ch in enumerate(c["chapters"]):
            start = ch["startOffsetMs"] / 1000
            if start >= dur:
                break
            chs.append({"id": n, "start": start, "end": min(dur, start + ch["lengthMs"] / 1000), "title": ch["title"]})
        if chs:
            chs[-1]["end"] = dur
            abs_call("POST", f"/api/items/{iid}/chapters", {"chapters": chs})
        return len(chs)
    return 0
