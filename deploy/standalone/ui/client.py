"""Local Windows desktop launcher and loopback-only management UI."""
import ctypes
import hashlib
import hmac
import http.server
import ipaddress
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.request

APP = Path(__file__).resolve().parent
sys.path.insert(0, str(APP))
from screen_relay import DISTRO, ScreenRelay, owns_listener

ROOT = APP.parent
FAMILY = "HuaxiaQidian"
HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
ACTIONS = {"Check", "Prepare", "Start", "Stop", "Status", "Screen"}
ASSETS = {"/": ("index.html", "text/html; charset=utf-8"),
          "/style.css": ("style.css", "text/css; charset=utf-8"),
          "/client.js": ("client.js", "application/javascript; charset=utf-8")}
SAFE_VALUES = {
    "ok", "status", "action", "registered", "features_ready", "wsl_installed", "prepared",
    "HX_INIT", "HX_START", "HX_STOP", "HX_SERVICE", "HX_ANDROID", "HX_APP", "HX_ADB", "HX_ERROR",
}
REBOOT_CODES = {"REBOOT_REQUIRED", "WSL_KERNEL_RESTART_REQUIRED"}
STARTUP_GRACE = 25


def result(ok, status, **fields):
    return dict(ok=ok, status=status, **fields)


def scalar_fields(value):
    return {k: v for k, v in value.items() if k in SAFE_VALUES and
            (type(v) is bool or isinstance(v, str) and len(v) <= 72 and v.isascii()
             and all(c.isalnum() or c in "_.-" for c in v))}


def bootstrap(action):
    script = ROOT / "bootstrap.ps1"
    if not script.is_file():
        return result(False, "BOOTSTRAP_MISSING")
    system = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    command = [str(system), "-NoLogo", "-NoProfile", "-NonInteractive",
               "-ExecutionPolicy", "RemoteSigned", "-File", str(script), "-Action", action]
    # The script owns system preparation, interactive UAC and any component timeouts.
    process = subprocess.run(command, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, creationflags=HIDDEN)
    for line in reversed(process.stdout.splitlines()):
        try:
            value = json.loads(line.decode("utf-8-sig"))
        except (ValueError, UnicodeError):
            continue
        if isinstance(value, dict) and type(value.get("ok")) is bool and isinstance(value.get("status"), str):
            data = scalar_fields(value)
            if "status" not in data:
                break
            if isinstance(value.get("guest"), dict):
                data["guest"] = scalar_fields(value["guest"])
            if process.returncode and data["ok"]:
                return result(False, "BOOTSTRAP_FAILED")
            return data
    return result(False, "REBOOT_REQUIRED" if process.returncode == 10 else "BOOTSTRAP_NO_RESULT")


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def stop_child(child):
    if child is not None and child.poll() is None:
        try:
            child.terminate()
            child.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass


