"""Connect the screen's private Windows ADB daemon to the dedicated WSL guest."""
import ctypes
import os
from pathlib import Path
import socket
import struct
import subprocess
import threading

DISTRO = "Huaxia-Qidian"
GUEST_SOCKET = "TCP4:127.0.0.1:16789,connect-timeout=5"


_LOCALHOST = int.from_bytes(socket.inet_aton("127.0.0.1"), "little")


def tcp_owner_rows(table_type):
    """IPv4 Windows owner-PID table: 3=listeners, 4=connections."""
    query = ctypes.WinDLL("iphlpapi", use_last_error=True).GetExtendedTcpTable
    query.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32), ctypes.c_int,
                      ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32)
    query.restype = ctypes.c_uint32
    size = ctypes.c_uint32()
    buffer = None
    for _ in range(4):
        code = query(buffer, ctypes.byref(size), False, socket.AF_INET, table_type, 0)
        if code == 122 and 4 <= size.value <= 32 * 1024 * 1024:
            buffer = ctypes.create_string_buffer(size.value)
            continue
        if code or buffer is None:
            return
        raw = buffer.raw
        count = struct.unpack_from("=I", raw)[0]
        if count > (len(raw) - 4) // 24:
            return
        yield from struct.iter_unpack("=6I", memoryview(raw)[4:4 + 24 * count])
        return


def owns_listener(port, pid):
    matched = False
    for state, local, sport, _, _, owner in tcp_owner_rows(3):
        if state == 2 and socket.ntohs(sport & 0xffff) == port:
            if local != _LOCALHOST or owner != pid:
                return False
            matched = True
    return matched


def owns_connection(peer_port, relay_port, pid):
    """Match the connecting endpoint (not the accepting socket) for the private relay."""
    return any(state == 5 and owner == pid and local == remote == _LOCALHOST
               and socket.ntohs(sport & 0xffff) == peer_port
               and socket.ntohs(dport & 0xffff) == relay_port
               for state, local, sport, remote, dport, owner in tcp_owner_rows(4))


def guest_command():
    return [str(Path(os.environ["SystemRoot"]) / "System32/wsl.exe"), "-d", DISTRO,
            "--exec", "/usr/bin/socat", "STDIO", GUEST_SOCKET]


def end_process(proc):
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            pass


def drop_socket(sock):
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    sock.close()


class ScreenRelay:
    def __init__(self, daemon, authorize=owns_connection):
        self.daemon = daemon
        self.authorize = authorize
        self.lock = threading.Lock()
        self.closed = False
        self.active = {}
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            self.listener.bind(("127.0.0.1", 0))
            self.listener.listen(2)
            self.listener.settimeout(0.5)
            self.port = self.listener.getsockname()[1]
            threading.Thread(target=self._accept, daemon=True).start()
        except BaseException:
            self.listener.close()
            raise

    def _accept(self):
        while True:
            try:
                client, peer = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            try:
                allowed = (peer[0] == "127.0.0.1" and self.daemon.poll() is None
                           and self.authorize(peer[1], self.port, self.daemon.pid))
            except (OSError, ValueError):
                allowed = False
            with self.lock:
                if self.closed or not allowed or len(self.active) >= 2:
                    client.close()
                    continue
                self.active[client] = None
            threading.Thread(target=self._pipe, args=(client,), daemon=True).start()

    def _pipe(self, client):
        proc = None
        try:
            with self.lock:
                if self.closed:
                    return
                proc = subprocess.Popen(guest_command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, bufsize=0,
                                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                self.active[client] = proc

            def upload():
                try:
                    while data := client.recv(65536):
                        pending = memoryview(data)
                        while pending:
                            size = proc.stdin.write(pending)
                            if not size:
                                return
                            pending = pending[size:]
                except (OSError, ValueError):
                    pass
                finally:
                    proc.stdin.close()

            writer = threading.Thread(target=upload, daemon=True)
            writer.start()
            while data := proc.stdout.read(65536):
                client.sendall(data)
        except (OSError, ValueError):
            pass
        finally:
            with self.lock:
                self.active.pop(client, None)
            drop_socket(client)
            end_process(proc)
            if proc is not None:
                proc.stdout.close()
                if not proc.stdin.closed:
                    proc.stdin.close()

    def close(self):
        with self.lock:
            if self.closed:
                return
            self.closed = True
            active = list(self.active.items())
        self.listener.close()
        for sock, proc in active:
            drop_socket(sock)
            end_process(proc)
