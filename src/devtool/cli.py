import argparse
from pathlib import Path
import sys

from . import __version__
from .checks import inspect, port_error
from .config import initialize
from .environment import inspect_venv, prepare
from .process import RunError, Runner, down, exclusive_run, logs, run_log, status


def main(argv=None):
    parser = argparse.ArgumentParser(prog="devtool", description="Подготовка и запуск Python-проектов")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("command", choices=("init", "up", "doctor", "down", "status", "logs"))
    parser.add_argument("--tail", type=int, help="Последние N строк журнала")
    args = parser.parse_args(argv)
    command = args.command
    if args.tail is not None and (command != "logs" or args.tail < 0 or args.tail > sys.maxsize):
        parser.error("--tail принимает неотрицательное число строк для команды logs")

    try:
        if command == "down":
            print(down())
            return 0
        if command == "status":
            print(status())
            return 0
        if command == "logs":
            logs(args.tail)
            return 0

        root = Path.cwd()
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
                error = venv_error or port_error(plan.port)
                if error:
                    raise RunError(error)
                env = prepare(root, plan.interpreters[0], plan.requirements, reuse, runner.run)
                env.update(plan.app_env)
                if plan.setup:
                    runner.run("Подготовка проекта", plan.setup, env=env)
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
