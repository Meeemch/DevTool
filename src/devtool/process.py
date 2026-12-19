from collections import deque
from contextlib import ExitStack, contextmanager
import errno
import fcntl
import http.client
import os
from pathlib import Path
import select
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time


STATE = Path(".devtool")
LOCK = STATE / "run.lock"
CONTROL = STATE / "control.sock"
LOG = STATE / "run.log"
STATUS = b"status"
STOP = b"stop"
STOPPED = b"ok"
STOP_TIMEOUT = 10


class RunError(Exception):
    pass


def check_state():
    info = STATE.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_mode & 0o077):
        raise RunError("Каталог .devtool должен принадлежать текущему пользователю и иметь права 0700.")


def acquire(create=False):
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(LOCK, flags | (os.O_CREAT if create else 0), 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise RunError(".devtool/run.lock должен быть обычным файлом.")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except BaseException:
        os.close(fd)
        raise


@contextmanager
def exclusive_run():
    STATE.mkdir(mode=0o700, exist_ok=True)
    check_state()
    try:
        fd = acquire(create=True)
    except BlockingIOError as error:
        raise RunError("Проект уже запускается или работает.") from error
    try:
        if has_control_socket():
            CONTROL.unlink()
        yield
    finally:
        os.close(fd)


def has_control_socket():
    try:
        mode = CONTROL.lstat().st_mode
    except FileNotFoundError:
        return False
    if not stat.S_ISSOCK(mode):
        raise RunError(".devtool/control.sock должен быть Unix-сокетом.")
    return True


def control_request(request, timeout):
    try:
        check_state()
    except FileNotFoundError:
        return None
    # The private directory excludes other UIDs. Concurrent changes by the
    # owner are outside the trust model of the pathname-based Unix socket.
    if not has_control_socket():
        return None
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(timeout)
        try:
            connection.connect(os.fspath(CONTROL))
        except OSError as error:
            if error.errno in (errno.ENOENT, errno.ECONNREFUSED):
                return None
            raise
        connection.sendall(request)
        connection.shutdown(socket.SHUT_WR)
        with connection.makefile("rb") as response:
            return response.read(16)


def lock_held():
    try:
        check_state()
        fd = acquire()
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True
    os.close(fd)
    return False


def down():
    response = control_request(STOP, STOP_TIMEOUT + 3)
    if response == STOPPED:
        return "Приложение остановлено."
    if response is not None:
        raise RunError("Не получено подтверждение остановки. Проверьте терминал с devtool up.")
    if lock_held():
        raise RunError("Идёт подготовка или завершение. Повторите down или нажмите Ctrl+C в терминале с devtool up.")
    return "Приложение уже остановлено."


def status():
    response = control_request(STATUS, 2)
    if response in (b"starting", b"ready", b"running"):
        return response.decode("ascii")
    if response is not None:
        raise RunError("Не удалось получить состояние приложения.")
    return "preparing" if lock_held() else "stopped"


def logs(tail):
    try:
        check_state()
        fd = os.open(LOG, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError as error:
        raise RunError("Журнал ещё не создан. Сначала выполните devtool up.") from error
    with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise RunError(".devtool/run.log должен быть обычным файлом.")
        for line in source if tail is None else deque(source, maxlen=tail):
            sys.stdout.write(line)


@contextmanager
def run_log():
    with tempfile.NamedTemporaryFile(dir=STATE, mode="w+b", delete=False, buffering=0) as stream:
        temporary = Path(stream.name)
        try:
            os.replace(temporary, LOG)
            yield stream
        finally:
            temporary.unlink(missing_ok=True)


def poll_health(port, path, deadline, cancelled, ready):
    while not cancelled.is_set() and (remaining := deadline - time.monotonic()) > 0:
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=min(0.25, remaining))
        try:
            connection.request("GET", path)
            with connection.getresponse() as response:
                if 200 <= response.status < 300 and time.monotonic() < deadline:
                    ready.set()
                    return
        except (OSError, http.client.HTTPException):
            pass
        finally:
            connection.close()
        cancelled.wait(0.15)



def peek_exit(child):
    # Keep the group leader unreaped so its process-group ID cannot be reused.
    if child.returncode is not None:
        return child.returncode
    if sys.platform == "darwin" and not hasattr(os, "waitid"):
        from ._darwin import peek_exit as peek_darwin_exit

        return peek_darwin_exit(child.pid)
    state = os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    if state is None or not state.si_pid:
        return None
    return state.si_status if state.si_code == os.CLD_EXITED else -state.si_status


def signal_group(child, number):
    if child.returncode is None:
        try:
            os.killpg(child.pid, number)
        except ProcessLookupError:
            pass
        except PermissionError:
            # Darwin returns EPERM when the group contains only a zombie.
            if peek_exit(child) is None:
                raise

class Runner:
    def __init__(self, root, log):
        self.root = root
        self.log = log
        self.log_error = None
        self.interrupted = False

    def __enter__(self):
        self.previous_handlers = {
            number: signal.signal(number, self.request_stop)
            for number in (signal.SIGINT, signal.SIGTERM)
        }
        return self

    def __exit__(self, *_):
        for number, handler in self.previous_handlers.items():
            signal.signal(number, handler)

    def request_stop(self, *_):
        self.interrupted = True

    def report(self, message, *, error=False):
        self.output((message + "\n").encode("utf-8"), stream=sys.stderr if error else sys.stdout)

    def output(self, data, *, stream=None):
        pending = memoryview(data)
        try:
            while pending:
                written = self.log.write(pending)
                if not written:
                    raise OSError("запись не завершена")
                pending = pending[written:]
        except OSError as error:
            raise RunError(f"Запись в .devtool/run.log — {error}.") from error

        try:
            fd = (stream or sys.stdout).fileno()
            pending = memoryview(data)
            while pending:
                # Keep a slow downstream reader from blocking the journal and cleanup.
                _, writable, _ = select.select([], [fd], [], 0.1)
                if not writable:
                    break
                written = os.write(fd, pending[:512])
                pending = pending[written:]
        except (OSError, ValueError):
            pass

    def copy_output(self, source, done):
        with source:
            deadline = None
            while True:
                if done.is_set() and deadline is None:
                    deadline = time.monotonic() + 0.25
                if deadline is not None and time.monotonic() >= deadline:
                    return
                readable, _, _ = select.select([source], [], [], 0.1)
                if readable:
                    data = os.read(source.fileno(), 65536)
                    if not data:
                        return
                    try:
                        self.output(data)
                    except RunError as error:
                        self.log_error = error
                        return
                elif deadline is not None:
                    return

    @contextmanager
    def child(self, stage, command, env):
        if self.interrupted:
            raise RunError("Запуск прерван.")
        self.report(f"{stage}…")
        try:
            child = subprocess.Popen(
                command, cwd=self.root, env={**env, "PYTHONUNBUFFERED": "1"},
                process_group=0, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            )
        except OSError as error:
            raise RunError(f"{stage} — {error}. Проверьте команду и окружение.") from error

        done = threading.Event()
        reader = threading.Thread(target=self.copy_output, args=(child.stdout, done))
        reader.start()
        try:
            yield child
        finally:
            try:
                self.stop(child)
            finally:
                done.set()
                reader.join()
        self.check_log()

    def check_log(self):
        if self.log_error:
            raise self.log_error

    def stop(self, child):
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=STOP_TIMEOUT)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
                self.report("Приложение не завершилось за 10 секунд. Процесс завершён принудительно.")

    def check_exit(self, stage, code):
        if code:
            detail = f"код {code}" if code > 0 else f"сигнал {-code}"
            raise RunError(f"{stage} — {detail}. Проверьте вывод команды выше.")

    def run(self, stage, command, *, env):
        with self.child(stage, command, env) as child:
            while not self.interrupted:
                self.check_log()
                try:
                    self.check_exit(stage, child.wait(timeout=0.2))
                    return
                except subprocess.TimeoutExpired:
                    pass
            raise RunError(f"{stage} прервано.")

    def app(self, plan, env):
        stage = "Запуск приложения"
        with socket.socket(socket.AF_UNIX) as listener:
            # A relative path fits sockaddr_un even under deep project directories.
            listener.bind(os.fspath(CONTROL))
            cancelled = threading.Event()
            ready = threading.Event()
            try:
                with self.child(stage, plan.start, env) as child:
                    listener.listen()
                    listener.settimeout(0.1)
                    state = "running"
                    deadline = None
                    if plan.health_path:
                        state = "starting"
                        deadline = time.monotonic() + plan.health_timeout
                        threading.Thread(
                            target=poll_health,
                            args=(plan.port, plan.health_path, deadline, cancelled, ready),
                            daemon=True,
                        ).start()
                    while not self.interrupted:
                        self.check_log()
                        code = child.poll()
                        if code is not None:
                            self.check_exit(stage, code)
                            if state == "starting":
                                raise RunError("Приложение завершилось до подтверждения готовности.")
                            return
                        if state == "starting":
                            if ready.is_set():
                                state = "ready"
                                self.report("Приложение готово.")
                            elif time.monotonic() >= deadline:
                                raise RunError(
                                    f"Приложение не ответило HTTP 2xx на {plan.health_path} "
                                    f"за {plan.health_timeout:g} с. Проверьте вывод приложения."
                                )
                        try:
                            connection, _ = listener.accept()
                        except TimeoutError:
                            continue
                        with connection:
                            connection.settimeout(0.25)
                            try:
                                with connection.makefile("rb") as stream:
                                    request = stream.read(len(STATUS) + 1)
                            except OSError:
                                continue
                            if request == STOP:
                                self.stop(child)
                                listener.close()
                                CONTROL.unlink()
                                response = STOPPED
                            elif request == STATUS:
                                response = state.encode("ascii")
                            else:
                                continue
                            try:
                                connection.sendall(response)
                            except OSError:
                                pass
                            if response == STOPPED:
                                return
            finally:
                cancelled.set()
                CONTROL.unlink(missing_ok=True)

    def stack(self, services, env):
        children = []
        cancelled = threading.Event()
        requester = None
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(os.fspath(CONTROL))
            try:
                listener.listen()
                listener.settimeout(0.1)
                with ExitStack() as readers:
                    try:
                        remaining = iter(services)
                        pending = None
                        ready = threading.Event()
                        ready.set()
                        state = "starting"
                        while not self.interrupted:
                            self.check_log()
                            for service, child in children:
                                if (code := peek_exit(child)) is not None:
                                    raise RunError(f"[{service.name}] Сервис завершился с кодом {code}.")
                            if state == "starting" and ready.is_set():
                                if pending:
                                    self.report(f"[{pending.name}] Сервис готов.")
                                pending = next(remaining, None)
                                if pending is None:
                                    state = "ready"
                                    self.report("Все сервисы готовы.")
                                else:
                                    child = readers.enter_context(
                                        self.child(f"[{pending.name}] Запуск сервиса", pending.start, env)
                                    )
                                    children.append((pending, child))
                                    deadline = time.monotonic() + pending.health_timeout
                                    ready = threading.Event()
                                    if pending.port is None:
                                        ready.set()
                                    else:
                                        threading.Thread(
                                            target=poll_service,
                                            args=(pending, deadline, cancelled, ready),
                                            daemon=True,
                                        ).start()
                            elif state == "starting" and time.monotonic() >= deadline:
                                raise RunError(
                                    f"[{pending.name}] Сервис не готов за {pending.health_timeout:g} с. "
                                    "Проверьте devtool logs."
                                )

                            try:
                                connection, _ = listener.accept()
                            except TimeoutError:
                                continue
                            with connection:
                                connection.settimeout(0.25)
                                try:
                                    with connection.makefile("rb") as stream:
                                        request = stream.read(len(STATUS) + 1)
                                    if request == STOP:
                                        requester = socket.socket(fileno=os.dup(connection.fileno()))
                                        break
                                    if request == STATUS:
                                        connection.sendall(state.encode("ascii"))
                                except OSError:
                                    continue
                    finally:
                        cancelled.set()
                        listener.close()
                        CONTROL.unlink(missing_ok=True)
                        self.stop_stack(children)
                if requester is not None:
                    try:
                        requester.sendall(STOPPED)
                    except OSError:
                        pass
            finally:
                if requester is not None:
                    requester.close()
                CONTROL.unlink(missing_ok=True)

    def stop_stack(self, children):
        if not children:
            return
        ordered = list(reversed(children))
        deadline = time.monotonic() + STOP_TIMEOUT
        # Give foreground supervisors such as PostgreSQL time to stop their workers.
        for _, child in ordered:
            if peek_exit(child) is None:
                try:
                    os.kill(child.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
        remaining = ordered.copy()
        while remaining and time.monotonic() < deadline - 0.25:
            for entry in remaining[:]:
                _, child = entry
                if peek_exit(child) is not None:
                    signal_group(child, signal.SIGTERM)
                    remaining.remove(entry)
            if remaining:
                time.sleep(0.05)
        for _, child in remaining:
            signal_group(child, signal.SIGTERM)
        time.sleep(min(0.25, max(0, deadline - time.monotonic())))
        for _, child in ordered:
            signal_group(child, signal.SIGKILL)
        for _, child in ordered:
            child.wait()
        for service, _ in remaining:
            self.report(f"[{service.name}] Сервис завершён принудительно.")


def poll_service(service, deadline, cancelled, ready):
    if service.health_path:
        poll_health(service.port, service.health_path, deadline, cancelled, ready)
        return
    while not cancelled.is_set() and (remaining := deadline - time.monotonic()) > 0:
        try:
            with socket.create_connection(("127.0.0.1", service.port), timeout=min(0.25, remaining)):
                ready.set()
                return
        except OSError:
            cancelled.wait(0.15)
