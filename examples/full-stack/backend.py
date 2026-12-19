from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import time

import psycopg

from database import PORT, SOCKETS


def connect():
    return psycopg.connect(host=str(SOCKETS), port=PORT, user="devtool",
                           dbname="postgres", connect_timeout=2)


class Handler(BaseHTTPRequestHandler):
    def respond(self, code, value):
        data = json.dumps(value).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        try:
            with connect() as db:
                if self.path == "/healthz":
                    db.execute("SELECT id FROM notes LIMIT 1")
                    self.respond(200, {"status": "ok"})
                elif self.path.startswith("/notes/") and self.path[7:].isdigit():
                    row = db.execute("SELECT content FROM notes WHERE id = %s",
                                     (int(self.path[7:]),)).fetchone()
                    if row:
                        self.respond(200, {"content": row[0]})
                    else:
                        self.respond(404, {})
                else:
                    self.respond(404, {})
        except psycopg.Error:
            self.respond(503, {"error": "database unavailable"})

    def do_POST(self):
        if self.path != "/notes":
            return self.respond(404, {})
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 4096:
                raise ValueError
            content = json.loads(self.rfile.read(size))["content"]
            if not isinstance(content, str) or not content.strip():
                raise ValueError
        except (TypeError, KeyError, ValueError):
            return self.respond(400, {"error": "invalid note"})
        try:
            with connect() as db:
                row = db.execute("INSERT INTO notes(content) VALUES (%s) RETURNING id",
                                 (content,)).fetchone()
            self.respond(201, {"id": row[0]})
        except psycopg.Error:
            self.respond(503, {"error": "database unavailable"})


def initialize():
    deadline = time.monotonic() + 8
    while True:
        try:
            with connect() as db:
                db.execute("""
                    CREATE TABLE IF NOT EXISTS notes (
                        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                        content text NOT NULL
                    )
                """)
            return
        except psycopg.OperationalError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.2)


if __name__ == "__main__":
    initialize()
    with ThreadingHTTPServer(("127.0.0.1", 8086), Handler) as server:
        server.serve_forever()
