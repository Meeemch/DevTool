import json
import os
import re
from pathlib import Path


KEY = re.compile(r"[A-Za-z_][A-Za-z_0-9]*")
RESERVED = {"PATH", "PYTHONHOME", "PYTHONPATH", "PYTHONUNBUFFERED", "VIRTUAL_ENV"}


def valid_key(name):
    return isinstance(name, str) and KEY.fullmatch(name) is not None and name not in RESERVED


def decode_value(raw):
    value = raw.strip()
    if value.startswith('"'):
        value = json.loads(value)
    elif value.startswith("'"):
        if len(value) < 2 or not value.endswith("'") or "'" in value[1:-1]:
            raise ValueError
        value = value[1:-1]
    if "\0" in value:
        raise ValueError
    return value


def inspect_environment(path: Path | None, required: tuple[str, ...]):
    values = {}
    errors = []
    if path is not None:
        try:
            if not path.is_file():
                raise OSError
            lines = path.read_text(encoding="utf-8").split("\n")
        except (OSError, UnicodeError):
            errors.append("Файл из env.file недоступен или не записан в UTF-8.")
        else:
            for number, line in enumerate(lines, 1):
                if not line.strip() or line.lstrip().startswith("#"):
                    continue
                name, separator, value = line.partition("=")
                name = name.strip()
                if not separator or not valid_key(name) or name in values:
                    errors.append(f"Некорректная строка {number} файла из env.file.")
                    continue
                try:
                    value = decode_value(value)
                    value.encode("utf-8")
                except (ValueError, UnicodeError):
                    errors.append(f"Некорректное значение в строке {number} файла из env.file.")
                else:
                    values[name] = value

    missing = [key for key in required if not os.environ.get(key, values.get(key))]
    if missing:
        errors.append(f"Задайте обязательные переменные окружения — {', '.join(missing)}.")
    return {key: value for key, value in values.items() if key not in os.environ}, errors
