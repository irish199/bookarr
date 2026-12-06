"""Single sign-on with OpenID Connect (Authentik, Authelia, Keycloak, Pocket ID, Google...).

Authorization code flow with PKCE. The ID token comes straight from the provider's token endpoint over TLS, so
its claims (issuer, audience, nonce, expiry) are checked without verifying the signature, as OpenID Connect
Core 3.1.3.7 allows; user details come from the userinfo endpoint.
"""
import base64
import hashlib
import json
import secrets
import time
import urllib.parse

import config
import core

_flows = {}          # state -> {nonce, verifier, created}
_disco = {}


def enabled():
    c = config.get("oidc") or {}
    return bool(c.get("enabled") and c.get("issuer") and c.get("client_id"))


def discovery(issuer=None):
    issuer = (issuer or config.get("oidc.issuer") or "").rstrip("/")
    d = _disco.get(issuer)
    if d and time.time() - d["at"] < 3600:
        return d["doc"]
    url = issuer if issuer.endswith("/.well-known/openid-configuration") else issuer + "/.well-known/openid-configuration"
    doc = json.loads(core._req(url, raw=True, timeout=15, limit=1048576))
    for k in ("authorization_endpoint", "token_endpoint", "issuer"):
        if not doc.get(k):
            raise RuntimeError(f"the provider's discovery document has no {k}")
    _disco[issuer] = {"at": time.time(), "doc": doc}
    return doc


def test(cfg):
    doc = discovery(cfg.get("issuer"))
    return f"Found {doc['issuer']}. Use {redirect_uri(None)} as the redirect URI in your provider."


def redirect_uri(base):
    base = (config.get("general.app_url") or base or "").rstrip("/")
    return base + "/api/auth/oidc/callback"


def _b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def start(base):
    """Returns (state, URL to send the browser to)."""
    c, doc = config.get("oidc"), discovery()
    state, nonce, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    for k in [k for k, v in _flows.items() if time.time() - v["created"] > 600]:
        _flows.pop(k, None)
    _flows[state] = {"nonce": nonce, "verifier": verifier, "created": time.time(), "base": base}
    q = {"response_type": "code", "client_id": c["client_id"], "redirect_uri": redirect_uri(base), "scope": c.get("scopes") or "openid profile email",
         "state": state, "nonce": nonce, "code_challenge": _b64(hashlib.sha256(verifier.encode()).digest()), "code_challenge_method": "S256"}
    return state, doc["authorization_endpoint"] + ("&" if "?" in doc["authorization_endpoint"] else "?") + urllib.parse.urlencode(q)


def _claims(id_token):
    try:
        payload = id_token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError):
        raise PermissionError("the provider sent a malformed ID token") from None


def finish(state, cookie_state, code):
    """Exchange the code. Returns {sub, username, email, groups, admin}. Raises PermissionError."""
    flow = _flows.pop(state or "", None)
    if not flow or not cookie_state or not secrets.compare_digest(state, cookie_state) or time.time() - flow["created"] > 600:
        raise PermissionError("This sign in expired or wasn't started in this browser. Try again.")
    c, doc = config.get("oidc"), discovery()
    form = {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri(flow["base"]),
            "client_id": c["client_id"], "code_verifier": flow["verifier"]}
    headers = {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}
    if c.get("client_secret"):
        headers["Authorization"] = "Basic " + base64.b64encode(
            f"{urllib.parse.quote(c['client_id'], safe='')}:{urllib.parse.quote(c['client_secret'], safe='')}".encode()).decode()
    try:
        tok = json.loads(core._req(doc["token_endpoint"], data=urllib.parse.urlencode(form).encode(), headers=headers,
                                   method="POST", raw=True, timeout=20, limit=1048576))
    except Exception as e:
        raise PermissionError(f"The provider refused the sign in ({e}).") from None
    if not tok.get("id_token"):
        raise PermissionError("The provider didn't return an ID token (is the openid scope on?).")
    cl = _claims(tok["id_token"])
    aud = cl.get("aud") if isinstance(cl.get("aud"), list) else [cl.get("aud")]
    if cl.get("iss") != doc["issuer"] or c["client_id"] not in aud or cl.get("nonce") != flow["nonce"] or float(cl.get("exp", 0)) < time.time():
        raise PermissionError("The ID token didn't check out (issuer, audience, nonce or expiry).")
    info = dict(cl)
    if doc.get("userinfo_endpoint") and tok.get("access_token"):
        try:
            info.update(json.loads(core._req(doc["userinfo_endpoint"], headers={"Authorization": "Bearer " + tok["access_token"]},
                                             raw=True, timeout=15, limit=1048576)))
        except Exception:
            pass
    if info.get("sub") != cl.get("sub"):
        raise PermissionError("The provider's user details didn't match the ID token.")
    groups = info.get("groups") or []
    groups = [groups] if isinstance(groups, str) else [str(g) for g in groups]
    if c.get("allowed_group") and c["allowed_group"] not in groups:
        raise PermissionError("Your account isn't in the group allowed to use Bookarr.")
    name = info.get(c.get("username_claim") or "preferred_username") or info.get("preferred_username") or info.get("email") or cl["sub"]
    return {"sub": str(cl["sub"]), "username": str(name)[:60], "email": info.get("email") or "", "groups": groups,
            "admin": bool(c.get("admin_group")) and c["admin_group"] in groups}
