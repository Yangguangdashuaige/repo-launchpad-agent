"""Trusted, standard-library-only tools mounted in disposable helper containers."""
import http.client
import http.server
import json
import re
import socket
import sys
import time
from html.parser import HTMLParser


class VisibleText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hidden = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "template"):
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style", "template"):
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, text):
        if not self.hidden and text.strip():
            self.parts.append(text.strip())


def probe(port, requests):
    until = time.monotonic() + 60
    while True:
        try:
            with socket.create_connection(("127.0.0.1", port), 1):
                break
        except OSError:
            if time.monotonic() > until:
                raise
            time.sleep(.25)
    for request in requests:
        client = http.client.HTTPConnection("127.0.0.1", port, timeout=8)
        try:
            body = request.get("body")
            client.request(request["method"], request["path"], body.encode() if body is not None else None,
                           {"Content-Type": "application/json"} if body is not None else {})
            response = client.getresponse()
            raw = response.read(131073)
            mime = response.getheader("Content-Type", "").split(";")[0].lower()
            text = raw[:131072].decode("utf-8", "replace")
            shortened = mime == "text/html" and len(text) > 2800
            if shortened:
                parser = VisibleText()
                parser.feed(text)
                text = " ".join(parser.parts)
            print(json.dumps({"status": response.status, "body": text[:2800], "mime": mime,
                              "excerpt": shortened or len(raw) > 131072 or len(text) > 2800}, ensure_ascii=False))
        finally:
            client.close()


class WebPreview(http.server.BaseHTTPRequestHandler):
    timeout = 12
    policy = ("sandbox allow-scripts allow-same-origin allow-forms; default-src 'self'; "
              "script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
              "connect-src 'self'; form-action 'self'; frame-ancestors 'none'; object-src 'none'; "
              "base-uri 'self'; worker-src 'none'")

    def forward(self):
        site = self.headers.get("Sec-Fetch-Site", "")
        clicked = self.command == "GET" and self.headers.get("Sec-Fetch-User") == "?1"
        if (not re.fullmatch(r"127[.]0[.]0[.]1:[0-9]+", self.headers.get("Host", "")) or
                site not in ("same-origin", "none") and not clicked or
                not self.path.startswith("/") or self.path.startswith("//")):
            self.send_error(403)
            return
        client = http.client.HTTPConnection(*self.server.upstream, timeout=8)
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 <= size <= 65536:
                self.send_error(413)
                return
            # No ambient browser credentials reach the project, and project
            # headers (including cookies and redirects) never reach the browser.
            client.request(self.command, self.path, body=self.rfile.read(size) if size else None,
                           headers={"Content-Type": self.headers.get("Content-Type", "application/octet-stream")})
            response = client.getresponse()
            body = response.read(2097153)
            if len(body) > 2097152:
                self.send_error(413)
                return
            self.send_response(response.status)
            mime = response.getheader("Content-Type", "text/plain").split(";")[0].strip()
            self.send_header("Content-Type", mime if re.fullmatch("[a-zA-Z0-9.+-]+/[a-zA-Z0-9.+-]+", mime) else "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", self.policy)
            self.end_headers()
            self.wfile.write(body)
        except (ValueError, OSError, http.client.HTTPException):
            self.send_error(502)
        finally:
            client.close()

    do_GET = do_POST = forward


class PackageRegistry(http.server.BaseHTTPRequestHandler):
    timeout = 20

    def do_GET(self):
        if not re.fullmatch(r"/[a-zA-Z0-9@%_./!~+-]{1,600}", self.path) or self.path.startswith("//"):
            self.send_error(400)
            return
        client = http.client.HTTPSConnection("registry.npmjs.org", timeout=18)
        try:
            client.request("GET", self.path, headers={"Accept": self.headers.get("Accept", "application/json")})
            response = client.getresponse()
            if response.status != 200:
                self.send_error(404)
                return
            data = response.read(12 * 1024 * 1024 + 1)
            if len(data) > 12 * 1024 * 1024:
                self.send_error(413)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Type", response.getheader("Content-Type", "application/octet-stream"))
            self.end_headers()
            self.wfile.write(data)
        except (OSError, http.client.HTTPException):
            self.send_error(502)
        finally:
            client.close()


if __name__ == "__main__":
    if sys.argv[1] == "static":
        class Static(http.server.SimpleHTTPRequestHandler):
            def end_headers(self):
                self.send_header("Content-Security-Policy", WebPreview.policy)
                super().end_headers()
        with http.server.ThreadingHTTPServer(("0.0.0.0", 8000), Static) as server:
            server.serve_forever()
    elif sys.argv[1] == "probe":
        probe(int(sys.argv[2]), json.loads(sys.argv[3]))
    elif sys.argv[1] == "web":
        with http.server.ThreadingHTTPServer(("0.0.0.0", 8080), WebPreview) as server:
            server.upstream = (sys.argv[2], int(sys.argv[3]))
            server.serve_forever()
    elif sys.argv[1] == "npm":
        with http.server.ThreadingHTTPServer(("0.0.0.0", 8088), PackageRegistry) as server:
            server.serve_forever()
