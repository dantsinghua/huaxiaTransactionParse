"""Read literal configuration values. The caller's environment takes precedence."""
import os
import re
from pathlib import Path


def _parse_value(raw_val: str, lineno: int) -> str:
    v_lstrip = raw_val.lstrip()
    if not v_lstrip or v_lstrip.startswith("#"):
        return ""
    if v_lstrip.startswith('"'):
        buf = []
        i = 1
        closed = False
        while i < len(v_lstrip):
            ch = v_lstrip[i]
            if ch == "\\":
                if i + 1 >= len(v_lstrip):
                    raise ValueError(f"CONFIG_INVALID_LINE_{lineno}")
                nxt = v_lstrip[i + 1]
                if nxt == '"':
                    buf.append('"')
                elif nxt == "\\":
                    buf.append("\\")
                elif nxt == "n":
                    buf.append("\n")
                elif nxt == "r":
                    buf.append("\r")
                elif nxt == "t":
                    buf.append("\t")
                else:
                    buf.append("\\")
                    buf.append(nxt)
                i += 2
                continue
            if ch == '"':
                closed = True
                break
            buf.append(ch)
            i += 1
        if not closed:
            raise ValueError(f"CONFIG_INVALID_LINE_{lineno}")
        tail = v_lstrip[i + 1 :]
        if tail.strip() and not tail.lstrip().startswith("#"):
            raise ValueError(f"CONFIG_INVALID_LINE_{lineno}")
        return "".join(buf)
    if v_lstrip.startswith("'"):
        end_idx = v_lstrip.find("'", 1)
        if end_idx < 1:
            raise ValueError(f"CONFIG_INVALID_LINE_{lineno}")
        tail = v_lstrip[end_idx + 1 :]
        if tail.strip() and not tail.lstrip().startswith("#"):
            raise ValueError(f"CONFIG_INVALID_LINE_{lineno}")
        return v_lstrip[1:end_idx]
    m_cmt = re.search(r"\s+#", v_lstrip)
    if m_cmt:
        v_lstrip = v_lstrip[: m_cmt.start()]
    return v_lstrip.rstrip()


def load_env(path):
    path = Path(path)
    if not path.exists():
        return
    seen = set()
    for lineno, raw in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        name, sep, raw_value = raw.partition("=")
        name = name.strip()
        if not sep or not re.fullmatch(r"[A-Z][A-Z0-9_]*", name) or name in seen:
            raise ValueError(f"CONFIG_INVALID_LINE_{lineno}")
        seen.add(name)
        value = _parse_value(raw_value, lineno)
        os.environ.setdefault(name, value)