class Screen:
    def __init__(self):
        self.lock = threading.Lock()
        self.viewer = None
        self.daemon = None
        self.relay = None

    def opened(self):
        with self.lock:
            return self.viewer is not None and self.viewer.poll() is None

    def close(self):
        with self.lock:
            viewer, daemon, relay = self.viewer, self.daemon, self.relay
            self.viewer = self.daemon = self.relay = None
        stop_child(viewer)
        if relay is not None:
            relay.close()
        stop_child(daemon)

    def open(self):
        if self.opened():
            return result(True, "SCREEN_ALREADY_OPEN")
        folder = ROOT / "screen"
        adb, scrcpy = folder / "adb.exe", folder / "scrcpy.exe"
        if not adb.is_file() or not scrcpy.is_file():
            return result(False, "SCREEN_COMPONENT_MISSING")
        port = free_port()
        endpoint = "tcp:127.0.0.1:" + str(port)
        env = dict(os.environ)
        env.pop("ANDROID_SERIAL", None)
        env.update(ADB=str(adb), ADB_SERVER_SOCKET=endpoint,
                   ADB_MDNS_AUTO_CONNECT="0", ANDROID_ADB_SERVER_PORT=str(port))
        # Ignore any inherited remote ADB server override.
        env.pop("ANDROID_ADB_SERVER_ADDRESS", None)
        handles = dict(cwd=folder, env=env, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=HIDDEN)
        # A unique nonexistent USB serial restricts enumeration to the subsequently named TCP target.
        # Windows ADB accepts a port-only listen spec. Without -a its default is loopback.
        # The host-qualified ADB_SERVER_SOCKET belongs only to clients, not to this daemon.
        daemon_env = env.copy()
        for key in ("ADB_SERVER_SOCKET", "ANDROID_ADB_SERVER_PORT"):
            daemon_env.pop(key, None)
        daemon = subprocess.Popen([str(adb), "-L", "tcp:" + str(port), "--one-device",
                                   "HX-" + secrets.token_hex(12), "server", "nodaemon"],
                                  **dict(handles, env=daemon_env))
        viewer = relay = None
        try:
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                if daemon.poll() is not None:
                    return result(False, "SCREEN_ADB_SERVER_FAILED")
                if owns_listener(port, daemon.pid):
                    break
                time.sleep(0.1)
            else:
                return result(False, "SCREEN_ADB_SERVER_FAILED")
            relay = ScreenRelay(daemon)
            target = "127.0.0.1:" + str(relay.port)
            env["ANDROID_SERIAL"] = target
            connect = subprocess.run([str(adb), "connect", target], timeout=12, **handles)
            if connect.returncode:
                return result(False, "SCREEN_ENDPOINT_UNAVAILABLE")
            flags = dict(handles, stdout=subprocess.PIPE)
            ready = subprocess.run([str(adb), "-s", target, "get-state"], timeout=8, **flags)
            if ready.returncode or ready.stdout.strip() != b"device":
                return result(False, "SCREEN_ENDPOINT_UNAVAILABLE")
            viewer = subprocess.Popen([str(scrcpy), "--serial", target, "--no-audio",
                                       "--window-title", "Huaxia Qidian"], **handles)
            time.sleep(0.6)
            if viewer.poll() is not None:
                return result(False, "SCREEN_START_FAILED")
            with self.lock:
                self.viewer, self.daemon, self.relay = viewer, daemon, relay
            threading.Thread(target=self._watch, args=(viewer, daemon, relay), daemon=True).start()
            return result(True, "SCREEN_OPEN")
        finally:
            with self.lock:
                active = self.viewer is viewer and self.daemon is daemon and viewer is not None
            if not active:
                stop_child(viewer)
                if relay is not None:
                    relay.close()
                stop_child(daemon)

    def _watch(self, viewer, daemon, relay):
        viewer.wait()
        with self.lock:
            if self.viewer is viewer:
                self.viewer = self.daemon = self.relay = None
        relay.close()
        stop_child(daemon)


class DistributionKeeper:
    """The Windows owner holds an anonymous pipe for one specific WSL distribution."""
    def __init__(self):
        self.process = None

    def active(self):
        return self.process is not None and self.process.poll() is None

    def close(self):
        proc, self.process = self.process, None
        if proc is None:
            return
        try:
            proc.stdin.close()
        except OSError:
            pass
        try:
            # EOF lets both guest cat and Windows wsl.exe exit on their own.
            proc.wait(timeout=4)
        except subprocess.TimeoutExpired:
            stop_child(proc)
        finally:
            proc.stdout.close()

    def acquire(self):
        if self.active():
            return True
        self.close()
        command = [str(Path(os.environ["SystemRoot"]) / "System32/wsl.exe"),
                   "-d", DISTRO, "--exec", "/bin/cat"]
        try:
            proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, bufsize=0, creationflags=HIDDEN)
        except OSError:
            return False
        self.process = proc
        finished = threading.Event()
        response = []
        hello = b"HX_KEEPER_READY\n"

        def handshake():
            try:
                proc.stdin.write(hello)
                proc.stdin.flush()
                response.append(proc.stdout.readline(64))
            except (OSError, ValueError):
                pass
            finally:
                finished.set()

        threading.Thread(target=handshake, daemon=True).start()
        if finished.wait(60) and response == [hello] and self.active():
            return True
        self.close()
        return False


