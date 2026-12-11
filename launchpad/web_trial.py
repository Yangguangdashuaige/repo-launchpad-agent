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
        def locate(selector):
            matches = page.locator(selector)
            if matches.count() > 1:
                visible = matches.filter(visible=True)
                if visible.count() == 1:
                    return visible
            return matches
        def act(steps):
            for i, step in enumerate(steps, 1):
                try:
                    node = locate(step["selector"])
                    if step["action"] == "click":
                        node.click()
                    elif step["action"] == "press":
                        node.press(step["value"])
                    else:
                        node.fill(step["value"])
                except Exception as exc:
                    raise ValueError(f"操作 {i} {step['action']} {step['selector']} 失败：{str(exc)[:500]}") from exc
        if mode == "inspect":
            act(spec.get("steps", []))
            page.locator("button,input,textarea,select,[role=button],a[href]").first.wait_for(state="attached")
            result = {"title": page.title()[:200], "body": page.locator("body").inner_text()[:900],
                      "result_ids": page.locator("[id]").evaluate_all(
                          """xs=>xs.filter(x=>x.getClientRects().length && /output|result|status|preview|total/i.test(x.id))
                          .slice(0,30).map(x=>[x.tagName,x.id])"""),
                      "controls": page.locator("button,input,textarea,select,[role=button],a[href]").evaluate_all(
                          """xs=>xs.filter(x=>x.getClientRects().length).map(x=>{
                          const rect=x.getBoundingClientRect(), hit=document.elementFromPoint(rect.x+rect.width/2,rect.y+rect.height/2);
                          let parts=[], elem=x;
                          while(elem && elem.nodeType===1){
                            if(elem.id && document.querySelectorAll('#'+CSS.escape(elem.id)).length===1){
                              parts.unshift('#'+CSS.escape(elem.id));break;
                            }
                            const siblings=elem.parentElement ? Array.from(elem.parentElement.children).filter(e=>e.tagName===elem.tagName):[elem];
                            parts.unshift(elem.tagName.toLowerCase()+':nth-of-type('+(siblings.indexOf(elem)+1)+')');
                            elem=elem.parentElement;
                          }
                          return {reachable:x.contains(hit),tag:x.tagName,id:x.id,selector:parts.join(' > '),type:x.type,cls:typeof x.className==='string'?x.className.slice(0,80):'',
                          label:(x.getAttribute('aria-label') || x.title || x.placeholder || x.innerText || '')
                          .trim().slice(0,85)}}).sort((a,b)=>Number(b.reachable)-Number(a.reachable)).slice(0,64)""")}
        else:
            def observe():
                locator = locate(spec["selector"])
                if spec["read"] == "visibility":
                    if locator.count() != 1:
                        raise ValueError("可见性目标必须是唯一存在的元素。")
                    return "visible" if locator.is_visible() else "hidden"
                return locator.input_value() if spec["read"] == "value" else locator.inner_text()
            try:
                target = locate(spec["selector"])
                initial = observe()[:2000] if spec["read"] == "visibility" or target.count() == 1 and target.is_visible() else None
            except Exception:
                if spec["read"] == "visibility":
                    raise
                initial = None
            act(spec["steps"])
            from playwright.sync_api import expect
            locator = locate(spec["selector"])
            if spec["read"] == "visibility" and spec["expected"] == "hidden":
                expect(locator).to_be_hidden()
            else:
                expect(locator).to_be_visible()
            if spec["read"] == "value":
                expect(locator).to_have_value(spec["expected"])
            elif spec["read"] == "text":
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
