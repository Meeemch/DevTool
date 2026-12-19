import argparse
from pathlib import Path
import signal
import subprocess
import sys

from . import __version__
from .checks import inspect, port_error, project_ports
from .config import initialize, load
from .environment import app_env, find_pythons, inspect_venv, prepare
from .dotenv import inspect_environment
from .process import RunError, Runner, down, exclusive_run, logs, restart, run_log, signal_group, status


def verify(root):
    config, errors = load(root)
    if errors:
        raise RunError(" ".join(errors))
    if config.verify is None:
        raise RunError("Добавьте [verify] и команду command в devtool.toml.")
    if status() not in ("ready", "running", "degraded"):
        raise RunError("Сначала запустите проект и дождитесь готовности.")
    values, errors = inspect_environment(config.env_file, config.env_required)
    if errors:
        raise RunError(" ".join(errors))
    interpreters, _ = find_pythons(root, config.version)
    reuse, issue = inspect_venv(root, config.version, interpreters)
    if not reuse:
        raise RunError(issue or "Окружение .venv отсутствует. Сначала выполните devtool up.")
    env = app_env(root / ".venv")
    env.update(values)
    with subprocess.Popen(
        config.verify, cwd=root, env=env, stdin=subprocess.DEVNULL, process_group=0,
    ) as child:
        try:
            code = child.wait(timeout=config.verify_timeout)
        except subprocess.TimeoutExpired as error:
            signal_group(child, signal.SIGKILL)
            raise RunError(f"Проверка не завершилась за {config.verify_timeout:g} с.") from error
        except KeyboardInterrupt:
            signal_group(child, signal.SIGKILL)
            raise
    if code:
        raise RunError(f"Команда проверки завершилась с кодом {code}.")
    print("Проверка проекта прошла.")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="devtool", description="Подготовка и запуск Python-проектов")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("command", choices=("init", "up", "doctor", "down", "status", "logs", "verify", "restart"))
    parser.add_argument("service", nargs="?")
    parser.add_argument("--tail", type=int, help="Последние N строк журнала")
    args = parser.parse_args(argv)
    command = args.command
    if args.service and command not in ("status", "logs", "restart"):
        parser.error("Имя сервиса допустимо только для status, logs и restart.")
    if command == "restart" and not args.service:
        parser.error("Укажите имя сервиса для restart.")
    if args.tail is not None and (command != "logs" or args.tail < 0 or args.tail > sys.maxsize):
        parser.error("--tail принимает неотрицательное число строк для команды logs")

    try:
        if command == "down":
            print(down())
            return 0
        if command == "status":
            print(status(args.service))
            return 0
        if command == "logs":
            logs(args.tail, args.service)
            return 0

        if command == "restart":
            print(restart(args.service))
            return 0

        root = Path.cwd()
        if command == "verify":
            return verify(root)
        if command == "init":
            try:
                initialize(root)
            except FileExistsError as error:
                raise RunError("devtool.toml уже существует. Отредактируйте его или переместите перед повторным init.") from error
            print("Создан devtool.toml. Укажите Python, зависимости и команду запуска проекта.")
            return 0
        plan, messages, errors = inspect(root)
        for message in messages:
            print(message, flush=True)
        for error in errors:
            print(f"Ошибка — {error}", file=sys.stderr)
        if plan is None:
            return 1
        if command == "doctor":
            return 0

        with exclusive_run(), run_log() as log, Runner(root, log) as runner:
            try:
                reuse, venv_error = inspect_venv(root, plan.version, plan.interpreters)
                if venv_error:
                    raise RunError(venv_error)
                for label, port in project_ports(plan):
                    if error := port_error(port):
                        raise RunError(label + error)
                env = prepare(root, plan.interpreters[0], plan.requirements, reuse, runner.run)
                env.update(plan.app_env)
                if plan.setup:
                    runner.run("Подготовка проекта", plan.setup, env=env)
                if plan.services:
                    runner.stack(plan.services, env)
                else:
                    runner.app(plan, env)
            except (OSError, RunError) as error:
                try:
                    runner.report(f"Ошибка — {error}", error=True)
                except RunError as log_error:
                    print(f"Ошибка — {error}", file=sys.stderr)
                    if str(log_error) != str(error):
                        print(f"Ошибка — {log_error}", file=sys.stderr)
                return 1
        return 0
    except (OSError, RunError) as error:
        print(f"Ошибка — {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Команда прервана.", file=sys.stderr)
        return 1
