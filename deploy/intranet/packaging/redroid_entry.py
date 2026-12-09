"""Entry point for the packaged redroid reader and its user-owned background process."""
import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from envfile import load_env


def emit(**status):
    print(json.dumps(status, ensure_ascii=True), flush=True)


def service_state(directory):
    with (directory / "daemon.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False


def daemon_command(action, directory):
    from redroid_reader.cli import main as reader_main

    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory / "daemon.id"
    with (directory / "control.lock").open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        if action == "status":
            emit(daemon_running=service_state(directory))
            return reader_main(["status"])
        if action == "stop":
            if service_state(directory):
                generation = info.read_text("ascii").strip()
                if not re.fullmatch("[0-9a-f]{32}", generation):
                    raise ValueError("DAEMON_GENERATION_INVALID")
                (directory / ("stop-" + generation)).touch(mode=0o600)
                for _ in range(300):
                    if not service_state(directory):
                        break
                    time.sleep(0.25)
                else:
                    raise ValueError("STOP_REQUEST_PENDING")
            emit(daemon_running=False)
            return 0
        with (directory / "daemon.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                emit(daemon_running=True, already_started=True)
                return 0
            if reader_main(["check-source"]) != 0:
                return 1
            generation = uuid.uuid4().hex
            info.write_text(generation, encoding="ascii")
            ready = directory / ("ready-" + generation)
            env = dict(os.environ, HX_READER_STOP_FILE=str(directory / ("stop-" + generation)))
            with contextlib.ExitStack() as stack:
                stack.callback(ready.unlink, missing_ok=True)
                child = subprocess.Popen([sys.executable, "-IB", __file__, "_daemon", generation],
                                         env=env, start_new_session=True, pass_fds=(lock.fileno(),),
                                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                for _ in range(100):
                    if child.poll() is not None:
                        raise ValueError("DAEMON_START_FAILED")
                    if ready.exists():
                        emit(daemon_running=True)
                        return 0
                    time.sleep(0.1)
                (directory / ("stop-" + generation)).touch(mode=0o600)
                raise ValueError("DAEMON_START_TIMEOUT")


def entry(args):
    from redroid_reader.cli import main as reader_main

    if args and args[0] in {"start", "stop", "status", "_daemon"}:
        directory = Path(os.environ.get("QIDIAN_STATE_DIR") or "")
        if not directory.is_absolute():
            raise ValueError("QIDIAN_STATE_DIR_MUST_BE_ABSOLUTE")
        if len(args) == 1 and args[0] != "_daemon":
            return daemon_command(args[0], directory)
        if len(args) == 2 and args[0] == "_daemon" and re.fullmatch("[0-9a-f]{32}", args[1]):
            (directory / ("ready-" + args[1])).touch(mode=0o600)
            try:
                return reader_main(["run"])
            finally:
                (directory / ("stop-" + args[1])).unlink(missing_ok=True)
        raise ValueError("INVALID_DAEMON_COMMAND")
    return reader_main(args)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        load_env(os.environ.get("HUAXIA_ENV_FILE", ROOT / "redroid.env"))
        sys.exit(entry(sys.argv[1:]))
    except Exception as exc:
        code = str(exc)
        emit(status="failed", reason=code if re.fullmatch(r"[A-Z][A-Z0-9_]{0,90}", code) else type(exc).__name__)
        sys.exit(1)
