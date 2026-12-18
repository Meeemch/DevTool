import filecmp
import json
import os
from pathlib import Path
import subprocess
import tempfile


PROBE = (
    "import json,sys; print(json.dumps(["
    "f'{sys.version_info.major}.{sys.version_info.minor}',sys._base_executable]))"
)


def probe(executable: Path):
    try:
        completed = subprocess.run(
            [executable, "-IS", "-c", PROBE], cwd=tempfile.gettempdir(),
            capture_output=True, text=True, check=True, timeout=3,
        )
        version, base = json.loads(completed.stdout)
        return version, Path(base)
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        return None


def find_pythons(root: Path, version: str) -> tuple[tuple[Path, ...], str]:
    found = set()
    checked = set()
    compatible = []
    directories = os.get_exec_path()
    for name in (f"python{version}", "python3", "python"):
        for directory in directories:
            executable = (Path(directory) / name).absolute()
            if executable in checked or not os.access(executable, os.X_OK) or not executable.is_file():
                continue
            checked.add(executable)
            try:
                if executable.is_relative_to(root) or executable.resolve().is_relative_to(root):
                    continue
            except (OSError, RuntimeError):
                continue
            info = probe(executable)
            if info is None:
                continue
            found.add(info[0])
            if info[0] == version:
                base = info[1]
                try:
                    if (not base.is_absolute() or base.is_relative_to(root)
                            or base.resolve().is_relative_to(root)
                            or not base.is_file() or not os.access(base, os.X_OK)):
                        continue
                except (OSError, RuntimeError):
                    continue
                if base not in compatible:
                    compatible.append(base)
    if compatible:
        return tuple(compatible), f"Python {version} — {compatible[0]}"
    seen = f" Найдены версии {', '.join(sorted(found))}." if found else ""
    return (), f"Проекту нужен Python {version}.{seen} Установите Python {version} и добавьте его в PATH."


def inspect_venv(root: Path, version: str, interpreters: tuple[Path, ...]) -> tuple[bool, str | None]:
    location = root / ".venv"
    if not location.exists() and not location.is_symlink():
        return False, None
    executable = location / "bin" / "python"
    config = location / "pyvenv.cfg"
    try:
        settings = dict(
            (key.strip(), value.strip())
            for key, separator, value in (
                line.partition("=") for line in config.read_text(encoding="utf-8").splitlines()
            )
            if separator
        ) if not location.is_symlink() and config.is_file() else {}
        expected_version = version.split(".")
        actual_version = settings.get("version", "").split(".")[:2]
        if (settings.get("home") and actual_version == expected_version
                and executable.is_file() and os.access(executable, os.X_OK)
                and any(executable.samefile(interpreter)
                        or filecmp.cmp(executable, interpreter, shallow=False)
                        for interpreter in interpreters)):
            site_packages = location / "lib" / f"python{version}" / "site-packages"
            if (site_packages / "pip" / "__main__.py").is_file():
                return True, None
    except (OSError, UnicodeError):
        pass
    return False, f".venv повреждена или несовместима с Python {version}. Переместите папку и повторите запуск."


def prepare(root, interpreter, requirements, reuse, run):
    location = root / ".venv"
    if not reuse:
        run("Создание .venv", [interpreter, "-I", "-m", "venv", location], env=app_env())
    else:
        print("Используем существующую .venv.", flush=True)
    env = app_env(location)
    pip = location / "bin" / "python"
    run("Установка зависимостей", [pip, "-m", "pip", "install", "-r", requirements], env=env)
    return env


def app_env(location=None):
    env = os.environ.copy()
    env.pop("PYTHONHOME", None)
    env.pop("PYTHONPATH", None)
    if location:
        env["VIRTUAL_ENV"] = str(location)
        env["PATH"] = os.pathsep.join((str(location / "bin"), env.get("PATH", os.defpath)))
    return env
