"""Inspect current-session client metadata and locks on standard message files."""

import ctypes
from ctypes import wintypes as w
import json
import os
from pathlib import Path
import re
import ssl
import subprocess
import sys
from datetime import datetime, timezone
from urllib import parse, request
from .source import _regular_path

ACCOUNT = re.compile(r"[1-9][0-9]{0,9}\Z")
LOGIN_CAPTIONS = {"腾讯企点登录", "企点登录", "登录腾讯企点", "腾讯企点 - 登录"}


def _client_processes():
    """Return same-session QiDian process IDs, creation times and image paths."""
    k = ctypes.WinDLL("kernel32", use_last_error=True)

    class Entry(ctypes.Structure):
        _fields_ = [("size", w.DWORD), ("count", w.DWORD), ("pid", w.DWORD), ("heap", ctypes.c_size_t),
                    ("module", w.DWORD), ("threads", w.DWORD), ("parent", w.DWORD), ("priority", w.LONG),
                    ("flags", w.DWORD), ("exe", w.WCHAR * 260)]

    k.CreateToolhelp32Snapshot.argtypes = [w.DWORD, w.DWORD]
    k.CreateToolhelp32Snapshot.restype = w.HANDLE
    k.CloseHandle.argtypes = [w.HANDLE]
    for call in (k.Process32FirstW, k.Process32NextW):
        call.argtypes = [w.HANDLE, ctypes.POINTER(Entry)]
        call.restype = w.BOOL
    k.ProcessIdToSessionId.argtypes = [w.DWORD, ctypes.POINTER(w.DWORD)]
    k.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    k.OpenProcess.restype = w.HANDLE
    k.QueryFullProcessImageNameW.argtypes = [w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD)]
    k.GetProcessTimes.argtypes = [w.HANDLE, *([ctypes.POINTER(w.FILETIME)] * 4)]
    session = w.DWORD()
    if not k.ProcessIdToSessionId(os.getpid(), ctypes.byref(session)):
        raise OSError("CURRENT_SESSION_UNAVAILABLE")
    snapshot = k.CreateToolhelp32Snapshot(2, 0)
    if snapshot in (None, ctypes.c_void_p(-1).value):
        raise OSError("PROCESS_LIST_UNAVAILABLE")
    result = {}
    try:
        entry = Entry()
        entry.size = ctypes.sizeof(Entry)
        ok = k.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            if entry.exe.casefold() == "qidian.exe":
                sess = w.DWORD()
                if not k.ProcessIdToSessionId(entry.pid, ctypes.byref(sess)):
                    ok = k.Process32NextW(snapshot, ctypes.byref(entry))
                    continue
                if sess.value == session.value:
                    handle = k.OpenProcess(0x1000, False, entry.pid)  # QUERY_LIMITED_INFORMATION
                    image, born = None, None
                    if handle:
                        try:
                            times = [w.FILETIME() for _ in range(4)]
                            if k.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
                                born = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
                            path, count = ctypes.create_unicode_buffer(32768), w.DWORD(32768)
                            if k.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(count)):
                                image = Path(path.value)
                        finally:
                            k.CloseHandle(handle)
                    result[entry.pid] = (born, image)
            ok = k.Process32NextW(snapshot, ctypes.byref(entry))
        if ctypes.get_last_error() != 18:  # ERROR_NO_MORE_FILES
            raise OSError("PROCESS_LIST_INCOMPLETE")
    finally:
        k.CloseHandle(snapshot)
    return session.value, result


