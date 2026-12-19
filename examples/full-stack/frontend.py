from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


class Handler(BaseHTTPRequestHandler):
    def send(self, status, content_type, data):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def proxy(self, path, body=None):
        connection = HTTPConnection("127.0.0.1", 8086, timeout=3)
        try:
            connection.request(self.command, path, body, {"Content-Type": "application/json"})
            with connection.getresponse() as response:
                self.send(response.status, "application/json", response.read())
        except (OSError, HTTPException):
            self.send(502, "application/json", b'{"error":"backend unavailable"}')
        finally:
            connection.close()

    def do_GET(self):
        if self.path == "/":
            self.send(200, "text/html; charset=utf-8", Path("index.html").read_bytes())
        elif self.path == "/healthz":
            self.proxy("/healthz")
        elif self.path.startswith("/api/notes/"):
            self.proxy(self.path[4:])
        else:
            self.send(404, "text/plain", b"Not found")

    def do_POST(self):
        if self.path != "/api/notes":
            return self.send(404, "text/plain", b"Not found")
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 4096:
                raise ValueError
        except ValueError:
            return self.send(400, "text/plain", b"Invalid content length")
        self.proxy("/notes", self.rfile.read(size))


if __name__ == "__main__":
    with ThreadingHTTPServer(("127.0.0.1", 8087), Handler) as server:
        server.serve_forever()
