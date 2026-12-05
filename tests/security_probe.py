"""Attack a fresh Bookarr instance (empty config) and check each defence. Usage: python security_probe.py http://host:port"""
import http.client, json, socket, sys, time, urllib.parse

BASE = sys.argv[1].rstrip("/")
U = urllib.parse.urlparse(BASE)
results = []


def call(method, path, body=None, headers=None, raw=None):
    c = http.client.HTTPConnection(U.hostname, U.port, timeout=20)
    h = {"Content-Type": "application/json"} if body is not None else {}
    h.update(headers or {})
    c.request(method, path, body=raw if raw is not None else (json.dumps(body) if body is not None else None), headers=h)
    r = c.getresponse()
    data = r.read()
    try:
        data = json.loads(data)
    except ValueError:
        pass
    return r.status, data, dict(r.getheaders())


def check(name, ok, detail=""):
    results.append(ok)
    print(("PASS " if ok else "FAIL ") + name + (f"  ({detail})" if detail else ""))


# setup window: nothing but status/admin before an admin exists
s, d, _ = call("POST", "/api/setup/test/audiobookshelf", {"audiobookshelf": {"url": "http://169.254.169.254", "token": "x"}})
check("setup test (SSRF) refused before admin exists", s == 401, s)
s, d, _ = call("POST", "/api/setup/save", {"audiobookshelf": {"url": "http://evil"}})
check("setup save refused before admin exists", s == 401, s)
s, d, h = call("POST", "/api/setup/admin", {"username": "admin", "password": "correcthorse1"})
cookie = h.get("Set-Cookie", "").split(";")[0]
check("admin created", s == 200 and cookie.startswith("bk_session="), s)
s, d, _ = call("POST", "/api/setup/save", {"audiobookshelf": {"url": "http://evil"}})
check("setup save refused for strangers after admin exists", s == 401, s)
s, d, _ = call("GET", "/api/setup/status")
check("setup status hides settings from strangers", s == 200 and "settings" not in d, list(d))
s, d, _ = call("POST", "/api/setup/admin", {"username": "evil", "password": "evilevil1"})
check("second admin refused", s in (401, 409), s)
s, d, _ = call("GET", "/api/setup/status", headers={"Cookie": cookie})
check("setup status works for the admin", s == 200 and "settings" in d, s)
s, d, _ = call("POST", "/api/setup/save", {"general": {"audible_region": "us"}}, headers={"Cookie": cookie})
check("setup save works for the admin", s == 200, s)

# CSRF
s, d, _ = call("POST", "/api/auth/login", raw="username=admin&password=x", headers={"Content-Type": "application/x-www-form-urlencoded"})
check("form-encoded POST refused (CSRF)", s == 415, s)
s, d, _ = call("POST", "/api/setup/save", {"general": {}}, headers={"Cookie": cookie, "Origin": "https://evil.example"})
check("cross-origin POST refused (CSRF)", s == 403, s)

# headers
s, d, h = call("GET", "/")
for k in ("Content-Security-Policy", "X-Frame-Options", "X-Content-Type-Options", "Referrer-Policy", "Permissions-Policy"):
    check(f"header {k}", k in h)
check("server header hides version", "1." not in h.get("Server", ""), h.get("Server"))
s, d, h = call("GET", "/health", headers={"X-Forwarded-Proto": "https"})
check("HSTS behind HTTPS", "Strict-Transport-Security" in h)

# unauthenticated access, path traversal, id validation
check("API needs sign in", call("GET", "/api/me")[0] in (401, 409))
for p in ("/static/../server.py", "/static/..%2fserver.py", "/static/%2e%2e/config.json"):
    check(f"traversal {p}", call("GET", p)[0] == 404)
check("image proxy id validated", call("GET", "/img/cover/..%2f..%2fapi%2fme", headers={"Cookie": cookie})[0] in (400, 404, 409))

# body limits
sock = socket.create_connection((U.hostname, U.port), timeout=10)
sock.sendall(b"POST /api/auth/login HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nContent-Length: -1\r\n\r\n")
t = time.time()
try:
    reply = sock.recv(200)
except socket.timeout:
    reply = b""
check("negative Content-Length answered at once", reply[9:12] in (b"400", b"413") and time.time() - t < 5, reply[:20])
s, d, _ = call("POST", "/api/auth/login", raw="{" + " " * 300000 + "}", headers={"Content-Type": "application/json"})
check("oversized body refused", s == 413, s)

# Plex pin hijack (pin id not started in this browser)
s, d, _ = call("GET", "/api/auth/pin/123456789")
check("foreign Plex pin refused", s == 403, s)

# brute force lockout
for i in range(10):
    call("POST", "/api/auth/login", {"username": "admin", "password": f"wrong{i}"})
s, d, _ = call("POST", "/api/auth/login", {"username": "admin", "password": "correcthorse1"})
check("account locked after 10 failures (even with the right password)", s == 429, s)

ok = all(results)
print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if ok else 1)