def _file_users(path, session):
    """Query Restart Manager. No shutdown, restart or process access is requested."""
    rm = ctypes.WinDLL("rstrtmgr", use_last_error=True)

    class Process(ctypes.Structure):
        _fields_ = [("pid", w.DWORD), ("start", w.FILETIME)]

    class Info(ctypes.Structure):
        _fields_ = [("process", Process), ("app", w.WCHAR * 256), ("service", w.WCHAR * 64),
                    ("app_type", ctypes.c_int), ("status", w.ULONG), ("session_id", w.DWORD),
                    ("restartable", w.BOOL)]

    rm.RmStartSession.argtypes = [ctypes.POINTER(w.DWORD), w.DWORD, w.LPWSTR]
    rm.RmEndSession.argtypes = [w.DWORD]
    rm.RmRegisterResources.argtypes = [w.DWORD, w.UINT, ctypes.POINTER(w.LPCWSTR), w.UINT,
                                        ctypes.POINTER(Process), w.UINT, ctypes.POINTER(w.LPCWSTR)]
    rm.RmGetList.argtypes = [w.DWORD, ctypes.POINTER(w.UINT), ctypes.POINTER(w.UINT),
                             ctypes.POINTER(Info), ctypes.POINTER(w.DWORD)]
    key, handle = ctypes.create_unicode_buffer(33), w.DWORD()
    if rm.RmStartSession(ctypes.byref(handle), 0, key):
        raise OSError("FILE_OWNER_PROBE_UNAVAILABLE")
    try:
        files = (w.LPCWSTR * 1)(str(path))
        if rm.RmRegisterResources(handle, 1, files, 0, None, 0, None):
            raise OSError("FILE_OWNER_PROBE_UNAVAILABLE")
        capacity, needed, reasons = w.UINT(), w.UINT(), w.DWORD()
        buf = None
        for _ in range(3):
            status = rm.RmGetList(handle, ctypes.byref(needed), ctypes.byref(capacity), buf, ctypes.byref(reasons))
            if status == 0:
                if not capacity.value:
                    return set()
                return {(p.process.pid, (p.process.start.dwHighDateTime << 32) | p.process.start.dwLowDateTime)
                        for p in buf[:capacity.value] if p.session_id == session}
            if status != 234 or not 1 <= needed.value <= 256:
                break
            capacity = w.UINT(needed.value)
            buf = (Info * needed.value)()
        raise OSError("FILE_OWNER_PROBE_INCOMPLETE")
    finally:
        rm.RmEndSession(handle)


def _login_only(pids):
    """Inspect only visible top-level captions; do not traverse conversation controls."""
    ui = ctypes.WinDLL("user32", use_last_error=True)
    callback_type = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    ui.EnumWindows.argtypes = [callback_type, w.LPARAM]
    ui.GetWindowThreadProcessId.argtypes = [w.HWND, ctypes.POINTER(w.DWORD)]
    ui.GetWindowTextW.argtypes = [w.HWND, w.LPWSTR, ctypes.c_int]
    ui.IsWindowVisible.argtypes = [w.HWND]
    captions = {pid: [] for pid in pids}

    @callback_type
    def visit(hwnd, unused):
        pid = w.DWORD()
        ui.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in pids and ui.IsWindowVisible(hwnd):
            title = ctypes.create_unicode_buffer(128)
            if ui.GetWindowTextW(hwnd, title, len(title)) > 0:
                captions[pid.value].append(title.value.strip() in LOGIN_CAPTIONS)
        return True

    enum_ok = bool(ui.EnumWindows(visit, 0))
    visible_flags = [flag for seen in captions.values() for flag in seen]
    return bool(enum_ok and visible_flags and all(visible_flags))


