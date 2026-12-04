"""Sign in with Plex, Seerr style: anyone with access to the configured Plex server can sign in; its owner is admin."""
import json
import re
import urllib.parse
import urllib.request
import uuid

import core

PRODUCT = "Bookarr"


def client_id():
    cid = core.config.get("plex.client_id")
    if not cid:
        cid = "bookarr-" + uuid.uuid4().hex
        core.config.update({"plex": {"client_id": cid}})
    return cid


def _plex(method, url, token=None, data=None):
    headers = {"Accept": "application/json", "X-Plex-Product": PRODUCT, "X-Plex-Client-Identifier": client_id(),
               "X-Plex-Version": "1.0", "User-Agent": core.UA}
    if token:
        headers["X-Plex-Token"] = token
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read() or b"null")


def identity(url):
    """Machine id of a Plex server (no login needed). Used by the settings test button too."""
    xml = urllib.request.urlopen(url.rstrip("/") + "/identity", timeout=10).read().decode()
    m = re.search(r'machineIdentifier="([^"]+)"', xml)
    if not m:
        raise RuntimeError("That address didn't answer like a Plex server")
    return m.group(1)


def server_id():
    mid = core.config.get("plex.machine_id")
    if not mid:
        url = core.config.get("plex.url")
        if not url:
            raise RuntimeError("Plex isn't set up (Settings > Services)")
        mid = identity(url)
        core.config.update({"plex": {"machine_id": mid}})
    return mid


def new_pin(forward_url):
    pin = _plex("POST", "https://plex.tv/api/v2/pins?strong=true")
    params = {"clientID": client_id(), "code": pin["code"], "context[device][product]": PRODUCT,
              "forwardUrl": forward_url}
    return {"id": pin["id"], "url": "https://app.plex.tv/auth#?" + urllib.parse.urlencode(params)}


def check_pin(pin_id):
    """Returns the Plex auth token once the user has approved, else None."""
    return _plex("GET", f"https://plex.tv/api/v2/pins/{int(pin_id)}").get("authToken")


def identify(token):
    """Who is this, and may they use Bookarr? Returns dict or raises PermissionError."""
    user = _plex("GET", "https://plex.tv/api/v2/user", token)
    resources = _plex("GET", "https://plex.tv/api/v2/resources?includeHttps=1", token) or []
    mine = server_id()
    srv = next((r for r in resources if r.get("clientIdentifier") == mine), None)
    if not srv:
        raise PermissionError("This Plex account doesn't have access to this Plex server.")
    return {"plex_id": str(user["id"]), "username": user.get("username") or user.get("title") or "user",
            "thumb": user.get("thumb") or "", "admin": bool(srv.get("owned"))}
