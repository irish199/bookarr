from playwright.sync_api import sync_playwright
B = "http://127.0.0.1:8768"
msgs, alerts, errs = [], [], []
with sync_playwright() as p:
    br = p.chromium.launch(); pg = br.new_page()
    def on_dialog(d):
        (alerts if d.type == "alert" else msgs).append(d.message); d.dismiss()
    pg.on("dialog", on_dialog); pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.goto(B); pg.wait_for_timeout(1000)
    pg.fill("#lu", "admin"); pg.fill("#lp", "correcthorse1"); pg.click("button:has-text('Sign in')"); pg.wait_for_timeout(2000)
    r = pg.request.post(B + "/api/request", data={"book": {"asin": "B0CY5T1ZWR", "title": "HACKED <b>", "author": "../../etc",
                        "release": "1999-01-01", "cover": "https://evil.example/t.png", "minutes": 1}, "kinds": ["audiobook"]})
    print("forged request", r.status, r.text()[:60])
    x = pg.request.get(B + "/api/requests").json()[0]
    print("stored:", x["title"], "|", x["author"], "|", x["release"], "|", (x["cover"] or "")[:45])
    print("PASS forged book data ignored" if x["title"] != "HACKED <b>" and "evil" not in (x["cover"] or "") else "FAIL forged data stored")
    pg.goto(B + "/#/users"); pg.wait_for_timeout(2000)
    for b in pg.query_selector_all("button:text-is('Password')") + pg.query_selector_all("button:text-is('Delete')"):
        b.click(); pg.wait_for_timeout(300)
    for m in msgs: print("dialog:", m)
    print("PASS no injected script ran" if not alerts else f"FAIL alerts: {alerts}")
    print("page errors:", errs)