def _registered_locations():
    """Use application-specific registry keys and the current user's Documents path."""
    import winreg
    installs = []
    docs = Path(os.environ.get("USERPROFILE", str(Path.home()))) / "Documents"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as entry:
            docs = Path(os.path.expandvars(winreg.QueryValueEx(entry, "Personal")[0]))
    except OSError:
        pass
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            for location in (r"SOFTWARE\Tencent\QiDian", r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\QiDian.exe"):
                try:
                    with winreg.OpenKey(hive, location, 0, winreg.KEY_READ | view) as entry:
                        for field in ("InstallPath", "InstallDir", "Path", ""):
                            try:
                                value, kind = winreg.QueryValueEx(entry, field)
                            except OSError:
                                continue
                            if kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
                                path = Path(os.path.expandvars(value).strip().strip('"'))
                                if path.is_absolute() and ";" not in str(path):
                                    installs.append(path)
                except OSError:
                    continue
    for var in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        if os.environ.get(var):
            installs.extend((Path(os.environ[var]) / "Tencent/QiDian", Path(os.environ[var]) / "Programs/Tencent/QiDian"))
    # A trader can keep the standard installation layout on a different fixed disk.
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetLogicalDrives.argtypes = []
    kernel.GetLogicalDrives.restype = w.DWORD
    kernel.GetDriveTypeW.argtypes = [w.LPCWSTR]
    kernel.GetDriveTypeW.restype = w.UINT
    drives = kernel.GetLogicalDrives()
    for index in range(26):
        if drives & (1 << index):
            root = Path(chr(ord("A") + index) + ":\\")
            if kernel.GetDriveTypeW(str(root)) == 3:  # DRIVE_FIXED
                installs.extend(root / suffix for suffix in
                                ("Program Files/Tencent/QiDian", "Program Files (x86)/Tencent/QiDian",
                                 "Tencent/QiDian", "QiDian"))
    clients = []
    for path in dict.fromkeys(installs):
        choices = [path] if path.name.casefold() == "qidian.exe" else [path / "Bin/QiDian.exe", path / "QiDian.exe"]
        for exe in choices:
            try:
                clients.append(_regular_path(exe))
            except (OSError, ValueError):
                pass
    return clients, docs


def _candidates(db, root, account, clients, docs):
    def account_of(path):
        ids = [p.name for p in path.parents if ACCOUNT.fullmatch(p.name)]
        if account:
            return account if account in ids else None
        return ids[0] if len(ids) == 1 else None

    if db:
        path = _regular_path(Path(db))
        if root and not path.is_relative_to(_regular_path(Path(root), directory=True)):
            raise ValueError("SOURCE_ROOT_MISMATCH")
        ident = account_of(path)
        if not ident:
            raise ValueError("SOURCE_ACCOUNT_PATH_MISMATCH")
        return [(ident, path)]
    roots = [Path(root)] if root else [docs / "Tencent Files", docs / "Tencent Files/All Users/QiDian"]
    if not root:
        for exe in clients:
            base = exe.parent.parent if exe.parent.name.casefold() == "bin" else exe.parent
            roots.append(base / "Files")
        for var in ("APPDATA", "LOCALAPPDATA"):
            if os.environ.get(var):
                roots.append(Path(os.environ[var]) / "Tencent/QiDian")
    found = []
    for item in dict.fromkeys(roots):
        try:
            _regular_path(item, directory=True)
        except FileNotFoundError:
            continue
        if ACCOUNT.fullmatch(item.name):
            accounts = [item] if not account or item.name == account else []
        elif account:
            accounts = [item / account]
        else:
            accounts = []
            for i, sub in enumerate(item.iterdir()):
                if i >= 1024:
                    raise ValueError("SOURCE_DISCOVERY_LIMIT")
                if ACCOUNT.fullmatch(sub.name):
                    accounts.append(sub)
        for folder in accounts:
            for subdir in ("", "QiDian"):
                # A generic QQ profile is not an installation-specific QiDian source.
                if not root and item == docs / "Tencent Files" and not subdir:
                    continue
                path = folder / subdir / "Msg3.0.db"
                try:
                    found.append((folder.name, _regular_path(path)))
                except FileNotFoundError:
                    continue
                if len(found) > 32:
                    raise ValueError("SOURCE_DISCOVERY_LIMIT")
    return list(dict.fromkeys(found))


# Only exact labels on the account owner's control are evidence. Chat and contact controls are excluded.
_PRESENCE_LABELS = {
    "我在线上": "connected", "在线": "connected", "在线状态：在线": "connected",
    "离线": "disconnected", "未连接": "disconnected", "网络连接已断开": "disconnected",
    "已登录": "authenticated", "已登出": "signed_out", "未登录": "signed_out",
    "忙碌": "authenticated", "隐身": "authenticated", "离开": "authenticated",
}
_SELF_PREFIXES = ("我的状态：", "我的状态:", "本人状态：", "当前账号状态：", "当前帐号状态：")
_UI_SCRIPT = r'''
$ErrorActionPreference='Stop'
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
$type=[System.Windows.Automation.AutomationElement]
$scope=[System.Windows.Automation.TreeScope]::Children
$types=[System.Windows.Automation.ControlType]
$root=$type::RootElement
$known=@{}
(ConvertFrom-Json $env:HX_QD_LABELS).PSObject.Properties | ForEach-Object { $known[$_.Name]=$_.Value }
$parts=@()
if ($env:HX_QD_UI_IDS) { $parts=@($env:HX_QD_UI_IDS.Split('/')) }
$votes=@()
foreach ($pidText in $env:HX_QD_UI_PIDS.Split(',')) {
    $pc=New-Object System.Windows.Automation.PropertyCondition($type::ProcessIdProperty,[int]$pidText)
    foreach ($top in $root.FindAll($scope,$pc)) {
        if ($top.Current.IsOffscreen) { continue }
        if ($top.Current.ControlType -ne $types::Window) { continue }
        $node=$top
        if ($parts.Count) {
            foreach ($part in $parts) {
                $ac=New-Object System.Windows.Automation.PropertyCondition($type::AutomationIdProperty,$part)
                $match=$node.FindAll($scope,$ac)
                if ($match.Count -ne 1) { $node=$null; break }
                $node=$match.Item(0)
                if ($node.Current.ProcessId -ne [int]$pidText) { $node=$null; break }
            }
            if ($null -eq $node) { continue }
            $candidates=@($node)
        } else {
            $sc=New-Object System.Windows.Automation.PropertyCondition($type::ControlTypeProperty,$types::StatusBar)
            $candidates=$top.FindAll($scope,$sc)
        }
        foreach ($item in $candidates) {
            if ($item.Current.IsOffscreen -or $item.Current.ProcessId -ne [int]$pidText) { continue }
            if ($item.Current.ControlType -notin @($types::StatusBar,$types::Button,$types::ComboBox)) { continue }
            $name=$item.Current.Name.Trim()
            if ($known.ContainsKey($name)) { $votes+=$known[$name] }
        }
    }
}
$votes=@($votes | Sort-Object -Unique)
if ($votes.Count -eq 1) { Write-Output $votes[0] }
'''


def _ui_presence(pids):
    path = os.environ.get("QIDIAN_UI_STATUS_PATH", "").strip()
    if path and (len(path) > 512 or len(path.split("/")) > 8 or
                 any(not re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", part) for part in path.split("/"))):
        return None
    # Without a site-verified AutomationId path accept explicit first-person status bar labels only.
    labels = {prefix + label: meaning for prefix in _SELF_PREFIXES for label, meaning in _PRESENCE_LABELS.items()}
    if path:
        labels.update(_PRESENCE_LABELS)
    env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "TEMP", "TMP", "USERPROFILE", "LOCALAPPDATA",
                                     "APPDATA", "ProgramFiles", "PSModulePath", "PATH") if k in os.environ}
    env.update(HX_QD_UI_IDS=path, HX_QD_UI_PIDS=",".join(map(str, sorted(pids))),
               HX_QD_LABELS=json.dumps(labels, ensure_ascii=True))
    try:
        exe = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        result = subprocess.run([str(exe), "-NoProfile", "-NonInteractive", "-Command", _UI_SCRIPT],
                                capture_output=True, env=env, timeout=8, creationflags=0x08000000)
        if result.returncode:
            return None
        vote = result.stdout.decode("ascii").strip()
    except (OSError, ValueError, UnicodeError, subprocess.TimeoutExpired):
        return None
    return {"connected": (True, True), "disconnected": (None, False), "authenticated": (True, None),
            "signed_out": (False, False)}.get(vote)


def _checked_presence(data, account, source, now):
    if not isinstance(data, dict) or data.get("account_id") != account or data.get("source_id") != source:
        return None
    logged, online = data.get("logged_in"), data.get("online")
    if type(logged) is not bool or type(online) is not bool or (online and not logged):
        return None
    stamp = data.get("observed_at")
    if not isinstance(stamp, str):
        return None
    try:
        observed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if observed.tzinfo is None or not -10 <= (now - observed).total_seconds() <= 90:
            return None
    except (ValueError, OverflowError):
        return None
    return logged, online


from reader_common import NoRedirect, valid_ascii_token


def _bank_presence(account):
    url = os.environ.get("QIDIAN_PRESENCE_URL", "").strip()
    key = os.environ.get("QIDIAN_PRESENCE_API_KEY", "")
    source = os.environ.get("QIDIAN_SOURCE_ID", "")
    if not url or not key or not source:
        return None
    try:
        target = parse.urlsplit(url)
        if (target.scheme != "https" or not target.hostname or target.username is not None or
                target.password is not None or target.query or target.fragment or
                any(ord(c) < 33 for c in url) or not valid_ascii_token(key)):
            return None
        context = ssl.create_default_context(cafile=os.environ.get("QIDIAN_PRESENCE_CA_FILE") or None)
        opener = request.build_opener(request.ProxyHandler({}), NoRedirect(), request.HTTPSHandler(context=context))
        query = parse.urlencode(dict(source_id=source, account_id=account))
        req = request.Request(url + "?" + query, headers={"Authorization": "Bearer " + key, "Accept": "application/json"})
        with opener.open(req, timeout=4) as response:
            raw = response.read(8193)
            if len(raw) > 8192:
                return None
        return _checked_presence(json.loads(raw), account, source, datetime.now(timezone.utc))
    except (OSError, ValueError, UnicodeError):
        return None


def _set_presence(status, account, pids):
    ui = _ui_presence(pids)
    bank = _bank_presence(account) if os.environ.get("QIDIAN_PRESENCE_URL") else None
    if ui and bank and any(a is not None and a != b for a, b in zip(ui, bank)):
        status["presence_evidence"] = "conflicting_sources"
        return
    present = bank or ui
    if present:
        status["logged_in"], status["online"] = present
        status["presence_evidence"] = "bank_presence" if bank else "client_self_status"


def inspect_client(configured_db=None, configured_root=None, configured_account=None):
    """Return local status and one proven message path. Caller selects public fields."""
    status = dict(client_running=None, logged_in=None, online=None, account_id=None, capture_status="unknown")
    if sys.platform != "win32":
        status["capture_status"] = "windows_required"
        return status, None
    account = configured_account or None
    if account is not None and (not isinstance(account, str) or not ACCOUNT.fullmatch(account) or int(account) >= 2**32):
        status["capture_status"] = "source_account_invalid"
        return status, None
    mode = os.environ.get("QIDIAN_SOURCE_MODE", "live").strip().lower()
    if mode not in ("live", "snapshot"):
        status["capture_status"] = "source_mode_invalid"
        return status, None
    try:
        if mode == "snapshot":
            if not account or not configured_db:
                raise ValueError("SNAPSHOT_DB_AND_ACCOUNT_REQUIRED")
            _, path = _candidates(configured_db, configured_root, account, [], None)[0]
            status.update(capture_status="configured_snapshot", data_path=str(path), account_id=account)
            # Historical account identity is independent of the desktop's active session.
            try:
                _, running = _client_processes()
                status["client_running"] = bool(running)
                if not running:
                    status.update(logged_in=False, online=False)
            except OSError:
                pass
            return status, path
        session, processes = _client_processes()
        installed, docs = _registered_locations()
        active_paths = [image for _, image in processes.values() if image]
        clients = list(dict.fromkeys(active_paths + installed))
        if clients:
            status["install_path"] = str(clients[0])
        status["client_running"] = bool(processes)
        if not processes:
            status.update(logged_in=False, online=False, capture_status="client_not_running")
            return status, None
        choices = _candidates(configured_db, configured_root, account, clients, docs)
        active = {(pid, born) for pid, (born, image) in processes.items()
                  if born is not None and image is not None and image.name.casefold() == "qidian.exe"}
        attached = []
        for ident, path in choices:
            holders = _file_users(path, session).intersection(active)
            if holders:
                attached.append((ident, path, {pid for pid, _ in holders}))
        if _login_only(processes):
            status.update(logged_in=False, online=False, capture_status="login_window")
            return status, None
        if len(attached) == 1:
            ident, path, pids = attached[0]
            status.update(account_id=ident, data_path=str(path), capture_status="account_database_attached")
            _set_presence(status, ident, pids)
            if status["logged_in"] is False:
                status["capture_status"] = "account_signed_out"
                return status, None
            return status, path
        status["capture_status"] = ("multiple_attached_databases" if attached else
                                    "account_attachment_unverified" if choices else "message_database_not_found")
        return status, None
    except (OSError, ValueError) as error:
        reason = str(error)
        status["capture_status"] = reason.lower() if re.fullmatch("[A-Z][A-Z0-9_]{2,63}", reason) else "probe_unavailable"
        return status, None