class Workbench:
    def __init__(self, runner=bootstrap, screen=None, keeper=None):
        self.runner = runner
        self.screen = screen or Screen()
        self.keeper = keeper or DistributionKeeper()
        self.started = False
        self.lock = threading.Lock()
        self.busy = None
        self.current = None
        self.history = []
        self.reboot = None
        self.closing = False

    def submit(self, action):
        if action not in ACTIONS:
            return False
        with self.lock:
            if self.busy is not None or self.closing:
                return False
            self.busy = {"action": action, "started": int(time.time())}
        threading.Thread(target=self._execute, args=(action,), daemon=True).start()
        return True

    def request_close(self):
        with self.lock:
            if self.busy is not None:
                return False
            self.closing = True
            return True

    def snapshot(self):
        return self.runner("Status")

    def environment_action(self, action):
        if action in ("Check", "Status"):
            return self.snapshot()
        if action == "Stop":
            self.screen.close()
            data = self.runner("Stop")
            if data["ok"]:
                self.started = False
                self.keeper.close()
            return data

        # Check verifies the exact distribution name, registered base path and product marker.
        # A fresh Prepare may need to register it first; in that case Start acquires the keeper.
        check = self.runner("Check")
        registered = check["ok"] and check.get("registered") is True
        if action == "Start" and (not registered or check["status"] != "PREPARED"):
            return check if not check["ok"] else result(False, "PREPARE_REQUIRED")
        if registered and not self.keeper.acquire():
            return result(False, "WSL_KEEPER_NOT_READY")
        succeeded = False
        try:
            data = self.runner(action)
            if action == "Start" and data["ok"]:
                if not self.keeper.active():
                    self.started = False
                    return result(False, "WSL_KEEPER_LOST")
                self.started = True
            succeeded = data["ok"]
            if data.get("status") in REBOOT_CODES:
                self.started = False
            return data
        finally:
            # Preserve a previously started client if a later redundant action fails.
            if not succeeded and not self.started:
                self.keeper.close()

    def close(self):
        try:
            self.screen.close()
        finally:
            self.keeper.close()

    def _execute(self, action):
        try:
            data = self.screen.open() if action == "Screen" else self.environment_action(action)
            observed = data if action in ("Status", "Check") or data.get("status") in REBOOT_CODES else None
            if action in ("Start", "Stop", "Prepare") and data.get("status") not in REBOOT_CODES:
                try:
                    observed = self.snapshot()
                except OSError:
                    observed = None
        except Exception:
            data = result(False, "LOCAL_COMMAND_FAILED")
            observed = None
        with self.lock:
            if observed is not None:
                self.current = observed
                self.reboot = observed["status"] if observed.get("status") in REBOOT_CODES else None
            if data.get("status") in REBOOT_CODES:
                self.reboot = data["status"]
            entry = {"action": action, "ok": data.get("ok") is True, "status": data.get("status", "LOCAL_COMMAND_FAILED"),
                     "finished": int(time.time())}
            self.history = [entry, *self.history][:6]
            self.busy = None

    def state(self):
        with self.lock:
            return dict(busy=self.busy, current=self.current, history=list(self.history),
                        reboot=self.reboot, screen=self.screen.opened())


