"""五类大模型能力档位策略（off / shadow / assist）及运行时热切换 PolicyStore。"""
from __future__ import annotations

import dataclasses
import datetime as _dt
import json
import os
import threading
from pathlib import Path
from typing import Any, Mapping

from .errors import ContractError

POLICY_CATEGORIES: tuple[str, ...] = (
    'residual_slots',
    'speech_act',
    'quote_residual',
    'vision',
    'review',
)
POLICY_MODES: tuple[str, ...] = ('off', 'shadow', 'assist')
_MODE_RANK: dict[str, int] = {'off': 0, 'shadow': 1, 'assist': 2}


def validate_policy_dict(modes: Mapping[str, Any]) -> dict[str, str]:
    if not isinstance(modes, Mapping):
        raise ContractError('INVALID_POLICY_OVERRIDE', 'llm_policy must be an object')
    clean: dict[str, str] = {}
    for k, v in modes.items():
        cat = str(k).strip().lower()
        if cat not in POLICY_CATEGORIES:
            raise ContractError('INVALID_POLICY_OVERRIDE', f'unknown policy category: {k}')
        mode = str(v).strip().lower()
        if mode not in POLICY_MODES:
            raise ContractError('INVALID_POLICY_OVERRIDE', f'invalid policy mode for {cat}: {v}')
        clean[cat] = mode
    return clean


@dataclasses.dataclass(frozen=True)
class LlmPolicy:
    residual_slots: str = 'shadow'
    speech_act: str = 'shadow'
    quote_residual: str = 'shadow'
    vision: str = 'off'
    review: str = 'off'

    def __post_init__(self) -> None:
        for cat in POLICY_CATEGORIES:
            val = str(getattr(self, cat)).strip().lower()
            if val not in POLICY_MODES:
                raise ContractError('INVALID_POLICY_OVERRIDE', f'invalid mode {val!r} for {cat}')
            object.__setattr__(self, cat, val)

    @classmethod
    def all_off(cls) -> 'LlmPolicy':
        return cls(residual_slots='off', speech_act='off', quote_residual='off', vision='off', review='off')

    @classmethod
    def from_dict(cls, modes: Mapping[str, Any] | str, *, base: 'LlmPolicy | None' = None) -> 'LlmPolicy':
        seed = (base or cls()).to_dict()
        if isinstance(modes, str):
            m = modes.strip().lower()
            if m not in POLICY_MODES:
                raise ContractError('INVALID_POLICY_OVERRIDE', f'invalid policy mode: {modes}')
            return cls(**{c: m for c in POLICY_CATEGORIES})
        clean = validate_policy_dict(modes)
        seed.update(clean)
        return cls(**seed)

    def mode(self, category: str) -> str:
        if category not in POLICY_CATEGORIES:
            raise KeyError(category)
        return str(getattr(self, category))

    def to_dict(self) -> dict[str, str]:
        return {c: getattr(self, c) for c in POLICY_CATEGORIES}

    def apply_request_override(self, override: Mapping[str, Any] | None) -> 'LlmPolicy':
        """请求级覆盖只允许降级（assist -> shadow -> off），不允许越过服务端上限升档。"""
        if not override:
            return self
        clean = validate_policy_dict(override)
        merged = self.to_dict()
        for cat, req_mode in clean.items():
            srv_mode = merged[cat]
            if _MODE_RANK[req_mode] <= _MODE_RANK[srv_mode]:
                merged[cat] = req_mode
        return LlmPolicy(**merged)

    def mask_unconfigured(self, configured_categories: set[str], *, kill_switch: bool = False) -> 'LlmPolicy':
        if kill_switch:
            return LlmPolicy.all_off()
        merged = self.to_dict()
        for cat in POLICY_CATEGORIES:
            if cat not in configured_categories:
                merged[cat] = 'off'
        return LlmPolicy(**merged)

    def summary_tag(self) -> str:
        vals = set(self.to_dict().values())
        if vals == {'off'}:
            return 'rules'
        if 'assist' in vals:
            return 'assist'
        return 'shadow'


class PolicyStore:
    """线程安全的运行时策略存储，支持版本号递增、变更审计日志与可选原子落盘。"""

    def __init__(
        self,
        initial: LlmPolicy | None = None,
        persist_path: str | Path | None = None,
        *,
        kill_switch: bool = False,
    ) -> None:
        self._lock = threading.RLock()
        self._kill_switch = bool(kill_switch)
        self._policy = LlmPolicy.all_off() if self._kill_switch else (initial or LlmPolicy())
        self._persist_path = Path(persist_path) if persist_path else None
        self._version = 1
        self._history: list[dict[str, Any]] = []
        if self._persist_path and self._persist_path.is_file() and not self._kill_switch:
            try:
                loaded = json.loads(self._persist_path.read_text(encoding='utf-8'))
                if isinstance(loaded, dict) and isinstance(loaded.get('llm_policy'), dict):
                    self._policy = LlmPolicy.from_dict(loaded['llm_policy'], base=self._policy)
                    self._version = max(1, int(loaded.get('version') or 1))
            except Exception:  # noqa: BLE001
                pass

    @property
    def version(self) -> int:
        with self._lock:
            return self._version

    @property
    def kill_switch(self) -> bool:
        return self._kill_switch

    def snapshot(self) -> LlmPolicy:
        with self._lock:
            return LlmPolicy.all_off() if self._kill_switch else self._policy

    def history(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._history)

    def _persist_locked(self) -> None:
        if not self._persist_path:
            return
        try:
            self._persist_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._persist_path.with_suffix(f'.tmp.{os.getpid()}')
            payload = {
                'version': self._version,
                'llm_policy': self._policy.to_dict(),
                'history': self._history[-50:],
            }
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
            os.replace(tmp, self._persist_path)
        except Exception:  # noqa: BLE001
            pass

    def update(self, changes: Mapping[str, Any], *, actor: str = 'admin', reason: str = '') -> LlmPolicy:
        clean = validate_policy_dict(changes)
        with self._lock:
            if self._kill_switch and any(v != 'off' for v in clean.values()):
                raise ContractError('KILL_SWITCH_ACTIVE', 'LLM_POLICY_ALL=off kill switch is active; cannot upgrade policy')
            before = self._policy.to_dict()
            self._policy = LlmPolicy.from_dict(clean, base=self._policy)
            if self._kill_switch:
                self._policy = LlmPolicy.all_off()
            self._version += 1
            self._history.append({
                'version': self._version,
                'actor': str(actor or 'admin'),
                'reason': str(reason or ''),
                'before': before,
                'after': self._policy.to_dict(),
                'updated_at': _dt.datetime.now(_dt.timezone.utc).isoformat(),
            })
            self._persist_locked()
            return self._policy

    def demote(self, category: str, *, actor: str = 'guard', reason: str = '') -> LlmPolicy:
        cat = str(category).strip().lower()
        if cat not in POLICY_CATEGORIES:
            raise ContractError('INVALID_POLICY_OVERRIDE', f'unknown policy category: {category}')
        with self._lock:
            cur = self._policy.mode(cat)
            target = 'shadow' if cur == 'assist' else cur
            return self.update({cat: target}, actor=actor, reason=reason)

    def to_status_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                'version': self._version,
                'kill_switch': self._kill_switch,
                'llm_policy': self.snapshot().to_dict(),
                'history': list(self._history[-20:]),
            }
