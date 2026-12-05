from playwright.sync_api import sync_playwright
errs = []
with sync_playwright() as p:
    pg = p.chromium.launch().new_page(viewport={"width": 412, "height": 915}, device_scale_factor=2)
    pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.goto("http://127.0.0.1:8773"); pg.wait_for_timeout(1500)
    pg.fill("#lu", "uitest"); pg.fill("#lp", "uitestpass1"); pg.click("button:has-text('Sign in')"); pg.wait_for_timeout(2500)
    pg.goto("http://127.0.0.1:8773/#/book/B0HPBLMGGT"); pg.wait_for_selector("img.poster", timeout=60000); pg.wait_for_timeout(1500)
    pg.screenshot(path="/out/nocover.png")
    print("poster src is placeholder:", pg.eval_on_selector("img.poster", "e=>e.src.startsWith('data:image/svg')"))
print("page errors:", errs)
