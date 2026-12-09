"""Unified operational logging for the intranet receiver and master-data sync."""
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import sys
import threading
import urllib.parse


_CONFIGURED = False
_LOCK = threading.Lock()
_SECRET_QUERY = re.compile(r"(?i)(password|passwd|pwd|token|api_key|apikey|secret|key)=([^&\s]+)")


def _env_bool(name, default=True):
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


def _env_int(name, default, minimum, maximum):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError:
        return default
    return max(minimum, min(maximum, val))


def redact_url(url):
    """Mask embedded credentials or secret query parameters in URLs before logging."""
    if not url or not isinstance(url, str):
        return ""
    try:
        parts = urllib.parse.urlsplit(url)
        netloc = parts.netloc
        if "@" in netloc:
            userinfo, hostpart = netloc.rsplit("@", 1)
            if ":" in userinfo:
                user, _ = userinfo.split(":", 1)
                userinfo = f"{user}:***" if user else ":***"
            else:
                userinfo = "***"
            netloc = f"{userinfo}@{hostpart}"
        query = _SECRET_QUERY.sub(r"\1=***", parts.query)
        return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, query, ""))
    except Exception:
        return "<invalid-url>"


def mask_secret(value):
    if not value:
        return "<empty>"
    text = str(value).strip()
    if len(text) <= 6:
        return "***"
    return text[:3] + "***" + text[-2:]


def preview_text(text, limit=None):
    """Return a single-line safe preview of message/query text for diagnostic logs."""
    if text is None:
        return ""
    max_chars = _env_int("LOG_TEXT_PREVIEW_CHARS", 120, 0, 1000) if limit is None else limit
    if max_chars <= 0:
        return f"<hidden len={len(str(text))}>"
    compact = re.sub(r"\s+", " ", str(text)).strip()
    if len(compact) <= max_chars:
        return compact
    return compact[:max_chars] + f"...(len={len(compact)})"


def short_id(value, length=12):
    if value is None:
        return "-"
    if isinstance(value, (bytes, bytearray)):
        text = bytes(value).hex()
    else:
        text = str(value)
    return text if len(text) <= length else text[:length]


def format_kv(fields):
    parts = []
    for key, val in fields.items():
        if val is None:
            continue
        if isinstance(val, bool):
            rendered = "true" if val else "false"
        elif isinstance(val, float):
            rendered = f"{val:.2f}"
        elif isinstance(val, (int,)):
            rendered = str(val)
        elif isinstance(val, (list, tuple, set)):
            inner = ",".join(str(x) for x in list(val)[:12])
            if len(val) > 12:
                inner += f",+{len(val) - 12}"
            rendered = f"[{inner}]"
        else:
            text = str(val)
            if not text or any(ch.isspace() or ch in '="|' for ch in text):
                escaped = text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r")
                rendered = f'"{escaped}"'
            else:
                rendered = text
        parts.append(f"{key}={rendered}")
    return " ".join(parts)


class _HuaxiaFormatter(logging.Formatter):
    def format(self, record):
        ts = self.formatTime(record, "%Y-%m-%d %H:%M:%S")
        ms = int(record.msecs)
        subsystem = getattr(record, "subsystem", record.name.split(".")[-1].upper())
        thread_name = record.threadName
        return f"{ts}.{ms:03d} [{record.levelname}] [pid:{record.process}/{thread_name}] [{subsystem}] {record.getMessage()}"


def get_logger(subsystem):
    base = logging.getLogger("huaxia")
    if not base.handlers:
        base.addHandler(logging.NullHandler())
    return logging.getLogger(f"huaxia.{subsystem.lower()}")


def log_event(_subsystem, _level, _event, /, **fields):
    logger = get_logger(_subsystem)
    if not logger.isEnabledFor(_level):
        return
    kv = format_kv(fields)
    msg = f"{_event} | {kv}" if kv else _event
    logger.log(_level, msg, extra={"subsystem": _subsystem.upper()})


def log_debug(_subsystem, _event, /, **fields):
    log_event(_subsystem, logging.DEBUG, _event, **fields)


def log_info(_subsystem, _event, /, **fields):
    log_event(_subsystem, logging.INFO, _event, **fields)


def log_warn(_subsystem, _event, /, **fields):
    log_event(_subsystem, logging.WARNING, _event, **fields)


def log_error(_subsystem, _event, /, **fields):
    log_event(_subsystem, logging.ERROR, _event, **fields)


def resolve_log_dir(default_root=None):
    configured = os.environ.get("LOG_DIR", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    if default_root is not None:
        return (Path(default_root).resolve() / "logs")
    return (Path(__file__).resolve().parents[1] / "logs")


def setup_logging(component="receiver", default_root=None, force=False):
    """Configure console (stderr) + rotating file logs (component.log & error.log)."""
    global _CONFIGURED
    with _LOCK:
        root_logger = logging.getLogger("huaxia")
        if _CONFIGURED and not force:
            return resolve_log_dir(default_root)
        level_name = os.environ.get("LOG_LEVEL", "INFO").strip().upper()
        level = getattr(logging, level_name, logging.INFO)
        if not isinstance(level, int):
            level = logging.INFO
        root_logger.setLevel(level)
        root_logger.propagate = False
        for handler in list(root_logger.handlers):
            root_logger.removeHandler(handler)
            try:
                handler.close()
            except Exception:
                pass

        formatter = _HuaxiaFormatter()
        if _env_bool("LOG_CONSOLE", default=True):
            console = logging.StreamHandler(sys.stderr)
            console.setLevel(level)
            console.setFormatter(formatter)
            root_logger.addHandler(console)

        log_dir = resolve_log_dir(default_root)
        max_bytes = _env_int("LOG_MAX_MB", 50, 1, 1024) * 1024 * 1024
        backups = _env_int("LOG_BACKUP_COUNT", 10, 1, 100)
        file_logging_ok = False
        file_error = None
        if _env_bool("LOG_TO_FILE", default=True):
            try:
                log_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                main_file = log_dir / f"{component}.log"
                err_file = log_dir / "error.log"
                fh = RotatingFileHandler(main_file, maxBytes=max_bytes, backupCount=backups, encoding="utf-8")
                fh.setLevel(level)
                fh.setFormatter(formatter)
                root_logger.addHandler(fh)

                eh = RotatingFileHandler(err_file, maxBytes=max_bytes, backupCount=backups, encoding="utf-8")
                eh.setLevel(logging.WARNING)
                eh.setFormatter(formatter)
                root_logger.addHandler(eh)
                file_logging_ok = True
            except OSError as exc:
                file_error = type(exc).__name__

        if not root_logger.handlers:
            root_logger.addHandler(logging.NullHandler())

        _CONFIGURED = True
        log_info(
            "LIFECYCLE",
            "logging_initialized",
            component=component,
            level=logging.getLevelName(level),
            log_dir=str(log_dir) if file_logging_ok else "stderr_only",
            max_mb=max_bytes // (1024 * 1024),
            backups=backups,
            file_error=file_error,
        )
        return log_dir
