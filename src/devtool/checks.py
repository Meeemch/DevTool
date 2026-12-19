from dataclasses import dataclass, field
import errno
import os
from pathlib import Path
import socket

from .compose import ComposeError, inspect_compose
from .config import Service, load
from .dotenv import inspect_environment
from .environment import find_pythons, inspect_venv


@dataclass(frozen=True)
class Plan:
    root: Path
    version: str
    interpreters: tuple[Path, ...]
    requirements: Path
    reuse: bool
    setup: tuple[str, ...] | None
    start: tuple[str, ...]
    port: int | None
    health_path: str | None
    health_timeout: float
    services: tuple[Service, ...]
    app_env: dict[str, str] = field(repr=False)


def port_error(port: int | None) -> str | None:
    if port is None:
        return None
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("127.0.0.1", port))
            listener.listen(1)
    except OSError as error:
        if error.errno == errno.EADDRINUSE:
            return f"Порт {port} уже занят. Освободите его или измените порт проекта."
        return f"Не удалось проверить порт {port} — {error}."
    return None


def project_ports(config):
    if config.services:
        for service in config.services:
            if service.port is not None:
                yield f"[{service.name}] ", service.port
    elif config.port is not None:
        yield "", config.port


def inspect(root: Path) -> tuple[Plan | None, list[str], list[str]]:
    config, errors = load(root)
    if config is None:
        return None, [], errors
    messages = ["Конфигурация прочитана."]
    interpreters = ()
    reuse = False
    if config.version:
        interpreters, message = find_pythons(root, config.version)
        (messages if interpreters else errors).append(message)
        reuse, error = inspect_venv(root, config.version, interpreters)
        if error:
            errors.append(error)
        else:
            messages.append(".venv готова." if reuse else ".venv будет создана при запуске.")
    if config.requirements:
        try:
            if not config.requirements.is_file():
                raise OSError("ожидается обычный файл")
            with config.requirements.open("rb"):
                pass
            messages.append(f"Файл зависимостей доступен — {config.requirements.relative_to(root)}.")
        except OSError as error:
            errors.append(f"Файл зависимостей {config.requirements.name} недоступен — {error}.")
    for label, port in project_ports(config):
        error = port_error(port)
        (errors if error else messages).append(label + (error or f"Порт {port} свободен."))
    values, env_errors = inspect_environment(config.env_file, config.env_required)
    errors.extend(env_errors)
    if not env_errors and (config.env_file is not None or config.env_required):
        messages.append("Переменные окружения проверены.")
    if not errors:
        for service in config.services:
            if service.kind == "compose":
                try:
                    inspect_compose(root, service, {**os.environ, **values})
                except ComposeError as error:
                    errors.append(f"[{service.name}] Docker Compose: {error}")
    if errors:
        return None, messages, errors
    assert interpreters and config.version and config.requirements and (config.start or config.services)
    return Plan(root, config.version, interpreters, config.requirements, reuse,
                config.setup, config.start, config.port, config.health_path,
                config.health_timeout, config.services, values), messages, errors
