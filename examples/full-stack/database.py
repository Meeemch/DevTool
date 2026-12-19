import os
from pathlib import Path
import shutil
import subprocess


STATE = Path(".postgres").resolve()
DATA = STATE / "data"
SOCKETS = STATE / "socket"
PORT = 55432


def main():
    binaries = {name: shutil.which(name) for name in ("postgres", "initdb")}
    if None in binaries.values():
        raise SystemExit("Установите PostgreSQL и добавьте каталог его bin в PATH.")
    STATE.mkdir(mode=0o700, exist_ok=True)
    SOCKETS.mkdir(mode=0o700, exist_ok=True)
    if not (DATA / "PG_VERSION").exists():
        subprocess.run(
            [binaries["initdb"], "-D", DATA, "--username=devtool", "--locale=C",
             "--encoding=UTF8", "--auth-local=trust", "--auth-host=scram-sha-256"],
            check=True,
        )
    os.execv(binaries["postgres"], [
        binaries["postgres"], "-D", str(DATA), "-k", str(SOCKETS),
        "-h", "127.0.0.1", "-p", str(PORT), "-c", "unix_socket_permissions=0700",
    ])


if __name__ == "__main__":
    main()
