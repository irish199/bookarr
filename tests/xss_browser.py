"""Browser checks on a finished setup: stored XSS via usernames/monitors, forged request data. Needs /cfg/config.json (live, read only)."""
import json, sys
from playwright.sync_api import sync_playwright
live = json.load(open("/cfg/config.json"))
B = "http://127.0.0.1:8768"
fired, errs = [], []
with sync_playwright() as p:
    br = p.chromium.launch(); pg = br.new_page()
    pg.on("dialog", lambda d: (fired.append(d.message), d.dismiss()) if d.type == "alert" else d.dismiss())
    pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.goto(B); pg.wait_for_timeout(1200)
    pg.fill("#su", "admin"); pg.fill("#sp", "correcthorse1"); pg.click("button:text-is('Next')"); pg.wait_for_timeout(1200)
    a, qb = live["audiobookshelf"], live["qbittorrent"]
    r = pg.request.post(B + "/api/setup/save", data={"audiobookshelf": {k: a[k] for k in ("url", "token", "library_audiobook", "library_ebook")},
                        "qbittorrent": {k: qb[k] for k in ("url", "username", "password")}})
    print("save", r.status)
    print("finish", pg.request.post(B + "/api/setup/finish", data={}).status)
    for name in ["x\\');alert(1);//", "<img src=x onerror=alert(2)>", "q\"onmouseover=alert(3) x=\""]:
        print("create user", repr(name), pg.request.post(B + "/api/users/create", data={"username": name, "password": "password12"}).status)
    print("monitor bad series key", pg.request.post(B + "/api/monitor", data={"type": "series", "key": "\"><img src=x onerror=alert(4)>", "name": "x"}).status)
    print("monitor bad type", pg.request.post(B + "/api/monitor", data={"type": "<script>", "key": "x", "name": "x"}).status)
    print("monitor xss author name", pg.request.post(B + "/api/monitor", data={"type": "author", "key": "x", "name": "Bob');alert(5);//<img src=x onerror=alert(6)>"}).status)
    r = pg.request.post(B + "/api/request", data={"book": {"asin": "B002UZZ93G", "title": "HACKED <b>", "author": "../../etc", "release": "1999-01-01",
                                                  "cover": "https://evil.example/track.png", "minutes": 1}, "kinds": ["audiobook"]})
    print("forged request", r.status, r.text()[:80])
    req = pg.request.get(B + "/api/requests").json()
    if req:
        x = req[0]; print("stored:", x["title"], "|", x["author"], "|", x["cover"][:40])
        check_forged = x["title"] != "HACKED <b>" and "evil" not in (x["cover"] or "")
        print("PASS forged book data ignored" if check_forged else "FAIL forged book data stored")
    print("bad asin", pg.request.post(B + "/api/request", data={"book": {"asin": "../../x"}, "kinds": ["audiobook"]}).status)
    for h in ["#/users", "#/wanted", "#/requests"]:
        pg.goto(B + "/" + h); pg.wait_for_timeout(2500)
        pg.mouse.move(400, 300); pg.hover("body")
    for b in pg.query_selector_all("button:text-is('Password')")[:0]:
        pass
    print("PASS no injected script ran" if not fired else f"FAIL alerts fired: {fired}")
    print("page errors:", errs)
