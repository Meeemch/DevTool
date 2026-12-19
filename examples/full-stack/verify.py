from http.client import HTTPConnection
import json
import uuid


def request(method, path, body=None):
    connection = HTTPConnection("127.0.0.1", 8087, timeout=3)
    try:
        connection.request(method, path, body, {"Content-Type": "application/json"})
        with connection.getresponse() as response:
            return response.status, response.read()
    finally:
        connection.close()


def main():
    status, page = request("GET", "/")
    if status != 200 or b"DevTool Notes" not in page:
        raise SystemExit("Фронтенд не отдал страницу заметок.")
    token = f"verify-{uuid.uuid4()}"
    status, body = request("POST", "/api/notes", json.dumps({"content": token}))
    if status != 201:
        raise SystemExit(f"Создание заметки через фронтенд вернуло HTTP {status}.")
    note = json.loads(body)["id"]
    status, body = request("GET", f"/api/notes/{note}")
    if status != 200 or json.loads(body).get("content") != token:
        raise SystemExit(f"Не удалось прочитать сохранённую заметку {note}.")
    print(f"Фронтенд → API → PostgreSQL: заметка {note} записана и прочитана.")


if __name__ == "__main__":
    main()
