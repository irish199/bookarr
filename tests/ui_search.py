from playwright.sync_api import sync_playwright
errs = []
with sync_playwright() as p:
    pg = p.chromium.launch().new_page(viewport={"width": 784, "height": 900})
    pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.goto("http://127.0.0.1:8774"); pg.wait_for_timeout(1200)
    pg.fill("#lu", "uitest"); pg.fill("#lp", "uitestpass1"); pg.click("button:has-text('Sign in')"); pg.wait_for_timeout(2500)
    pg.goto("http://127.0.0.1:8774/#/book/B00HDOP5HE"); pg.wait_for_selector("button[title='Search releases']", timeout=60000)
    pg.click("button[title='Search releases']"); pg.wait_for_timeout(800)
    if pg.query_selector(".mbox button:has-text('Audiobook')"):
        pg.click(".mbox button:has-text('Audiobook')")
    pg.wait_for_selector(".rrow", timeout=90000); pg.wait_for_timeout(500)
    pg.screenshot(path="/out/search-modal.png")
    btns = pg.query_selector_all(".rrow .btn")
    vis = [b.bounding_box() for b in btns]
    print("rows:", len(pg.query_selector_all(".rrow")), "| grab buttons:", len(btns), "| all inside the window:", all(v and v["x"] + v["width"] <= 784 for v in vis))
    print("page scrolls sideways:", pg.evaluate("document.querySelector('.mbox').scrollWidth > document.querySelector('.mbox').clientWidth"))
print("JS errors:", errs)
