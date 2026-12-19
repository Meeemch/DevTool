from pathlib import Path

from storage import database, queue


def main():
    with queue() as redis:
        while True:
            marker = Path(".devtool/demo-crash-worker")
            try:
                marker.unlink()
            except FileNotFoundError:
                pass
            else:
                raise SystemExit("Демонстрационный сбой воркера.")
            entry = redis.blpop("jobs", timeout=1)
            if entry is None:
                continue
            _, payload = entry
            job_id = payload.decode("ascii")
            with database() as connection:
                connection.execute(
                    "UPDATE jobs SET result = upper(input) WHERE id = %s",
                    (job_id,),
                ).close()
            print(f"Задание {job_id} обработано.")


if __name__ == "__main__":
    main()
