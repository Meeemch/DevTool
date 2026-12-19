from contextlib import closing
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest


VERSION = f"{sys.version_info.major}.{sys.version_info.minor}"
SOURCE = Path(__file__).resolve().parents[1] / "src"


class CliTest(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "darwin", "requires macOS")
    def test_peek_exit_without_os_waitid_keeps_child_waitable(self):
        script = """
import os
import signal
import subprocess
import sys
import time
from devtool.process import peek_exit

if hasattr(os, "waitid"):
    del os.waitid

for status in (7, -signal.SIGTERM):
    with subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.buffer.read(); sys.exit(7)"],
        stdin=subprocess.PIPE,
    ) as child:
        assert peek_exit(child) is None
        if status < 0:
            child.terminate()
        child.stdin.close()
        deadline = time.monotonic() + 5
        while peek_exit(child) is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert peek_exit(child) == status
        assert peek_exit(child) == status
        assert child.wait(timeout=5) == status
"""
        result = subprocess.run(
            [sys.executable, "-c", script], cwd=self.root, env=self.env,
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.env = {**os.environ, "PYTHONPATH": str(SOURCE)}
        self.env["PATH"] = os.pathsep.join((str(Path(sys.executable).parent), os.defpath))
        self.env["PIP_NO_INDEX"] = "1"
        self.env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"

    def config(self, version=VERSION, port=None, setup="pass"):
        (self.root / "devtool.toml").write_text(
            f'[python]\nversion="{version}"\nrequirements="requirements.txt"\n'
            f'[app]\nsetup=["python", "-c", "{setup}"]\n'
            'start=["python", "app.py"]\n'
            + (f"port={port}\n" if port else ""),
            encoding="utf-8",
        )

    def command(self, *args):
        return [sys.executable, "-m", "devtool", *args]

    def cli(self, *args):
        return subprocess.run(self.command(*args), cwd=self.root, env=self.env,
                              capture_output=True, text=True, timeout=30)

    def start(self):
        output = tempfile.TemporaryFile(mode="w+t")
        self.addCleanup(output.close)
        proc = subprocess.Popen(self.command("up"), cwd=self.root, env=self.env,
                                stdout=output, stderr=subprocess.STDOUT)

        def cleanup():
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=15)

        self.addCleanup(cleanup)
        return proc, output

    def http_fixture(self, port):
        (self.root / "app.py").write_text(
            "from http.server import SimpleHTTPRequestHandler\n"
            "import socket\n"
            "from socketserver import TCPServer\n"
            "def forbid_reverse_lookup(*args):\n"
            "    raise AssertionError('HTTP fixture must not reverse-resolve the loopback address')\n"
            "socket.getfqdn = forbid_reverse_lookup\n"
            "class LoopbackServer(TCPServer):\n"
            "    allow_reuse_address = True\n"
            f"with LoopbackServer(('127.0.0.1', {port}), SimpleHTTPRequestHandler) as server:\n"
            "    print('app output', flush=True)\n"
            "    server.serve_forever()\n"
        )

    def wait_http(self, proc, output, port):
        deadline = time.monotonic() + 20
        last_result = "no request attempted"
        while time.monotonic() < deadline and proc.poll() is None:
            try:
                with closing(HTTPConnection("127.0.0.1", port, timeout=0.3)) as connection:
                    connection.request("GET", "/")
                    with connection.getresponse() as response:
                        if 200 <= response.status < 300:
                            return response.read()
                        last_result = f"HTTP {response.status} {response.reason}"
            except (OSError, HTTPException) as error:
                last_result = f"{type(error).__name__}: {error}"
            time.sleep(0.05)
        output.seek(0)
        self.fail(
            f"Loopback HTTP failed on port {port}; devtool exit: {proc.poll()}; "
            f"last result: {last_result}\n{output.read()}"
        )

    def test_doctor_aggregates_errors_without_changes(self):
        self.config(version="99.7")
        result = self.cli("doctor")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Python 99.7", result.stderr)
        self.assertIn("requirements.txt", result.stderr)
        self.assertEqual({f.name for f in self.root.iterdir()}, {"devtool.toml"})

    def test_doctor_does_not_execute_project_interpreters(self):
        self.config()
        (self.root / "requirements.txt").touch()
        venv = self.root / ".venv"
        executable = venv / "bin" / "python"
        executable.parent.mkdir(parents=True)
        (venv / "pyvenv.cfg").write_text(f"home = /usr/bin\nversion = {VERSION}.0\n")
        marker = self.root / "executed"
        script = f'#!/bin/sh\ntouch "{marker}"\n'
        executable.write_text(script)
        executable.chmod(0o755)
        path_python = self.root / f"python{VERSION}"
        path_python.write_text(script)
        path_python.chmod(0o755)
        self.env["PATH"] = os.pathsep.join((str(self.root), self.env["PATH"]))
        result = self.cli("doctor")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(".venv повреждена", result.stderr)
        self.assertFalse(marker.exists())

    def test_doctor_resolves_interpreter_behind_path_shim(self):
        self.config()
        (self.root / "requirements.txt").touch()
        with tempfile.TemporaryDirectory() as directory:
            shim = Path(directory) / f"python{VERSION}"
            shim.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
            shim.chmod(0o755)
            self.env["PATH"] = directory
            first = self.cli("doctor")
            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertNotIn(str(shim), first.stdout)
            subprocess.run([sys.executable, "-m", "venv", self.root / ".venv"], check=True)
            second = self.cli("doctor")
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertIn(".venv готова", second.stdout)

    def test_doctor_reuses_venv_from_second_path_interpreter(self):
        self.config()
        (self.root / "requirements.txt").touch()
        subprocess.run([sys.executable, "-m", "venv", self.root / ".venv"], check=True)
        with tempfile.TemporaryDirectory() as directory:
            first = Path(directory) / f"python{VERSION}"
            report = shlex.quote(json.dumps([VERSION, str(first)]))
            first.write_text(f"#!/bin/sh\nprintf '%s\\n' {report}\n")
            first.chmod(0o755)
            self.env["PATH"] = os.pathsep.join((directory, self.env["PATH"]))
            result = self.cli("doctor")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(str(first), result.stdout)
        self.assertIn(".venv готова", result.stdout)

    def test_version_and_init(self):
        from_version = self.cli("--version")
        self.assertEqual(from_version.returncode, 0, from_version.stderr)
        self.assertRegex(from_version.stdout, r"^devtool [0-9]+\.[0-9]+\.[0-9]+\n$")
        result = self.cli("init")
        self.assertEqual(result.returncode, 0, result.stderr)
        config = self.root / "devtool.toml"
        original = config.read_bytes()
        self.assertIn(b'["python", "main.py"]', original)
        (self.root / "requirements.txt").touch()
        self.assertEqual(self.cli("doctor").returncode, 0)
        self.assertEqual(self.cli("init").returncode, 1)
        self.assertEqual(config.read_bytes(), original)
        config.unlink()
        target = self.root / "missing-target"
        config.symlink_to(target)
        self.assertEqual(self.cli("init").returncode, 1)
        self.assertFalse(target.exists())

    def test_doctor_rejects_env_errors_without_exposing_values(self):
        self.config()
        (self.root / "requirements.txt").touch()
        config = self.root / "devtool.toml"
        with config.open("a") as stream:
            stream.write('[env]\nfile=".env"\nrequired=["MISSING_DEVTOOL_TEST"]\n')
        env_file = self.root / ".env"
        env_file.write_text('SECRET="do-not-print\nSECRET=hide-this-too\nSECRET=duplicate-secret\n')
        result = self.cli("doctor")
        self.assertEqual(result.returncode, 1)
        self.assertIn("MISSING_DEVTOOL_TEST", result.stderr)
        self.assertIn("строке 1", result.stderr)
        for value in ("do-not-print", "hide-this-too", "duplicate-secret"):
            self.assertNotIn(value, result.stdout + result.stderr)
        self.assertEqual(self.cli("up").returncode, 1)
        self.assertFalse((self.root / ".venv").exists())

    def test_dotenv_cannot_replace_virtual_environment_path(self):
        self.config()
        (self.root / "requirements.txt").touch()
        with (self.root / "devtool.toml").open("a") as stream:
            stream.write('[env]\nfile=".env"\n')
        (self.root / ".env").write_text("PATH=/unexpected-python-location\n")
        self.env.pop("PATH")
        result = self.cli("doctor")
        self.assertEqual(result.returncode, 1)
        self.assertIn("строка 1", result.stderr)
        self.assertNotIn("/unexpected-python-location", result.stdout + result.stderr)
        self.assertFalse((self.root / ".venv").exists())

    def test_dotenv_values_reach_setup_and_app_with_parent_priority(self):
        self.config(setup="import os; assert os.environ['DEVTOOL_FROM_FILE'] == 'from file'")
        with (self.root / "devtool.toml").open("a") as stream:
            stream.write('[env]\nfile=".env"\nrequired=["DEVTOOL_FROM_FILE", "DEVTOOL_OVERLAY"]\n')
        (self.root / "requirements.txt").touch()
        (self.root / ".env").write_text(
            '# comment\nDEVTOOL_FROM_FILE = "from file"\nDEVTOOL_OVERLAY=shadowed\n'
            "DEVTOOL_LITERAL='x=# y'\n"
        )
        (self.root / "app.py").write_text(
            "import os\n"
            "assert os.environ['DEVTOOL_FROM_FILE'] == 'from file'\n"
            "assert os.environ['DEVTOOL_OVERLAY'] == 'from parent'\n"
            "assert os.environ['DEVTOOL_LITERAL'] == 'x=# y'\n"
        )
        self.env["DEVTOOL_OVERLAY"] = "from parent"
        check = self.cli("doctor")
        self.assertEqual(check.returncode, 0, check.stderr)
        result = self.cli("up")
        self.assertEqual(result.returncode, 0, result.stderr)
        contents = self.cli("logs").stdout
        self.assertNotIn("from file", contents)
        self.assertNotIn("from parent", contents)

    def test_bad_arguments(self):
        self.assertEqual(self.cli("invalid").returncode, 2)

    def test_setup_failure_releases_lock(self):
        self.config(setup="raise SystemExit(17)")
        (self.root / "requirements.txt").touch()
        (self.root / "app.py").write_text("from pathlib import Path; Path('started').touch()")
        result = self.cli("up")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("код 17", result.stderr)
        self.assertFalse((self.root / "started").exists())
        self.config()
        self.assertEqual(self.cli("up").returncode, 0)

    def test_down_rejects_symlink_to_another_project(self):
        state = self.root / ".devtool"
        state.mkdir(mode=0o700)
        with tempfile.TemporaryDirectory(dir="/tmp") as other:
            target = Path(other) / "control.sock"
            with socket.socket(socket.AF_UNIX) as unrelated:
                unrelated.bind(str(target))
                unrelated.listen()
                link = state / "control.sock"
                link.symlink_to(target)
                result = self.cli("down")
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("должен быть Unix-сокетом", result.stderr)
                unrelated.setblocking(False)
                with self.assertRaises(BlockingIOError):
                    unrelated.accept()
                self.assertTrue(link.is_symlink())

    def test_stale_socket_and_parallel_preparation(self):
        self.config(setup="import time; print('preparing', flush=True); time.sleep(60)")
        (self.root / "requirements.txt").touch()
        state = self.root / ".devtool"
        state.mkdir(mode=0o700)
        control = state / "control.sock"
        with socket.socket(socket.AF_UNIX) as stale:
            previous = Path.cwd()
            try:
                os.chdir(self.root)
                stale.bind(".devtool/control.sock")
            finally:
                os.chdir(previous)
        self.assertEqual(self.cli("down").returncode, 0)
        process, output = self.start()
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and process.poll() is None:
            if b"preparing" in os.pread(output.fileno(), 65536, 0):
                break
            time.sleep(0.05)
        else:
            output.seek(0)
            self.fail(output.read())
        self.assertFalse(control.exists())
        self.assertEqual(self.cli("up").returncode, 1)
        preparing = self.cli("down")
        self.assertEqual(preparing.returncode, 1)
        self.assertIn("подготовка", preparing.stderr)
        process.send_signal(signal.SIGINT)
        self.assertEqual(process.wait(timeout=12), 1)
        self.assertEqual(self.cli("down").returncode, 0)

    def wait_status(self, state, proc, output):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and proc.poll() is None:
            if self.cli("status").stdout.strip() == state:
                return
            time.sleep(0.1)
        output.seek(0)
        self.fail(output.read())

    def health_config(self, port, timeout=10):
        self.config(port=port)
        with (self.root / "devtool.toml").open("a") as config:
            config.write(f'health_path="/healthz"\nhealth_timeout={timeout}\n')

    def test_up_releases_lock_when_descendant_keeps_output_open(self):
        self.config()
        (self.root / "requirements.txt").touch()
        (self.root / "writer.py").write_text(
            "import os, time\n"
            "end = time.monotonic() + 6\n"
            "while time.monotonic() < end:\n"
            "    os.write(1, b'x' * 4096)\n"
            "    time.sleep(0.01)\n"
        )
        (self.root / "app.py").write_text(
            "from pathlib import Path\n"
            "import subprocess, sys, time\n"
            "subprocess.Popen([sys.executable, 'writer.py'])\n"
            "end = time.monotonic() + 6\n"
            "while not Path('release').exists() and time.monotonic() < end:\n"
            "    time.sleep(0.01)\n"
        )
        proc, output = self.start()
        self.wait_status("running", proc, output)
        (self.root / "release").touch()
        self.assertEqual(proc.wait(timeout=3), 0)
        self.assertEqual(self.cli("status").stdout.strip(), "stopped")

    def test_log_write_error_stops_child(self):
        script = """
import errno
from pathlib import Path
import sys
from devtool.process import RunError, Runner

class FailingLog:
    writes = 0

    def write(self, data):
        self.writes += 1
        if self.writes > 1:
            raise OSError(errno.ENOSPC, "test disk full")
        return len(data)

with Runner(Path.cwd(), FailingLog()) as runner:
    try:
        runner.run("test", [sys.executable, "-c",
                            "import time; print('child', flush=True); time.sleep(15)"], env={})
    except RunError as error:
        print(error)
    else:
        raise SystemExit(1)
"""
        result = subprocess.run([sys.executable, "-c", script], cwd=self.root, env=self.env,
                                capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("test disk full", result.stdout)

    def test_health_config_validation(self):
        self.config()
        with (self.root / "devtool.toml").open("a") as config:
            config.write('health_path="https://example.test"\nhealth_timeout=nan\n')
        result = self.cli("doctor")
        self.assertEqual(result.returncode, 1)
        for field in ("health_path", "health_timeout", "app.port"):
            self.assertIn(field, result.stderr)

    def test_health_status_and_logs(self):
        self.assertEqual(self.cli("status").stdout.strip(), "stopped")
        self.assertEqual(self.cli("logs").returncode, 1)
        with socket.socket() as holder:
            holder.bind(("127.0.0.1", 0))
            port = holder.getsockname()[1]
        self.health_config(port)
        (self.root / "requirements.txt").touch()
        self.http_fixture(port)
        proc, output = self.start()
        self.wait_status("starting", proc, output)
        (self.root / "healthz").write_text("ok")
        self.wait_status("ready", proc, output)
        (self.root / "devtool.toml").write_text("invalid")
        self.assertEqual(self.cli("status").stdout.strip(), "ready")
        self.assertIn("app output", self.cli("logs").stdout)
        self.assertIn("Приложение готово.", self.cli("logs", "--tail", "1").stdout)
        self.assertEqual(self.cli("down").returncode, 0)
        self.assertEqual(proc.wait(timeout=5), 0)
        self.assertEqual(self.cli("status").stdout.strip(), "stopped")

        (self.root / "healthz").unlink()
        self.health_config(port, timeout=0.6)
        result = self.cli("up")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("не ответило HTTP 2xx", result.stderr)
        self.assertIn("не ответило HTTP 2xx", self.cli("logs").stdout)
        self.assertEqual(self.cli("status").stdout.strip(), "stopped")

        self.health_config(port)
        proc, output = self.start()
        self.wait_status("starting", proc, output)
        self.assertEqual(self.cli("down").returncode, 0)
        self.assertEqual(proc.wait(timeout=5), 0)

    def stack_config(self, second_start, verification):
        (self.root / "requirements.txt").touch()
        (self.root / "devtool.toml").write_text(
            f'[python]\nversion="{VERSION}"\nrequirements="requirements.txt"\n'
            '[[services]]\nname="first"\nstart=["python", "first.py"]\n'
            '[[services]]\nname="second"\n'
            f'start={json.dumps(second_start)}\n'
            f'[verify]\ncommand={json.dumps(verification)}\ntimeout=2\n'
        )
        (self.root / "first.py").write_text(
            "from pathlib import Path\nimport signal, time\n"
            "def stop(*args):\n"
            "    Path('first.stopped').touch()\n"
            "    raise SystemExit(0)\n"
            "signal.signal(signal.SIGTERM, stop)\n"
            "Path('first.running').touch()\n"
            "while True: time.sleep(0.1)\n"
        )

    def test_stack_verify_and_stop(self):
        self.stack_config(["python", "-c", "import time; time.sleep(60)"],
                          ["python", "-c", "from pathlib import Path; assert Path('first.running').exists()"])
        self.assertEqual(self.cli("verify").returncode, 1)
        proc, output = self.start()
        self.wait_status("ready", proc, output)
        deadline = time.monotonic() + 2
        while not (self.root / "first.running").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        verified = self.cli("verify")
        self.assertEqual(verified.returncode, 0, verified.stderr)
        (self.root / ".venv").rename(self.root / "hidden-venv")
        missing = self.cli("verify")
        self.assertEqual(missing.returncode, 1, missing.stderr)
        self.assertIn(".venv", missing.stderr)
        stopped = self.cli("down")
        self.assertEqual(stopped.returncode, 0, stopped.stderr)
        self.assertEqual(proc.wait(timeout=5), 0)
        self.assertTrue((self.root / "first.stopped").exists())
        self.assertEqual(self.cli("status").stdout.strip(), "stopped")

    def test_isolated_service_can_restart_without_stopping_other_services(self):
        self.stack_config(["python", "worker.py"], ["python", "-c", "pass"])
        config = self.root / "devtool.toml"
        config.write_text(
            config.read_text().replace('name="first"\n', 'name="first"\ndepends_on=["second"]\n')
            .replace('name="second"\n', 'name="second"\non_exit="isolate"\n')
        )
        (self.root / "worker.py").write_text(
            "from pathlib import Path\nimport time\n"
            "print('worker launch', flush=True)\n"
            "while not Path('crash').exists(): time.sleep(0.01)\n"
            "Path('crash').unlink()\n"
            "print('worker failure', flush=True)\n"
            "raise SystemExit(17)\n"
        )
        proc, output = self.start()
        self.wait_status("ready", proc, output)
        (self.root / "crash").touch()
        self.wait_status("degraded", proc, output)
        self.assertEqual(self.cli("status", "second").stdout.strip(), "failed")
        self.assertEqual(self.cli("status", "first").stdout.strip(), "ready")
        self.assertFalse((self.root / "first.stopped").exists())
        self.assertIn("worker failure", self.cli("logs", "second").stdout)
        self.assertNotIn("worker failure", self.cli("logs", "first").stdout)
        self.assertEqual(self.cli("verify").returncode, 0)
        self.assertEqual(self.cli("restart", "unknown").returncode, 1)
        blocked = self.cli("restart", "first")
        self.assertEqual(blocked.returncode, 1, blocked.stderr)
        self.assertIn("Зависимости не готовы: second", blocked.stderr)
        self.assertFalse((self.root / "first.stopped").exists())
        restarted = self.cli("restart", "second")
        self.assertEqual(restarted.returncode, 0, restarted.stderr)
        self.wait_status("ready", proc, output)
        self.assertEqual(self.cli("status", "second").stdout.strip(), "ready")
        self.assertFalse((self.root / "first.stopped").exists())
        self.assertEqual(self.cli("down").returncode, 0)
        self.assertEqual(proc.wait(timeout=5), 0)
        self.assertEqual(self.cli("logs", "second").stdout.count("worker launch"), 2)

    def test_stack_stops_descendant_after_leader_exits(self):
        with socket.socket() as holder:
            holder.bind(("127.0.0.1", 0))
            port = holder.getsockname()[1]
        self.http_fixture(port)
        self.stack_config(["python", "wrapper.py"], ["python", "-c", "pass"])
        (self.root / "wrapper.py").write_text(
            "from pathlib import Path\nimport subprocess, sys, time\n"
            "subprocess.Popen([sys.executable, 'app.py'])\n"
            "while not Path('exit-wrapper').exists(): time.sleep(0.02)\n"
        )
        (self.root / "index.html").write_text("descendant")
        proc, output = self.start()
        self.assertEqual(self.wait_http(proc, output, port), b"descendant")
        (self.root / "exit-wrapper").touch()
        self.assertEqual(proc.wait(timeout=8), 1)
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=1).close()

    def test_stack_rolls_back_after_child_exit(self):
        self.stack_config(["python", "-c", "import time; time.sleep(0.3); raise SystemExit(7)"],
                          ["python", "-c", "pass"])
        result = self.cli("up")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("[second]", result.stderr)
        self.assertIn("7", result.stderr)
        self.assertTrue((self.root / "first.stopped").exists())
        self.assertEqual(self.cli("status").stdout.strip(), "stopped")

    def dependency_config(self, *services):
        (self.root / "requirements.txt").touch()
        (self.root / "devtool.toml").write_text(
            f'[python]\nversion="{VERSION}"\nrequirements="requirements.txt"\n'
            + "".join(services)
        )

    def dependency_service(self, name, script, dependencies=None, kind="task"):
        return (
            f'[[services]]\nname="{name}"\nkind="{kind}"\n'
            f'start={json.dumps(["python", "-c", script])}\n'
            + (f"depends_on={json.dumps(dependencies)}\n" if dependencies is not None else "")
        )

    def test_dependencies_start_independent_tasks_in_parallel(self):
        def rendezvous(name, peer):
            return (
                "from pathlib import Path\nimport time\n"
                f"Path('{name}.started').touch()\n"
                "deadline = time.monotonic() + 5\n"
                f"while not Path('{peer}.started').exists():\n"
                "    assert time.monotonic() < deadline\n    time.sleep(0.02)\n"
                f"Path('{name}.done').touch()\n"
            )

        self.dependency_config(
            self.dependency_service("dependent",
                                    "from pathlib import Path; assert Path('joined').exists(); Path('final').touch()",
                                    ["join"]),
            self.dependency_service("join",
                                    "from pathlib import Path; assert all(Path(s).exists() for s in ('left.done', 'right.done')); Path('joined').touch()",
                                    ["right", "left"]),
            self.dependency_service("left", rendezvous("left", "right"), []),
            self.dependency_service("right", rendezvous("right", "left")),
            self.dependency_service("unrelated", """
from pathlib import Path
import time
deadline = time.monotonic() + 5
while not Path('final').exists():
    assert time.monotonic() < deadline
    time.sleep(0.02)
"""),
        )
        proc, output = self.start()
        self.wait_status("ready", proc, output)
        self.assertTrue((self.root / "final").exists())
        self.assertEqual(self.cli("down").returncode, 0)
        self.assertEqual(proc.wait(timeout=5), 0)

    def test_dependencies_block_descendants_on_task_failure(self):
        self.dependency_config(
            self.dependency_service("leaf", "from pathlib import Path; Path('leaf.started').touch()", ["child"]),
            self.dependency_service("child", "from pathlib import Path; Path('child.started').touch()", ["broken"]),
            self.dependency_service("broken", """
from pathlib import Path
import time
deadline = time.monotonic() + 5
while not Path('independent.started').exists():
    assert time.monotonic() < deadline
    time.sleep(0.02)
raise SystemExit(7)
""", []),
            self.dependency_service("independent", """
from pathlib import Path
import signal
import time
def stop(*args):
    Path('independent.stopped').touch()
    raise SystemExit(0)
signal.signal(signal.SIGTERM, stop)
Path('independent.started').touch()
while True:
    time.sleep(0.1)
""", kind="process"),
        )
        result = self.cli("up")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("[broken]", result.stderr)
        self.assertIn("7", result.stderr)
        self.assertFalse((self.root / "child.started").exists())
        self.assertFalse((self.root / "leaf.started").exists())
        self.assertTrue((self.root / "independent.stopped").exists())
        self.assertEqual(self.cli("status").stdout.strip(), "stopped")

    def test_dependencies_reject_invalid_graph(self):
        for dependencies, predecessor, expected in (
            (["absent"], [], "неизвестная зависимость"),
            (["second"], ["first"], "Цикл"),
            (["first"], [], "зависеть от себя"),
            (["second", "second"], [], "повторяющиеся имена"),
            ("second", [], "массивом имён"),
        ):
            with self.subTest(dependencies=dependencies, predecessor=predecessor):
                self.dependency_config(
                    self.dependency_service("first", "pass", dependencies),
                    self.dependency_service("second", "pass", predecessor),
                )
                result = self.cli("doctor")
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(expected, result.stderr)

    def compose_fixture(self, task, timeout=5):
        (self.root / "requirements.txt").touch()
        (self.root / "compose.yaml").write_text("services: {}")
        (self.root / "devtool.toml").write_text(
            f'[python]\nversion="{VERSION}"\nrequirements="requirements.txt"\n'
            '[[services]]\nname="storage"\nkind="compose"\nfile="compose.yaml"\n'
            'services=["db", "redis"]\ntimeout=5\n'
            '[[services]]\nname="migration"\nkind="task"\n'
            f'timeout={timeout}\nstart={json.dumps(["python", "-c", task])}\n'
        )
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        docker = bin_dir / "docker"
        docker.write_text(f"#!{sys.executable}\n" + """
import json
from pathlib import Path
import sys
args = sys.argv[1:]
with open('docker.log', 'a') as log:
    print(json.dumps(args), file=log)
if args[0] == 'ps' and Path('existing').exists():
    print('existing-container')
if 'config' in args:
    print("db", "redis", sep=chr(10))
if 'up' in args:
    Path('compose.started').touch()
    if Path('compose.fail').exists():
        sys.exit(3)
if 'down' in args:
    Path('compose.started').unlink()
""")
        docker.chmod(0o755)
        self.env["PATH"] = os.pathsep.join((str(bin_dir), self.env["PATH"]))

    def compose_operations(self):
        path = self.root / "docker.log"
        return [json.loads(line) for line in path.read_text().splitlines()]

    def test_compose_started_before_task_and_stopped_without_volumes(self):
        self.compose_fixture(
            "from pathlib import Path; assert Path('compose.started').exists(); Path('migrated').touch()"
        )
        proc, output = self.start()
        self.wait_status("ready", proc, output)
        self.assertTrue((self.root / "migrated").exists())
        stopped = self.cli("down")
        self.assertEqual(stopped.returncode, 0, stopped.stderr)
        self.assertEqual(proc.wait(timeout=5), 0)
        commands = self.compose_operations()
        startup = next(command for command in commands if "up" in command)
        shutdown = [command for command in commands if "down" in command]
        self.assertIn("--wait", startup)
        self.assertEqual(len(shutdown), 1)
        self.assertEqual(startup[:5], shutdown[0][:5])
        self.assertNotIn("-v", shutdown[0])
        self.assertNotIn("--volumes", shutdown[0])
        self.assertFalse((self.root / "compose.started").exists())

    def test_failing_task_rolls_back_compose(self):
        self.compose_fixture("raise SystemExit(7)")
        result = self.cli("up")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("[migration]", result.stderr)
        self.assertIn("7", result.stderr)
        self.assertFalse((self.root / "compose.started").exists())
        self.assertEqual(self.cli("status").stdout.strip(), "stopped")
        self.assertEqual(sum("down" in command for command in self.compose_operations()), 1)

    def test_timed_out_task_rolls_back_compose(self):
        self.compose_fixture("import time; time.sleep(60)", timeout=0.3)
        result = self.cli("up")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("[migration]", result.stderr)
        self.assertFalse((self.root / "compose.started").exists())
        self.assertEqual(sum("down" in command for command in self.compose_operations()), 1)

    def test_existing_compose_is_not_stopped(self):
        self.compose_fixture("raise SystemExit(7)")
        (self.root / "existing").touch()
        result = self.cli("up")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("уже существуют", result.stderr)
        self.assertFalse(any("up" in command or "down" in command for command in self.compose_operations()))

    def test_partially_failed_compose_is_rolled_back(self):
        self.compose_fixture("raise SystemExit(7)")
        (self.root / "compose.fail").touch()
        result = self.cli("up")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("[storage]", result.stderr)
        self.assertFalse((self.root / "compose.started").exists())
        self.assertEqual(sum("down" in command for command in self.compose_operations()), 1)

    def test_http_lifecycle(self):
        with socket.socket() as holder:
            holder.bind(("127.0.0.1", 0))
            holder.listen()
            port = holder.getsockname()[1]
            self.config(port=port)
            (self.root / "requirements.txt").touch()
            result = self.cli("doctor")
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn(f"Порт {port} уже занят", result.stderr)
            self.assertEqual(self.cli("up").returncode, 1)
            self.assertFalse((self.root / ".venv").exists())
            self.assertEqual(self.cli("down").returncode, 0)
            self.assertNotEqual(holder.getsockname()[1], 0)

        self.http_fixture(port)
        (self.root / "index.html").write_text("persistent data")
        first, output = self.start()
        self.assertEqual(self.wait_http(first, output, port), b"persistent data")
        self.assertEqual(self.cli("up").returncode, 1)
        (self.root / "devtool.toml").write_text("invalid")
        stopped = self.cli("down")
        self.assertEqual(stopped.returncode, 0, stopped.stderr)
        self.assertEqual(first.wait(timeout=5), 0)
        self.assertEqual(self.cli("down").returncode, 0)
        self.assertFalse((self.root / ".devtool/control.sock").exists())
        venv = self.root / ".venv"
        marker = venv / "keep"
        marker.touch()
        self.config(port=port)
        second, output = self.start()
        self.assertEqual(self.wait_http(second, output, port), b"persistent data")
        self.assertTrue(marker.exists())
        second.send_signal(signal.SIGINT)
        self.assertEqual(second.wait(timeout=12), 0)
