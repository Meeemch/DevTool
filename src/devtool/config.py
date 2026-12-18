from dataclasses import dataclass
import math
import os
from pathlib import Path
import re
import sys
import tempfile
import tomllib

from .dotenv import valid_key


@dataclass(frozen=True)
class Config:
    version: str | None
    requirements: Path | None
    setup: tuple[str, ...] | None
    start: tuple[str, ...] | None
    port: int | None
    health_path: str | None
    health_timeout: float
    env_file: Path | None
    env_required: tuple[str, ...]


def load(root: Path) -> tuple[Config | None, list[str]]:
    try:
        with (root / "devtool.toml").open("rb") as file:
            document = tomllib.load(file)
    except (OSError, ValueError) as error:
        return None, [f"devtool.toml — {error}"]

    errors = []

    def section(name):
        value = document.get(name)
        if isinstance(value, dict):
            return value
        errors.append(f"Укажите секцию [{name}] в devtool.toml.")
        return {}

    def command(name, required=False):
        if name not in app and not required:
            return None
        value = app.get(name)
        if (isinstance(value, list) and value
                and all(isinstance(arg, str) and "\x00" not in arg for arg in value)
                and value[0].strip()):
            return tuple(value)
        errors.append(f"app.{name} должен быть непустым массивом строк с командой.")
        return None

    python = section("python")
    app = section("app")
    version = python.get("version")
    if not isinstance(version, str) or not re.fullmatch(r"[1-9][0-9]*\.(0|[1-9][0-9]*)", version):
        errors.append('python.version должен иметь формат "3.15".')
        version = None

    requirements = project_path(root, python.get("requirements"))
    if requirements is None:
        errors.append("python.requirements должен указывать на файл внутри проекта.")

    port = app.get("port")
    if "port" in app and (type(port) is not int or not 1 <= port <= 65535):
        errors.append("app.port должен быть целым числом от 1 до 65535.")
        port = None

    health_path = app.get("health_path")
    timeout = app.get("health_timeout", 10.0)
    if "health_path" in app and (
        not isinstance(health_path, str) or not health_path.startswith("/")
        or health_path.startswith("//") or "#" in health_path
        or not all(33 <= ord(char) <= 126 for char in health_path)
    ):
        errors.append("app.health_path должен быть абсолютным HTTP-путём, например /healthz.")
        health_path = None
    if ("health_path" in app or "health_timeout" in app) and port is None:
        errors.append("Для проверки готовности укажите app.port.")
    if "health_timeout" in app and "health_path" not in app:
        errors.append("Для app.health_timeout укажите app.health_path.")
    try:
        timeout = float(timeout) if type(timeout) in (int, float) else math.nan
    except OverflowError:
        timeout = math.nan
    if not math.isfinite(timeout) or timeout <= 0:
        errors.append("app.health_timeout должен быть положительным конечным числом секунд.")

    env_file = None
    env_required = ()
    if "env" in document:
        env = section("env")
        if "file" in env:
            env_file = project_path(root, env["file"])
            if env_file is None:
                errors.append("env.file должен указывать на файл внутри проекта.")
        if "required" in env:
            names = env["required"]
            if (isinstance(names, list) and all(valid_key(name) for name in names)
                    and len(set(names)) == len(names)):
                env_required = tuple(names)
            else:
                errors.append("env.required должен быть массивом уникальных имён переменных окружения.")

    return Config(version, requirements, command("setup"), command("start", True),
                  port, health_path, timeout, env_file, env_required), errors


def project_path(root, name):
    if not isinstance(name, str) or not name.strip() or "\x00" in name or Path(name).is_absolute():
        return None
    try:
        candidate = (root / name).resolve()
    except (OSError, RuntimeError):
        return None
    return candidate if candidate.is_relative_to(root) else None


def initialize(root):
    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    template = (
        f'[python]\nversion = "{version}"\nrequirements = "requirements.txt"\n\n'
        '[app]\nstart = ["python", "main.py"]\n'
    )
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=root, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(template)
            stream.close()
            os.link(temporary, root / "devtool.toml")
        finally:
            temporary.unlink()
