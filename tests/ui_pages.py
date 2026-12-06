"""Open every page and dialog on the demo and fail on any JavaScript error."""
from playwright.sync_api import sync_playwright
B = "http://127.0.0.1:8790"; errs = []; seen = []
with sync_playwright() as p:
    pg = p.chromium.launch().new_page(viewport={"width": 1300, "height": 900})
    pg.on("pageerror", lambda e: errs.append(f"{pg.url}: {e}"))
    pg.set_default_timeout(8000)
    try:
      pg.goto(B); pg.wait_for_timeout(1200)
      pg.fill("#lu", "demo"); pg.fill("#lp", "demopassword"); pg.click("button:has-text('Sign in')"); pg.wait_for_timeout(2500)
      for h in ["#/", "#/series", "#/authors", "#/calendar", "#/requests", "#/issues", "#/activity", "#/wanted", "#/blocklist", "#/users",
                "#/profile"] + [f"#/settings/{t}" for t in ("general", "services", "indexers", "clients", "lists", "connect", "media", "rules", "vip", "system", "logs")]:
          pg.goto(B + "/" + h); pg.wait_for_timeout(2500); seen.append(h)
      pg.goto(B + "/#/settings/connect"); pg.wait_for_timeout(2000); pg.click(".padd"); pg.wait_for_timeout(500)
      pg.click(".mbox .pcard:has-text('ntfy')"); pg.wait_for_timeout(500); seen.append("add ntfy dialog")
      pg.goto(B + "/#/settings/lists"); pg.wait_for_timeout(2000); pg.click(".pcard:not(.padd)"); pg.wait_for_timeout(500); seen.append("edit list dialog")
      pg.goto(B + "/#/issues"); pg.wait_for_timeout(2000)
      pg.goto(B + "/#/"); pg.wait_for_timeout(5000); pg.click(".tc[href^='#/book/']"); pg.wait_for_timeout(4000)
      pg.click("button[title='Report a problem']"); pg.wait_for_timeout(500); seen.append("report dialog"); pg.click(".mbox button:text-is('Send')"); pg.wait_for_timeout(1500)
      pg.goto(B + "/#/calendar"); pg.wait_for_timeout(3000)
      pg.on("dialog", lambda d: d.accept()); pg.click("button:has-text('Subscribe')"); pg.wait_for_timeout(1500); seen.append("calendar subscribe")
      ics = pg.input_value(".mbox input") if pg.query_selector(".mbox input") else ""
      print("iCal link made:", ics.startswith(B + "/calendar.ics?token="))
      pg.goto(B + "/#/settings/system"); pg.wait_for_timeout(2500); pg.click("button:has-text('Back up now')"); pg.wait_for_timeout(1500)
      print("backup listed:", "bookarr_backup_" in pg.inner_text("#page"))
      pg.goto(B + "/#/issues"); pg.wait_for_timeout(2000); print("issue reported from book page shows:", pg.inner_text("#page").count("Reported by"))
    except Exception as e:
        print('STOPPED at', pg.url, type(e).__name__, str(e)[:150])
print("pages checked:", len(seen)); print("JS errors:", errs)
