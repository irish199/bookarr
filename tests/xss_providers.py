from playwright.sync_api import sync_playwright
B = "http://127.0.0.1:8772"; alerts, errs = [], []
with sync_playwright() as p:
    pg = p.chromium.launch().new_page()
    pg.on("dialog", lambda d: (alerts.append(d.message) if d.type == "alert" else None, d.dismiss()))
    pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.goto(B); pg.wait_for_timeout(1200)
    pg.fill("#su", "admin"); pg.fill("#sp", "adminpass1"); pg.click("button:text-is('Next')"); pg.wait_for_timeout(1200)
    evil = "<img src=x onerror=alert(1)>'\");alert(2);//"
    r = pg.request.post(B + "/api/setup/save", data={
        "indexers": [{"implementation": "newznab", "name": evil, "enabled": True, "url": "http://x.example", "api_key": "k"}],
        "download_clients": [{"implementation": "sabnzbd", "name": evil, "enabled": True, "url": "http://y.example", "api_key": "k"}]})
    print("save", r.status, r.text()[:80])
    print("bad url refused:", pg.request.post(B + "/api/setup/save", data={"indexers": [{"implementation": "newznab", "url": "javascript:alert(1)"}]}).status)
    pg.reload(); pg.wait_for_timeout(1500)
    names = []
    for _ in range(2):                                   # Audiobookshelf -> Download client -> Indexer
        pg.click("button:text-is('Next')"); pg.wait_for_timeout(1500)
        for c in pg.query_selector_all(".pcard:not(.padd)"):
            names.append(c.query_selector(".pt").inner_text())
            c.click(); pg.wait_for_timeout(500)
            pg.click(".mbox button:text-is('Cancel')"); pg.wait_for_timeout(300)
    print("card names shown as text:", names)
    print("PASS no injected script ran" if not alerts else f"FAIL alerts {alerts}"); print("page errors:", errs)
