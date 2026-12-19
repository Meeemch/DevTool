from hashlib import sha256
import math
import subprocess


class ComposeError(Exception):
    pass


def call(command, *, root, env, timeout=8):
    try:
        result = subprocess.run(
            command, cwd=root, env=env, capture_output=True, text=True,
            errors="replace", timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ComposeError(f"Не удалось выполнить Docker: {error}.") from error
    if result.returncode:
        detail = result.stderr.strip() or f"код {result.returncode}"
        raise ComposeError(detail)
    return result.stdout.strip()


def project_name(root):
    return "devtool-" + sha256(str(root.resolve()).encode()).hexdigest()[:20]


def prefix(root, service):
    return ["docker", "compose", "-p", project_name(root), "-f", str(service.compose_file)]


def inspect_compose(root, service, env):
    call(["docker", "compose", "version"], root=root, env=env)
    call(["docker", "info", "--format", "{{.ServerVersion}}"], root=root, env=env)
    names = call(prefix(root, service) + ["config", "--services"], root=root, env=env)
    missing = set(service.compose_services) - set(names.splitlines())
    if missing:
        raise ComposeError("Не найдены Compose-сервисы: " + ", ".join(sorted(missing)))


def begin(root, service, env):
    containers = call(
        ["docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={project_name(root)}"],
        root=root, env=env,
    )
    if containers:
        raise ComposeError("Контейнеры этого Compose-проекта уже существуют. Проверьте их перед запуском.")
    return prefix(root, service) + [
        "up", "-d", "--wait", "--wait-timeout", str(math.ceil(service.health_timeout)),
        *service.compose_services,
    ]


def finish(root, service, env):
    return call(prefix(root, service) + ["down", "--timeout", "5"], root=root, env=env, timeout=20)
