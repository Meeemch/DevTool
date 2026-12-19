from collections import deque
from contextlib import ExitStack, contextmanager
import errno
import fcntl
import http.client
import os
from pathlib import Path
import re
import select
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time


from .compose import ComposeError, begin, finish


STATE = Path(".devtool")
LOCK = STATE / "run.lock"
CONTROL = STATE / "control.sock"
LOG = STATE / "run.log"
STATUS = b"status"
STOP = b"stop"
STOPPED = b"ok"
MAX_REQUEST = 96
MAX_RESPONSE = 1024
STOP_TIMEOUT = 10
COMPOSE_CLEANUP_TIMEOUT = 20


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
            return response.read(MAX_RESPONSE + 1)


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
    response = control_request(STOP, STOP_TIMEOUT + COMPOSE_CLEANUP_TIMEOUT + 3)
    if response == STOPPED:
        return "Приложение остановлено."
    if response is not None:
        raise RunError("Не получено подтверждение остановки. Проверьте терминал с devtool up.")
    if lock_held():
        raise RunError("Идёт подготовка или завершение. Повторите down или нажмите Ctrl+C в терминале с devtool up.")
    return "Приложение уже остановлено."


def service_name(name):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name):
        raise RunError("Недопустимое имя сервиса.")
    return name


def named_request(command, name, timeout):
    response = control_request(command + b" " + service_name(name).encode("ascii"), timeout)
    if response is None:
        raise RunError("Нет активного стека. Сначала выполните devtool up.")
    if not response or len(response) > MAX_RESPONSE:
        raise RunError("Стек не ответил на команду.")
    if response.startswith(b"error "):
        raise RunError(response[6:].decode("utf-8", errors="replace"))
    return response.decode("ascii")


def restart(name):
    if named_request(b"restart", name, STOP_TIMEOUT + 3) != "ok":
        raise RunError("Не удалось запросить перезапуск.")
    return f"[{name}] Перезапуск выполнен. Проверьте готовность через devtool status {name}."


def status(name=None):
    if name is not None:
        return named_request(STATUS, name, STOP_TIMEOUT + 3)
    response = control_request(STATUS, STOP_TIMEOUT + 3)
    if response in (b"starting", b"ready", b"running", b"degraded"):
        return response.decode("ascii")
    if response is not None:
        raise RunError("Не удалось получить состояние приложения.")
    return "preparing" if lock_held() else "stopped"


def logs(tail, name=None):
    path = LOG if name is None else STATE / f"service-{service_name(name)}.log"
    try:
        check_state()
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError as error:
        raise RunError("Журнал ещё не создан. Сначала выполните devtool up.") from error
    with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise RunError(f"{path} должен быть обычным файлом.")
        for line in source if tail is None else deque(source, maxlen=tail):
            sys.stdout.write(line)


