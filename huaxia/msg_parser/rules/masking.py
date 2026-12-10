"""已消费 Token 的占位符遮罩，严格满足 fa_residual.schema.json 的占位符格式约束。"""
from __future__ import annotations

from typing import Any, Iterable

_KIND_TO_PREFIX: dict[str, str] = {
    'bond': 'BOND',
    'bond_code': 'BOND',
    'bond_name': 'BOND',
    'yield': 'YIELD',
    'yield_shorthand': 'YIELD',
    'valuation_bp': 'YIELD',
    'net_price': 'YIELD',
    'volume': 'QTY',
    'qty': 'QTY',
    'direction': 'DIR',
    'dir': 'DIR',
    'exercise': 'DIR',
    'settlement': 'DATE',
    'date': 'DATE',
    'time': 'DATE',
    'tenor': 'DATE',
    'account': 'ACCT',
    'acct': 'ACCT',
    'institution': 'INST',
    'inst': 'INST',
    'broker': 'INST',
}


def _prefix_for_kind(kind: Any) -> str:
    k = str(getattr(kind, 'value', kind) or '').strip().lower()
    if k in _KIND_TO_PREFIX:
        return _KIND_TO_PREFIX[k]
    for sub, pref in _KIND_TO_PREFIX.items():
        if sub in k:
            return pref
    return 'NUM'


def mask_residual_with_tokens(text: str, consumed: Iterable[Any]) -> tuple[str, list[dict[str, str]]]:
    """把已消费区间按不重叠顺序替换为 `{BOND1}` / `{YIELD1}` 等 schema 合法占位符，并返回 masked_tokens 清单。"""
    if not text:
        return '', []
    items: list[tuple[int, int, str]] = []
    n = len(text)
    for tok in consumed or ():
        if isinstance(tok, dict):
            s = tok.get('start')
            e = tok.get('end')
            k = tok.get('kind')
        else:
            s = getattr(tok, 'start', None)
            e = getattr(tok, 'end', None)
            k = getattr(tok, 'kind', None)
        if s is None or e is None:
            continue
        si, ei = max(0, int(s)), min(n, int(e))
        if si < ei:
            items.append((si, ei, str(getattr(k, 'value', k) or 'num')))

    if not items:
        return text, []

    # 先按起点升序、跨度降序去重合并重叠区间，保证替换下标永不错位
    items.sort(key=lambda x: (x[0], -(x[1] - x[0])))
    non_overlapping: list[tuple[int, int, str]] = []
    cur_end = -1
    for si, ei, kind_str in items:
        if si < cur_end:
            continue
        non_overlapping.append((si, ei, kind_str))
        cur_end = ei

    counters: dict[str, int] = {}
    assigned: list[tuple[int, int, str, str]] = []
    masked_tokens: list[dict[str, str]] = []
    for si, ei, kind_str in non_overlapping:
        pref = _prefix_for_kind(kind_str)
        idx = counters.get(pref, 0) + 1
        counters[pref] = idx
        ph = f'{{{pref}{idx}}}' if idx < 10 else f'{{{pref}}}'
        assigned.append((si, ei, ph, kind_str))
        masked_tokens.append({'ph': ph, 'kind': kind_str})

    out = text
    for si, ei, ph, _k in reversed(assigned):
        out = out[:si] + ph + out[ei:]
    return out, masked_tokens


def mask_residual(text: str, consumed: Iterable[Any]) -> str:
    """只返回遮罩后的残余文本字符串。"""
    masked, _ = mask_residual_with_tokens(text, consumed)
    return masked
