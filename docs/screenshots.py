"""Take the README screenshots from a running demo (docs/demo.py). Needs Playwright.

    python docs/screenshots.py http://localhost:8790 docs/screenshots
"""
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://localhost:8790"
OUT = Path(sys.argv[2] if len(sys.argv) > 2 else "docs/screenshots")
OUT.mkdir(parents=True, exist_ok=True)
SHOTS = [("discover", "/#/", 8000), ("book", None, 5000), ("requests", "/#/requests", 3000), ("calendar", "/#/calendar", 6000),
         ("settings-indexers", "/#/settings/indexers", 3000), ("settings-clients", "/#/settings/clients", 2500)]
PHONE = {"discover", "book"}

with sync_playwright() as p:
    br = p.chromium.launch()
    for size, vp, scale in (("desktop", {"width": 1440, "height": 900}, 1), ("phone", {"width": 412, "height": 915}, 2)):
        pg = br.new_page(viewport=vp, device_scale_factor=scale)
        pg.goto(BASE); pg.wait_for_timeout(1500)
        pg.fill("#lu", "demo"); pg.fill("#lp", "demopassword"); pg.click("button:has-text('Sign in')"); pg.wait_for_timeout(3000)
        for name, path, wait in SHOTS:
            if size == "phone" and name not in PHONE:
                continue
            if name == "book":
                pg.goto(BASE + "/#/"); pg.wait_for_timeout(6000)
                card = pg.query_selector(".tc[href^='#/book/']")
                if not card:
                    continue
                card.click()
            else:
                pg.goto(BASE + path)
            pg.wait_for_timeout(wait)
            pg.screenshot(path=str(OUT / f"{name}-{size}.jpg"), type="jpeg", quality=82)
            print("saved", name, size)
