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
class Service:
    name: str
    start: tuple[str, ...] | None
    port: int | None
    health_path: str | None
    health_timeout: float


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
    services: tuple[Service, ...]
    verify: tuple[str, ...] | None
    verify_timeout: float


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

    def command(name, required=False, *, table=None, label="app"):
        table = app if table is None else table
        if name not in table and not required:
            return None
        value = table.get(name)
        if (isinstance(value, list) and value
                and all(isinstance(arg, str) and "\x00" not in arg for arg in value)
                and value[0].strip()):
            return tuple(value)
        errors.append(f"{label}.{name} должен быть непустым массивом строк с командой.")
        return None

    def seconds(value, field):
        try:
            value = float(value) if type(value) in (int, float) else math.nan
        except OverflowError:
            value = math.nan
        if not math.isfinite(value) or value <= 0:
            errors.append(f"{field} должен быть положительным конечным числом секунд.")
        return value

    def readiness(table, label):
        port = table.get("port")
        if "port" in table and (type(port) is not int or not 1 <= port <= 65535):
            errors.append(f"{label}.port должен быть целым числом от 1 до 65535.")
            port = None

        health_path = table.get("health_path")
        timeout = table.get("health_timeout", 10.0)
        if "health_path" in table and (
            not isinstance(health_path, str) or not health_path.startswith("/")
            or health_path.startswith("//") or "#" in health_path
            or not all(33 <= ord(char) <= 126 for char in health_path)
        ):
            errors.append(f"{label}.health_path должен быть абсолютным HTTP-путём, например /healthz.")
            health_path = None
        if ("health_path" in table or "health_timeout" in table) and port is None:
            errors.append(f"Для проверки готовности укажите {label}.port.")
        if "health_timeout" in table and "health_path" not in table and label == "app":
            errors.append(f"Для {label}.health_timeout укажите {label}.health_path.")
        return port, health_path, seconds(timeout, f"{label}.health_timeout")

    python = section("python")
    stack = "services" in document
    app = {} if stack else section("app")
    if stack and "app" in document:
        errors.append("Выберите [app] или [[services]].")
    services = []
    if stack:
        raw = document["services"]
        if not isinstance(raw, list) or not raw:
            errors.append("Укажите хотя бы один [[services]].")
        else:
            names, ports = set(), set()
            for index, entry in enumerate(raw, 1):
                label = f"services[{index}]"
                if not isinstance(entry, dict):
                    errors.append(f"{label} должен быть таблицей.")
                    continue
                name = entry.get("name")
                if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", name) or name in names:
                    errors.append(f"{label}.name должен быть уникальным именем из букв, цифр, _ или -.")
                    name = label
                names.add(name)
                service_port, health, service_timeout = readiness(entry, label)
                if service_port in ports:
                    errors.append(f"{label}.port повторяет порт другого сервиса.")
                if service_port is not None:
                    ports.add(service_port)
                services.append(Service(name, command("start", True, table=entry, label=label),
                                        service_port, health, service_timeout))

    verify = None
    verify_timeout = 15.0
    if "verify" in document:
        verification = section("verify")
        verify = command("command", True, table=verification, label="verify")
        verify_timeout = seconds(verification.get("timeout", 15), "verify.timeout")

    version = python.get("version")
    if not isinstance(version, str) or not re.fullmatch(r"[1-9][0-9]*\.(0|[1-9][0-9]*)", version):
        errors.append('python.version должен иметь формат "3.15".')
        version = None

    requirements = project_path(root, python.get("requirements"))
    if requirements is None:
        errors.append("python.requirements должен указывать на файл внутри проекта.")

    port, health_path, timeout = readiness(app, "app")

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

    return Config(version, requirements, command("setup"), command("start", not stack),
                  port, health_path, timeout, env_file, env_required, tuple(services), verify, verify_timeout), errors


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