@contextmanager
def run_log():
    with tempfile.NamedTemporaryFile(dir=STATE, mode="w+b", delete=False, buffering=0) as stream:
        temporary = Path(stream.name)
        try:
            for previous in STATE.glob("service-*.log"):
                if previous.is_file() or previous.is_symlink():
                    previous.unlink()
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

    def report(self, message, *, error=False, journal=None):
        self.output((message + "\n").encode("utf-8"), stream=sys.stderr if error else sys.stdout, journal=journal)

    def output(self, data, *, stream=None, journal=None):
        try:
            for destination in (self.log, journal) if journal else (self.log,):
                pending = memoryview(data)
                while pending:
                    written = destination.write(pending)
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

    def copy_output(self, source, done, journal):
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
                        self.output(data, journal=journal)
                    except RunError as error:
                        self.log_error = error
                        return
                elif deadline is not None:
                    return

    @contextmanager
    def child(self, stage, command, env, *, journal=None):
        if self.interrupted:
            raise RunError("Запуск прерван.")
        self.report(f"{stage}…", journal=journal)
        try:
            child = subprocess.Popen(
                command, cwd=self.root, env={**env, "PYTHONUNBUFFERED": "1"},
                process_group=0, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            )
        except OSError as error:
            raise RunError(f"{stage} — {error}. Проверьте команду и окружение.") from error

        done = threading.Event()
        reader = threading.Thread(target=self.copy_output, args=(child.stdout, done, journal))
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
                                    request = stream.read(MAX_REQUEST + 1)
                            except OSError:
                                continue
                            if request == STOP:
                                self.stop(child)
                                listener.close()
                                CONTROL.unlink()
                                response = STOPPED
                            elif request == STATUS:
                                response = state.encode("ascii")
                            elif request.startswith((b"status ", b"restart ")):
                                response = b"error Named services require [[services]]."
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
        active, checks, journals = {}, {}, {}
        states = {service.name: "pending" for service in services}
        by_name = {service.name: service for service in services}
        completed_startup = False
        startup_dependencies = {service.name: service.depends_on or () for service in services}
        if all(service.depends_on is None for service in services):
            # Preserve the startup order for configurations without explicit dependencies.
            for previous, service in zip(services, services[1:]):
                startup_dependencies[service.name] = (previous.name,)
        requester = None
        owned_compose = None

        def unmet(dependencies):
            return [name for name in dependencies if states[name] not in ("ready", "completed")]

        def record(service, message):
            self.report(f"[{service.name}] {message}", journal=journals[service])

        def launch(service, command):
            with ExitStack() as reader:
                child = reader.enter_context(
                    self.child(f"[{service.name}] Запуск", command, env, journal=journals[service])
                )
                active[service] = (child, reader.pop_all())
            states[service.name] = "starting"
            ready, cancelled = threading.Event(), threading.Event()
            deadline = time.monotonic() + service.health_timeout
            checks[service] = (ready, cancelled, deadline)
            if service.kind == "process":
                if service.port is None:
                    ready.set()
                else:
                    threading.Thread(
                        target=poll_service, args=(service, deadline, cancelled, ready), daemon=True,
                    ).start()

        def reap(service):
            child, reader = active[service]
            try:
                self.stop_stack([(service, child)])
            finally:
                active.pop(service)
                if check := checks.pop(service, None):
                    check[1].set()
                reader.close()

        def failed(service, message):
            if not completed_startup or (service.on_exit == "stop" and service not in restarting):
                raise RunError(f"[{service.name}] {message}")
            reap(service)
            states[service.name] = "failed"
            restarting.discard(service)
            record(service, message)

        def shutdown():
            for _, cancelled, _ in checks.values():
                cancelled.set()
            try:
                self.stop_stack([(service, item[0]) for service, item in active.items()])
            finally:
                try:
                    for _, reader in active.values():
                        reader.close()
                finally:
                    if owned_compose:
                        try:
                            output = finish(self.root, owned_compose, env)
                        except ComposeError as error:
                            raise RunError(f"[{owned_compose.name}] Не удалось остановить Compose: {error}") from error
                        if output:
                            record(owned_compose, output)

        restarting = set()
        with socket.socket(socket.AF_UNIX) as listener, ExitStack() as files:
            listener.bind(os.fspath(CONTROL))
            try:
                listener.listen()
                listener.settimeout(0.1)
                try:
                    for service in services:
                        path = STATE / f"service-{service.name}.log"
                        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                        journals[service] = files.enter_context(os.fdopen(fd, "ab", buffering=0))
                    while not self.interrupted:
                        self.check_log()
                        for service, (child, _) in list(active.items()):
                            code = peek_exit(child)
                            if code is None:
                                continue
                            if service.kind == "process" or code:
                                failed(service, f"Команда завершилась с кодом {code}.")
                            else:
                                reap(service)
                                states[service.name] = "completed" if service.kind == "task" else "ready"
                                record(service, "Задача выполнена." if service.kind == "task" else "Сервис готов.")

                        for service, (ready, cancelled, deadline) in list(checks.items()):
                            if ready.is_set():
                                states[service.name] = "ready"
                                checks.pop(service)
                                cancelled.set()
                                restarting.discard(service)
                                record(service, "Сервис готов.")
                            elif time.monotonic() >= deadline:
                                failed(service, f"Сервис не готов за {service.health_timeout:g} с. Проверьте devtool logs.")

                        if not completed_startup:
                            if not unmet(states):
                                completed_startup = True
                                self.report("Все сервисы готовы.")
                            else:
                                for service in services:
                                    if states[service.name] != "pending" or unmet(startup_dependencies[service.name]):
                                        continue
                                    command = service.start
                                    if service.kind == "compose":
                                        try:
                                            command = begin(self.root, service, env)
                                        except ComposeError as error:
                                            raise RunError(f"[{service.name}] Docker Compose: {error}") from error
                                        owned_compose = service
                                    launch(service, command)

                        try:
                            connection, _ = listener.accept()
                        except TimeoutError:
                            continue
                        with connection:
                            connection.settimeout(0.25)
                            try:
                                with connection.makefile("rb") as stream:
                                    request = stream.read(MAX_REQUEST + 1)
                            except OSError:
                                continue
                            if request == STOP:
                                requester = socket.socket(fileno=os.dup(connection.fileno()))
                                break
                            if request == STATUS:
                                state = "starting"
                                if completed_startup:
                                    state = "degraded" if {"failed", "starting"} & set(states.values()) else "ready"
                                response = state.encode("ascii")
                            else:
                                command, _, name = request.partition(b" ")
                                service = by_name.get(name.decode("ascii", errors="replace"))
                                if command not in (STATUS, b"restart") or service is None:
                                    response = "error Неизвестный сервис.".encode()
                                elif command == STATUS:
                                    response = states[service.name].encode("ascii")
                                elif not completed_startup or service.kind != "process":
                                    response = "error Перезапуск доступен для процессов после запуска стека.".encode()
                                elif missing := unmet(service.depends_on or ()):
                                    response = ("error Зависимости не готовы: " + ", ".join(missing)).encode()[:MAX_RESPONSE]
                                else:
                                    try:
                                        if service in active:
                                            reap(service)
                                        restarting.add(service)
                                        launch(service, service.start)
                                    except (OSError, RunError) as error:
                                        restarting.discard(service)
                                        states[service.name] = "failed"
                                        record(service, str(error))
                                        response = ("error " + str(error)).encode()[:MAX_RESPONSE]
                                    else:
                                        response = STOPPED
                            try:
                                connection.sendall(response)
                            except OSError:
                                pass
                finally:
                    listener.close()
                    CONTROL.unlink(missing_ok=True)
                    shutdown()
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
