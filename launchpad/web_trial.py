"""Declarative browser measurements, run only inside the isolated Chromium image."""
import functools
import http.server
import json
import sys
import threading
from urllib.parse import quote


def main():
    sys.path.insert(0, "/opt/launchpad-browser")
    from playwright.sync_api import sync_playwright
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from demo_tools import WebPreview

    class Handler(http.server.SimpleHTTPRequestHandler):
        def end_headers(self):
            self.send_header("Content-Security-Policy", WebPreview.policy)
            super().end_headers()

        def log_message(self, *_):
            pass

    mode, path = sys.argv[1:3]
    if mode in {"inspect", "check"}:
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Handler, directory="/repo"))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_port}/" + quote(path)
    else:
        url = path
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        page.set_default_timeout(4500)
        response = page.goto(url, wait_until="domcontentloaded", timeout=10000)
        if not response or not response.ok:
            raise ValueError("页面加载失败")
        spec = json.loads(sys.argv[3]) if len(sys.argv) > 3 else {}
        def act(steps):
            for step in steps:
                node = page.locator(step["selector"])
                if step["action"] == "click":
                    node.click()
                elif step["action"] == "press":
                    node.press(step["value"])
                else:
                    node.fill(step["value"])
        if mode == "inspect":
            act(spec.get("steps", []))
            page.locator("button,input,textarea,select,[role=button],a[href]").first.wait_for(state="attached")
            result = {"title": page.title()[:200], "body": page.locator("body").inner_text()[:900],
                      "result_ids": page.locator("[id]").evaluate_all(
                          """xs=>xs.filter(x=>x.getClientRects().length && /output|result|status|preview|total/i.test(x.id))
                          .slice(0,30).map(x=>[x.tagName,x.id])"""),
                      "controls": page.locator("button,input,textarea,select,[role=button],a[href]").evaluate_all(
                          """xs=>xs.filter(x=>x.getClientRects().length).slice(0,38).map(x=>({
                          tag:x.tagName,id:x.id,type:x.type,cls:typeof x.className==='string'?x.className.slice(0,80):'',
                          label:(x.getAttribute('aria-label') || x.title || x.placeholder || x.innerText || '')
                          .trim().slice(0,85)}))""")}
        else:
            def observe():
                locator = page.locator(spec["selector"])
                return locator.input_value() if spec["read"] == "value" else locator.inner_text()
            try:
                target = page.locator(spec["selector"])
                initial = observe()[:2000] if target.count() == 1 and target.is_visible() else None
            except Exception:
                initial = None
            act(spec["steps"])
            from playwright.sync_api import expect
            locator = page.locator(spec["selector"])
            expect(locator).to_be_visible()
            if spec["read"] == "value":
                expect(locator).to_have_value(spec["expected"])
            else:
                expect(locator).to_contain_text(spec["expected"])
            result = {"output": observe()[:2000], "initial": initial, "status": response.status,
                      "actions": len(spec["steps"]), "mime": "text/html", "title": page.title()[:200]}
            if result["output"] == initial:
                raise ValueError("操作后观测值未发生变化，请验证由用户操作产生的效果。")
            if any(s["action"] == "fill" and s["value"] == result["output"] and s["selector"] == spec["selector"]
                   for s in spec["steps"]):
                raise ValueError("观测只读回了输入值，请检查功能输出。")
        print(json.dumps(result))
        browser.close()


if __name__ == "__main__":
    main()
