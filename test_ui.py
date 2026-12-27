"""End-to-end UI check: open the player, paste the link, wait until the video is really playing."""
import sys, json, time
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
from playwright.sync_api import sync_playwright

LINK = "https://vt.tiktok.com/ZStNyHvkD/"

with sync_playwright() as pw:
    b = pw.chromium.launch(headless=True, args=["--autoplay-policy=no-user-gesture-required", "--mute-audio"])
    ctx = b.new_context(locale="en-US", viewport={"width": 1400, "height": 900})
    page = ctx.new_page()
    logs = []
    page.on("console", lambda m: logs.append(f"{m.type}: {m.text}"[:200]))
    page.on("pageerror", lambda e: logs.append("pageerror: " + str(e)[:200]))

    page.goto("http://127.0.0.1:8765/", wait_until="domcontentloaded", timeout=30000)
    page.fill("#link", LINK)
    page.click("#load")

    def snap():
        return page.evaluate("""() => {
            const v = document.getElementById('v');
            return {t: Math.round(v.currentTime * 10) / 10, dur: Math.round((v.duration || 0) * 10) / 10,
                    rs: v.readyState, paused: v.paused,
                    eps: document.querySelectorAll('#eps .ep').length,
                    active: document.querySelector('#eps .ep.active .num')?.textContent,
                    nowEp: document.getElementById('nowEp').textContent,
                    name: document.getElementById('dName').textContent,
                    overlay: document.getElementById('overlay').className};
        }""")

    ok = False
    for i in range(45):
        page.wait_for_timeout(2000)
        st = snap()
        print("load", i, json.dumps(st, ensure_ascii=False)[:240], flush=True)
        if st["t"] > 1.5 and st["rs"] >= 2:
            ok = True
            break

    page.screenshot(path="shots/ui.png")
    print("PLAYING:", ok, flush=True)

    if ok:
        before = snap()["active"]
        # jump to the last 2 seconds and check it rolls into the next episode by itself
        page.evaluate("() => { const v = document.getElementById('v'); v.currentTime = v.duration - 2; }")
        nxt = False
        for i in range(30):
            page.wait_for_timeout(2000)
            st = snap()
            print("next", i, json.dumps(st, ensure_ascii=False)[:200], flush=True)
            if st["active"] != before and st["t"] > 0.5 and st["rs"] >= 2:
                nxt = True
                break
        print("AUTONEXT:", nxt, flush=True)
        page.screenshot(path="shots/ui_next.png")

    print("console:", logs[-6:])
    b.close()

