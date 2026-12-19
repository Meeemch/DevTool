from http.server import BaseHTTPRequestHandler
import json
from socketserver import TCPServer
from uuid import UUID, uuid4

from psycopg import Error as DatabaseError
from redis.exceptions import RedisError

from storage import database, queue


INSTANCE = str(uuid4())


class Handler(BaseHTTPRequestHandler):
    def respond(self, status, document):
        payload = json.dumps(document).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        try:
            if self.path == "/healthz":
                with database() as connection, queue() as redis:
                    connection.execute("SELECT id FROM jobs LIMIT 1").close()
                    redis.ping()
                self.respond(200, {"status": "ok", "instance": INSTANCE})
                return
            if not self.path.startswith("/jobs/"):
                self.respond(404, {"error": "not found"})
                return
            try:
                job = UUID(self.path.removeprefix("/jobs/"))
            except ValueError:
                self.respond(404, {"error": "not found"})
                return
            with database() as connection:
                row = connection.execute("SELECT result FROM jobs WHERE id = %s", (job,)).fetchone()
            if row is None:
                self.respond(404, {"error": "not found"})
            else:
                self.respond(200, {"id": str(job), "result": row[0]})
        except (DatabaseError, RedisError):
            self.respond(503, {"error": "storage unavailable"})

    def do_POST(self):
        if self.path != "/jobs":
            self.respond(404, {"error": "not found"})
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 4096:
                raise ValueError
            document = json.loads(self.rfile.read(size))
            value = document.get("input") if isinstance(document, dict) else None
            if not isinstance(value, str) or not value.strip() or len(value) > 256 or "\x00" in value:
                raise ValueError
        except (ValueError, UnicodeError):
            self.respond(400, {"error": "expected JSON with input text"})
            return
        job = uuid4()
        try:
            with database() as connection:
                connection.execute("INSERT INTO jobs (id, input) VALUES (%s, %s)", (job, value)).close()
            with queue() as redis:
                redis.rpush("jobs", str(job))
        except (DatabaseError, RedisError):
            self.respond(503, {"error": "storage unavailable"})
            return
        self.respond(202, {"id": str(job)})


class Server(TCPServer):
    allow_reuse_address = True


if __name__ == "__main__":
    with Server(("127.0.0.1", 8088), Handler) as server:
        server.serve_forever()
