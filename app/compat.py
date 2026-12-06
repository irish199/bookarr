"""Prowlarr app sync: Bookarr answers the small part of Readarr's API that Prowlarr uses to push indexers.

In Prowlarr: Settings, Apps, +, Readarr. Prowlarr Server is Prowlarr's address as Bookarr can reach it,
Readarr Server is Bookarr's address, API Key is Bookarr's API key. Prowlarr then adds, updates and removes
its indexers here as Newznab/Torznab entries that point back through Prowlarr. They show in Settings, Indexers
marked as managed by Prowlarr.
"""
import config

AUDIO_CATS = {3000, 3030}
SYNC_FIELDS_TORRENT = ["minimumSeeders", "seedCriteria.seedRatio", "seedCriteria.seedTime", "seedCriteria.discographySeedTime",
                       "rejectBlocklistedTorrentHashesWhileGrabbing"]


def _field(name, value, type_="textbox"):
    return {"name": name, "value": value, "type": type_, "advanced": False}


def schema():
    base = [_field("baseUrl", ""), _field("apiPath", "/api"), _field("apiKey", ""), _field("categories", [], "select")]
    common = {"enableRss": True, "enableAutomaticSearch": True, "enableInteractiveSearch": True, "priority": 25, "tags": [],
              "downloadClientId": 0, "infoLink": "https://github.com/irish199/bookarr"}
    return [dict(common, id=0, name="", implementation="Newznab", implementationName="Newznab", configContract="NewznabSettings",
                 fields=list(base)),
            dict(common, id=0, name="", implementation="Torznab", implementationName="Torznab", configContract="TorznabSettings",
                 fields=base + [_field("minimumSeeders", 1, "number"), _field("seedCriteria.seedRatio", None, "number"),
                                _field("seedCriteria.seedTime", None, "number"), _field("seedCriteria.discographySeedTime", None, "number"),
                                _field("rejectBlocklistedTorrentHashesWhileGrabbing", False, "checkbox")])]


def managed():
    return [i for i in config.get("indexers") or [] if i.get("prowlarr_id")]


def to_readarr(ix):
    """Our indexer entry -> the shape Prowlarr compares against. The fields Prowlarr sent are echoed back unchanged
    (apart from the API key) so it doesn't think something changed and re-push every sync."""
    fields = dict(ix.get("prowlarr_fields") or {})
    fields["apiKey"] = "********"
    return {"id": ix["prowlarr_id"], "name": ix.get("name"), "implementation": "Newznab" if ix["implementation"] == "newznab" else "Torznab",
            "implementationName": "Newznab" if ix["implementation"] == "newznab" else "Torznab",
            "configContract": "NewznabSettings" if ix["implementation"] == "newznab" else "TorznabSettings",
            "enableRss": bool(ix.get("rss", True)) and bool(ix.get("enabled")), "enableAutomaticSearch": bool(ix.get("enabled")),
            "enableInteractiveSearch": bool(ix.get("enabled")), "priority": int(ix.get("priority") or 25), "tags": ix.get("prowlarr_tags") or [],
            "downloadClientId": 0, "fields": [_field(k, v) for k, v in fields.items()]}


def from_readarr(body, existing=None, new_id=None):
    """A Readarr indexer from Prowlarr -> our indexer entry."""
    f = {x.get("name"): x.get("value") for x in body.get("fields") or [] if isinstance(x, dict)}
    impl = "newznab" if str(body.get("implementation", "")).lower() == "newznab" else "torznab"
    base = str(f.get("baseUrl") or "").strip()
    if not base.startswith(("http://", "https://")):
        raise ValueError("baseUrl must be an http(s) address")
    cats = [int(c) for c in (f.get("categories") or []) if str(c).isdigit()]
    audio = [c for c in cats if c in AUDIO_CATS or 3000 <= c < 4000]
    books = [c for c in cats if 7000 <= c < 8000]
    api_key = f.get("apiKey")
    if api_key in (None, "", "********") and existing:
        api_key = existing.get("api_key")
    stored = {k: v for k, v in f.items() if k != "apiKey"}
    ix = dict(existing or {})
    ix.update({"id": (existing or {}).get("id") or new_id, "implementation": impl, "name": str(body.get("name") or "Prowlarr indexer")[:80],
               "enabled": bool(body.get("enableAutomaticSearch", True) or body.get("enableRss", True)),
               "rss": bool(body.get("enableRss", True)), "priority": max(1, min(50, int(body.get("priority") or 25))),
               "url": base.rstrip("/"), "api_path": str(f.get("apiPath") or "/api"), "api_key": str(api_key or ""),
               "cat_audiobook": ",".join(str(c) for c in (audio or [3030])), "cat_ebook": ",".join(str(c) for c in (books or [7020])),
               "min_seeders": int(f.get("minimumSeeders") or 1) if impl == "torznab" else 0, "daily_limit": 0,
               "prowlarr_fields": stored, "prowlarr_tags": [int(t) for t in body.get("tags") or [] if str(t).isdigit()]})
    return ix


def handle(method, parts, body, new_id):
    """parts: the path split on '/', starting ['api', 'v1', ...]. Returns (status, json)."""
    rest = parts[2:]
    if rest == ["system", "status"] and method == "GET":
        from version import VERSION
        return 200, {"version": VERSION, "appName": "Bookarr", "instanceName": "Bookarr"}
    if rest[:1] != ["indexer"]:
        return 404, {"message": "not found"}
    ixs = config.get("indexers") or []
    if rest == ["indexer"] and method == "GET":
        return 200, [to_readarr(i) for i in managed()]
    if rest == ["indexer", "schema"] and method == "GET":
        return 200, schema()
    if rest == ["indexer", "test"] and method == "POST":
        try:
            from_readarr(body, new_id="test")
        except (ValueError, TypeError) as e:
            return 400, [{"propertyName": "BaseUrl", "errorMessage": str(e)}]
        return 200, {}
    if rest == ["indexer"] and method == "POST":
        try:
            pid = max([i["prowlarr_id"] for i in managed()] + [0]) + 1
            ix = from_readarr(body, new_id=new_id())
        except (ValueError, TypeError) as e:
            return 400, [{"propertyName": "BaseUrl", "errorMessage": str(e)}]
        ix["prowlarr_id"] = pid
        config.update({"indexers": ixs + [ix]})
        return 201, to_readarr(ix)
    if len(rest) == 2 and rest[1].isdigit():
        pid = int(rest[1])
        cur = next((i for i in ixs if i.get("prowlarr_id") == pid), None)
        if not cur:
            return 404, {"message": "indexer not found"}
        if method == "GET":
            return 200, to_readarr(cur)
        if method == "DELETE":
            config.update({"indexers": [i for i in ixs if i.get("prowlarr_id") != pid]})
            return 200, {}
        if method == "PUT":
            try:
                ix = from_readarr(body, existing=cur)
            except (ValueError, TypeError) as e:
                return 400, [{"propertyName": "BaseUrl", "errorMessage": str(e)}]
            config.update({"indexers": [ix if i.get("prowlarr_id") == pid else i for i in ixs]})
            return 202, to_readarr(ix)
    return 404, {"message": "not found"}
