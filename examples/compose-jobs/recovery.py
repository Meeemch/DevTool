from pathlib import Path
import subprocess
import time
from uuid import uuid4

from storage import database, queue
from verify import request


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def devtool(*args):
    return subprocess.check_output(["devtool", *args], text=True, timeout=15).strip()


def identities():
    with database() as connection, queue() as redis:
        postgres = connection.execute("SELECT pg_postmaster_start_time()").fetchone()[0]
        redis_id = redis.info("server")["run_id"]
    return request("GET", "/healthz", 200)["instance"], postgres, redis_id


def wait_for(action, message):
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        if action():
            return
        time.sleep(0.2)
    raise SystemExit(message)


def main():
    before = identities()
    Path(".devtool/demo-crash-worker").touch()
    wait_for(lambda: devtool("status", "worker") == "failed", "Воркер не перешёл в failed.")
    require(devtool("status") == "degraded", "Стек не перешёл в degraded.")
    require(identities() == before, "API, PostgreSQL или Redis перезапустился во время сбоя.")
    require("Демонстрационный сбой" in devtool("logs", "worker"), "Сбой не найден в журнале воркера.")

    text = f"recovery-{uuid4().hex}"
    job_id = request("POST", "/jobs", 202, {"input": text})["id"]
    path = f"/jobs/{job_id}"
    require(request("GET", path, 200)["result"] is None, "Задание должно было остаться ожидающим.")
    with queue() as redis:
        require(job_id.encode() in redis.lrange("jobs", 0, -1), "Задание не найдено в Redis.")

    devtool("restart", "worker")
    wait_for(lambda: request("GET", path, 200)["result"] == text.upper(),
             "Воркер не обработал ожидавшее задание.")
    require(devtool("status", "worker") == "ready", "Воркер не готов после перезапуска.")
    require(devtool("status") == "ready", "Стек не восстановился.")
    require(identities() == before, "API, PostgreSQL или Redis перезапустился.")
    require(devtool("logs", "migrations").count("Миграция выполнена.") == 1,
            "Миграции должны выполняться один раз.")
    wait_for(lambda: job_id in devtool("logs", "worker"), "Задание не найдено в журнале воркера.")
    print(f"Задание {job_id}, ожидавшее в Redis, обработано после restart worker. Остальной стек не перезапускался.")


if __name__ == "__main__":
    main()