class LocalHTTP(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def handle_error(self, request, client_address):
        pass


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "HuaxiaLocal/1"
    sys_version = ""

    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def log_message(self, *args):
        pass

    def reply(self, status, body=b"", mime="application/json; charset=utf-8"):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; "
                         "connect-src 'self'; img-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def local(self):
        return (ipaddress.ip_address(self.client_address[0]).is_loopback
                and self.headers.get_all("Host", []) == [self.server.host])

    def authorized(self):
        values = self.headers.get_all("Authorization", [])
        return len(values) == 1 and hmac.compare_digest(values[0].encode(), ("Bearer " + self.server.token).encode())

    def json(self, status, value):
        self.reply(status, json.dumps(value, ensure_ascii=True).encode())

    def do_GET(self):
        if not self.local():
            return self.reply(403)
        if self.path in ASSETS:
            file, mime = ASSETS[self.path]
            try:
                return self.reply(200, (APP / file).read_bytes(), mime)
            except OSError:
                return self.reply(500)
        if not self.authorized():
            return self.reply(403)
        if self.path == "/api/ready":
            return self.json(200, {"app": FAMILY})
        if self.path == "/api/state":
            return self.json(200, self.server.workbench.state())
        self.reply(404)

    def do_POST(self):
        origin = "http://" + self.server.host
        if (not self.local() or not self.authorized()
                or self.headers.get_all("Origin", []) != [origin]
                or self.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin"):
            return self.reply(403)
        if self.path == "/api/quit":
            if not self.server.workbench.request_close():
                return self.json(409, {"accepted": False})
            self.json(200, {"accepted": True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        if self.path != "/api/action":
            return self.reply(404)
        lengths = self.headers.get_all("Content-Length", [])
        if (self.headers.get_content_type() != "application/json" or self.headers.get("Transfer-Encoding")
                or len(lengths) != 1 or len(lengths[0]) > 3 or not lengths[0].isascii() or not lengths[0].isdigit()
                or not 1 <= int(lengths[0]) <= 256):
            return self.reply(400)
        try:
            value = json.loads(self.rfile.read(int(lengths[0])))
        except (ValueError, OSError):
            return self.reply(400)
        if not isinstance(value, dict) or set(value) != {"action"} or not isinstance(value["action"], str) or value["action"] not in ACTIONS:
            return self.reply(400)
        accepted = self.server.workbench.submit(value["action"])
        self.json(202 if accepted else 409, {"accepted": accepted})


def launcher_state():
    key = hashlib.sha256(str(ROOT).casefold().encode()).hexdigest()[:16]
    folder = Path(os.environ["LOCALAPPDATA"]) / FAMILY / "console" / key
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def present(record, quit_existing=False):
    port, token = record["port"], record["token"]
    if (type(port) is not int or not 1 <= port <= 65535 or not isinstance(token, str)
            or len(token) != 64 or any(c not in "0123456789abcdef" for c in token)):
        return False
    url = "http://127.0.0.1:" + str(port)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    req = urllib.request.Request(url + "/api/ready", headers={"Authorization": "Bearer " + token})
    with opener.open(req, timeout=1) as response:
        if json.loads(response.read(256)) != {"app": FAMILY}:
            return False
    if quit_existing:
        req = urllib.request.Request(url + "/api/quit", method="POST", data=b"",
                                     headers={"Authorization": "Bearer " + token, "Origin": url})
        with opener.open(req, timeout=2) as response:
            return json.loads(response.read(256)) == {"accepted": True}
    os.startfile(url + "/#" + token)
    return True


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def launch(quit_existing=False):
    if os.name != "nt":
        raise OSError("WINDOWS_REQUIRED")
    import msvcrt
    folder = launcher_state()
    marker = folder / "active.json"
    # This byte-range lock is released by Windows on exit, including unexpected exits.
    with (folder / "owner.lock").open("a+b") as handle:
        if not handle.tell():
            handle.write(b"1")
            handle.flush()
        handle.seek(0)
        deadline = time.monotonic() + STARTUP_GRACE
        while True:
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                try:
                    if present(json.loads(marker.read_bytes()), quit_existing):
                        if not quit_existing:
                            return
                        # Wait for file lock release before the uninstaller drops program files.
                        time.sleep(0.2)
                except (OSError, ValueError, KeyError, TypeError):
                    pass
                if time.monotonic() >= deadline:
                    raise OSError("CONSOLE_UNAVAILABLE")
                time.sleep(0.2)
        if quit_existing:
            marker.unlink(missing_ok=True)
            return
        with LocalHTTP(("127.0.0.1", 0), Handler) as server:
            server.host = "127.0.0.1:" + str(server.server_port)
            server.token = secrets.token_hex(32)
            server.workbench = Workbench()
            pointer = {"port": server.server_port, "token": server.token}
            pending = folder / "active.new"
            pending.write_text(json.dumps(pointer), encoding="ascii")
            pending.replace(marker)
            server.workbench.submit("Status")
            try:
                os.startfile("http://" + server.host + "/#" + server.token)
                server.serve_forever()
            finally:
                server.workbench.close()
                marker.unlink(missing_ok=True)


if __name__ == "__main__":
    try:
        if sys.argv[1:] not in ([], ["--quit"]):
            sys.exit(2)
        launch(quit_existing=sys.argv[1:] == ["--quit"])
    except Exception:
        if os.name == "nt" and sys.argv[1:] != ["--quit"]:
            ctypes.windll.user32.MessageBoxW(None, "启动工作台失败。请检查安装目录权限和默认浏览器后再试。", "华夏企点工作台", 0x10)
        sys.exit(1)
