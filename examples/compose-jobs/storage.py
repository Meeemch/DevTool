import psycopg
from redis import Redis


def database():
    return psycopg.connect(
        host="127.0.0.1", port=55433, user="devtool", password="local-demo",
        dbname="jobs", connect_timeout=3,
    )


def queue():
    return Redis(host="127.0.0.1", port=56379, socket_connect_timeout=3, socket_timeout=5)
