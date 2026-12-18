from contextlib import closing
from http.server import BaseHTTPRequestHandler
import json
from socketserver import TCPServer
import sqlite3

from setup_db import connect


def counter_value(increment=False):
    with closing(connect()) as connection, connection:
        if increment:
            connection.execute("UPDATE counter SET value = value + 1 WHERE id = 1")
        (value,) = connection.execute("SELECT value FROM counter WHERE id = 1").fetchone()
        return value


class Handler(BaseHTTPRequestHandler):
    def send_json(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_counter(self, *, increment=False, health=False):
        try:
            value = counter_value(increment)
        except sqlite3.Error:
            self.send_json(503, {"error": "database unavailable"})
            return
        self.send_json(200, {"status": "ok"} if health else {"count": value})

    def do_GET(self):
        if self.path == "/healthz":
            self.read_counter(health=True)
        elif self.path == "/counter":
            self.read_counter()
        else:
            self.send_json(404, {"error": "not found"})

    def do_POST(self):
        if self.path == "/counter":
            self.read_counter(increment=True)
        else:
            self.send_json(404, {"error": "not found"})


class Server(TCPServer):
    allow_reuse_address = True


if __name__ == "__main__":
    with Server(("127.0.0.1", 8082), Handler) as server:
        print("http://127.0.0.1:8082", flush=True)
        server.serve_forever()
