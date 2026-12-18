from contextlib import closing
import os
import sqlite3


def connect():
    return sqlite3.connect(os.environ["COUNTER_DB"])


def setup():
    with closing(connect()) as connection, connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS counter (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                value INTEGER NOT NULL
            )
            """
        )
        connection.execute("INSERT OR IGNORE INTO counter (id, value) VALUES (1, 0)")


if __name__ == "__main__":
    setup()
    print("SQLite database is ready.")
