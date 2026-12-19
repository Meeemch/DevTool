from http.client import HTTPConnection
import json
import time
from uuid import uuid4


def request(method, path, expected, body=None):
    connection = HTTPConnection("127.0.0.1", 8088, timeout=3)
    headers = {"Content-Type": "application/json"}
    try:
        connection.request(method, path, None if body is None else json.dumps(body), headers)
        with connection.getresponse() as response:
            if response.status != expected:
                raise SystemExit(f"{method} {path}: HTTP {response.status}, ожидается {expected}")
            return json.loads(response.read())
    finally:
        connection.close()


def main():
    request("GET", "/healthz", 200)
    text = f"verify-{uuid4().hex}"
    job_id = request("POST", "/jobs", 202, {"input": text})["id"]
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        result = request("GET", f"/jobs/{job_id}", 200)["result"]
        if result == text.upper():
            print(f"API → Redis → воркер → PostgreSQL → API: задание {job_id} проверено.")
            return
        if result is not None:
            raise SystemExit(f"Задание {job_id} обработано неверно.")
        time.sleep(0.2)
    raise SystemExit(f"Воркер не обработал задание {job_id} за 12 с.")


if __name__ == "__main__":
    main()
