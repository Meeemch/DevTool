from http.server import BaseHTTPRequestHandler
import json
from socketserver import TCPServer


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/healthz":
            status, payload = 200, {"status": "ok"}
        elif self.path == "/":
            status, payload = 200, {"message": "Hello from DevTool"}
        else:
            status, payload = 404, {"error": "not found"}

        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class Server(TCPServer):
    allow_reuse_address = True


if __name__ == "__main__":
    with Server(("127.0.0.1", 8081), Handler) as server:
        print("http://127.0.0.1:8081", flush=True)
        server.serve_forever()
