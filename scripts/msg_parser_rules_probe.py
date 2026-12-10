#!/usr/bin/env python3
"""msg_parser 规则层改造探针（只读，不改生产代码）。

用途：
  1. 按工作簿2 基准集（datasets/spot_bond/badcase_benchmark_v2.json）的会话段，逐轮重放 231 轮，
     记录当前离线规则引擎（huaxia.spot_bond_context.process_spot_message）的实际输出；
  2. 对 R1–R8 设计文档引用的代表性 Bad Case 输出逐字段证据（意图、门闩、归属、主询价单槽位、快路径判定）；
  3. 对 S01–S20 格式化行情（04 号文档 §1.2 原文）分别以 sent / received 两种角色在空会话中解析，
     统计 quotes / inquiries 数量与关键字段（S13/S14/S15/S16/S17 为重点）；
  4. 一组针对单点规则的微型探针（R66 在位数字、R223 小写 ref、B1~B5 拍板词、“不动了”等）。

注意：本脚本的逐字段判定只是“探针级”近似（只看 field_constraints 中 set/keep 两类约束、
只看本轮主询价单），权威打分以 eval-harness 的 scripts/eval_spot_badcase.py 为准。

运行（WSL）：
  /home/anlin/.venvs/huaxia/bin/python scripts/msg_parser_rules_probe.py
输出：
  outputs/msg_parser_rules_probe/turns_231.jsonl      逐轮原始证据
  outputs/msg_parser_rules_probe/badcase_probe.json   136 条探针判定 + 与基准集 now_offline 的漂移
  outputs/msg_parser_rules_probe/formatted_samples.json  S01–S20 双角色结果
  outputs/msg_parser_rules_probe/micro_probes.json    单点规则微型探针
  outputs/msg_parser_rules_probe/probe_report.md      人读摘要（代表性用例证据表）
"""
from __future__ import annotations

import copy
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from huaxia.spot_bond_context import process_spot_message  # noqa: E402

BENCH = ROOT / 'datasets' / 'spot_bond' / 'badcase_benchmark_v2.json'
DOC04 = ROOT / 'docs' / '现券BadCase调研与修复文档' / '04-工作簿2全量BadCase与18段格式化行情对照台账.md'
OUT = ROOT / 'outputs' / 'msg_parser_rules_probe'

SLOT_FIELDS = (
    'bond_code', 'market', 'bond_name', 'our_direction', 'yield_pct', 'counter_yield_pct',
    'volume_wan', 'counter_volume_wan', 'filled_volume_wan',
)

# 设计文档引用的代表性用例（按修复点分组）
REPRESENTATIVE = {
    'R1 简称/券码遮罩': ['R173', 'R174', 'R228', 'R230', 'R234', 'R192', 'R194'],
    'R2 格式化行情指纹': ['R188', 'R224', 'R28', 'R62', 'R133'],
    'R3 我方纯行情只读': ['R28', 'R29', 'R30', 'R62', 'R63', 'R64', 'R65'],
    'R4 对手行情双键匹配/单侧更新': ['R8', 'R16', 'R172', 'R174', 'R214'],
    'R5 行情+尾句/给你2k': ['R34', 'R35', 'R36', 'R39', 'R42', 'R43'],
    'R6 发言方单侧写槽': ['R43', 'R45', 'R161', 'R164', 'R194', 'R209', 'R210', 'R220', 'R234'],
    'R7 拍板引擎/不动了': ['R120', 'R121', 'R124', 'R125', 'R185', 'R186', 'R211', 'R212', 'R217', 'R236'],
    'R8 焦点退栈/ACK/ref/估值BP': ['R9', 'R10', 'R14', 'R66', 'R136', 'R140', 'R165', 'R166', 'R223', 'R36', 'R39'],
}


def _num_eq(a, b) -> bool:
    if a is None or b is None:
        return a is None and b is None
    try:
        return abs(float(a) - float(b)) < 1e-6
    except (TypeError, ValueError):
        return str(a).split('.')[0].strip().upper() == str(b).split('.')[0].strip().upper()


def _field_eq(field: str, actual, expected) -> bool:
    if field in ('bond_code',):
        if expected is None:
            return actual in (None, '')
        return str(actual or '').split('.')[0] == str(expected).split('.')[0]
    if field in ('bond_name', 'our_direction', 'market'):
        if expected is None:
            return actual in (None, '')
        return str(actual or '') == str(expected)
    return _num_eq(actual, expected)


def _segments(turns: list[dict]) -> list[list[dict]]:
    """按 excel_row 断层切分会话段（与 01 号文档 §1.1 口径一致）。"""
    segs: list[list[dict]] = []
    cur: list[dict] = []
    prev_row = None
    for t in turns:
        if prev_row is not None and t['excel_row'] != prev_row + 1:
            segs.append(cur)
            cur = []
        cur.append(t)
        prev_row = t['excel_row']
    if cur:
        segs.append(cur)
    return segs


def _pick_primary_inquiry(out: dict) -> dict | None:
    state = out['state']
    by_id = {i['inquiry_id']: i for i in state.get('inquiries', [])}
    tids = out['message_analysis'].get('target_inquiry_ids') or []
    for iid in reversed(tids):
        if iid in by_id:
            return by_id[iid]
    fid = state.get('focus_inquiry_id')
    if fid and fid in by_id:
        return by_id[fid]
    # 没有焦点：取最近更新的未结案询价
    act = [i for i in state.get('inquiries', []) if i.get('status') not in ('cancelled', 'expired')]
    return act[-1] if act else None


def _turn_record(t: dict, out: dict, prev_primary: dict | None) -> dict:
    ma = out['message_analysis']
    prim = _pick_primary_inquiry(out)
    st = out['state']
    return {
        'id': t['id'],
        'excel_row': t['excel_row'],
        'direction': t['direction'],
        'raw_text': t['raw_text'],
        'intents': out['message_intents'],
        'gate_reasons': ma.get('gate_reasons'),
        'needs_llm_fallback': ma.get('needs_llm_fallback'),
        'llm_patch_allowed': ma.get('llm_patch_allowed'),
        'attribution_level': ma.get('attribution_level'),
        'attribution_reason': (ma.get('attribution_reason') or '')[:240],
        'target_inquiry_ids': ma.get('target_inquiry_ids'),
        'target_quote_ids': ma.get('target_quote_ids'),
        'shorthands': [
            {k: s.get(k) for k in ('raw_token', 'kind', 'resolved_value', 'anchor_yield_pct')}
            for s in ma.get('shorthand_recognitions') or []
        ],
        'issues': [i.get('code') for i in out.get('issues') or []],
        'focus_inquiry_id': st.get('focus_inquiry_id'),
        'active_inquiry_count': len([i for i in st.get('inquiries', []) if i.get('status') not in ('cancelled', 'expired', 'filled')]),
        'quote_count_in_message': len(out.get('quote_results') or []),
        'deal_count_in_message': len(out.get('deal_results') or []),
        'new_inquiry_ids': [
            i['inquiry_id'] for i in st.get('inquiries', []) if i.get('created_message_id') == t['id']
        ],
        'primary_inquiry': None if prim is None else {
            'inquiry_id': prim['inquiry_id'],
            'status': prim.get('status'),
            **{k: prim['fields'].get(k) for k in SLOT_FIELDS},
        },
        'inquiries_snapshot': [
            {
                'id': i['inquiry_id'].rsplit('-', 1)[-1], 'st': i.get('status'),
                'name': i['fields'].get('bond_name'), 'code': i['fields'].get('bond_code'),
                'dir': i['fields'].get('our_direction'), 'y': i['fields'].get('yield_pct'),
                'cy': i['fields'].get('counter_yield_pct'), 'v': i['fields'].get('volume_wan'),
                'cv': i['fields'].get('counter_volume_wan'),
            }
            for i in st.get('inquiries', []) if i.get('status') not in ('cancelled', 'expired')
        ][-6:],
        'focus_stack_hint': st.get('focus_inquiry_id'),
    }


def replay_231(bench: dict) -> dict[str, dict]:
    recs: dict[str, dict] = {}
    for si, seg in enumerate(_segments(bench['full_231_turns']), 1):
        state = None
        prev_primary = None
        for t in seg:
            msg = {
                'message_id': t['id'],
                'conversation_id': f'wb2-seg{si}',
                'message_direction': t['direction'],
                'sender_id': 'our' if t['direction'] == 'sent' else 'counter',
                'counterparty_name': '对手经纪商',
                'raw_text': t['raw_text'],
            }
            out = process_spot_message(msg, state)
            state = out['state']
            rec = _turn_record(t, out, prev_primary)
            rec['segment'] = si
            recs[t['id']] = rec
            prev_primary = rec['primary_inquiry']
    return recs


_NOTE_SKIP = object()


def _note_value(field: str, note: str):
    """把人工批注首行解析成期望值：'空'/'为空' -> None；数字 -> float；bid/ofr -> 方向；其余跳过。"""
    first = str(note or '').strip().splitlines()[0].strip() if str(note or '').strip() else ''
    if not first:
        return _NOTE_SKIP
    if first in ('空', '为空', '应为空') or first.startswith('空'):
        return None
    if field == 'our_direction':
        low = first.lower()
        if low.startswith('bid'):
            return 'bid'
        if low.startswith('ofr') or low.startswith('offer'):
            return 'ofr'
        return _NOTE_SKIP
    if field in ('yield_pct', 'counter_yield_pct', 'volume_wan', 'counter_volume_wan', 'filled_volume_wan'):
        m = re.fullmatch(r'(\d+(?:\.\d+)?)', first)
        return float(m.group(1)) if m else _NOTE_SKIP
    return _NOTE_SKIP


JUDGED_FIELDS = ('our_direction', 'yield_pct', 'counter_yield_pct', 'volume_wan', 'counter_volume_wan', 'filled_volume_wan', 'bond_code')


def judge_badcases(bench: dict, recs: dict[str, dict]) -> list[dict]:
    rows = []
    order = [t['id'] for t in bench['full_231_turns']]
    for bc in bench['bad_cases_136']:
        rid = bc['id']
        rec = recs[rid]
        prev = recs.get(order[order.index(rid) - 1]) if order.index(rid) > 0 else None
        es = bc['expected_structured']
        prim = rec['primary_inquiry'] or {}
        prev_prim = (prev or {}).get('primary_inquiry') or {}
        fails = []
        checked = 0
        if es['kind'] in ('single', 'single_deal'):
            for fc in es.get('field_constraints', []):
                f = fc['field']
                if f not in JUDGED_FIELDS:
                    continue
                if fc['op'] == 'note':
                    ev = _note_value(f, fc.get('note'))
                    if ev is _NOTE_SKIP:
                        continue
                    checked += 1
                    if not _field_eq(f, prim.get(f), ev):
                        fails.append({'field': f, 'op': 'note', 'expected': ev, 'actual': prim.get(f)})
                    continue
                if fc['op'] == 'set':
                    checked += 1
                    if not _field_eq(f, prim.get(f), fc.get('value')):
                        fails.append({'field': f, 'op': 'set', 'expected': fc.get('value'), 'actual': prim.get(f)})
                elif fc['op'] == 'keep':
                    checked += 1
                    # keep：保持上一轮（同一询价单）的值
                    if prev_prim.get('inquiry_id') == prim.get('inquiry_id'):
                        if not _field_eq(f, prim.get(f), prev_prim.get(f)):
                            fails.append({'field': f, 'op': 'keep', 'expected': prev_prim.get(f), 'actual': prim.get(f)})
        else:
            checked += 1
            exp_n = es.get('inquiry_count') if es['kind'] == 'multi_inquiry' else es.get('deal_count')
            act_n = len(rec['new_inquiry_ids']) if es['kind'] == 'multi_inquiry' else rec['deal_count_in_message']
            if exp_n != act_n:
                fails.append({'field': es['kind'], 'op': 'count', 'expected': exp_n, 'actual': act_n})
        # 与基准集 now_offline 快照的漂移（判断近期代码是否改变了行为）
        drift = []
        no = bc.get('now_offline') or {}
        multi_snapshot = ',' in str(no.get('bond_name') or '')
        for f in ('yield_pct', 'counter_yield_pct', 'volume_wan', 'counter_volume_wan', 'our_direction', 'bond_name'):
            if multi_snapshot:
                break
            if f in no and not _field_eq(f, prim.get(f), no.get(f)):
                drift.append({'field': f, 'bench_now_offline': no.get(f), 'current': prim.get(f)})
        rows.append({
            'id': rid,
            'primary_type': bc['primary_type'],
            'speaker': bc['speaker'],
            'raw_text': bc['raw_text'][:160],
            'annotator_notes': bc.get('annotator_notes'),
            'bench_offline_pass': bc.get('offline_pass'),
            'bench_live_pass': bc.get('live_dify_pass'),
            'probe_pass': not fails,
            'probe_checked': checked,
            'probe_fails': fails,
            'drift_vs_bench_now_offline': drift,
            'current': rec,
        })
    return rows


def load_formatted_samples() -> dict[str, str]:
    text = DOC04.read_text(encoding='utf-8')
    samples = {}
    for m in re.finditer(r'#### `(S\d\d)`[^\n]*\n```text\n(.*?)\n```', text, re.S):
        samples[m.group(1)] = m.group(2)
    return samples


def probe_formatted(samples: dict[str, str]) -> dict:
    res = {}
    for sid, raw in samples.items():
        res[sid] = {}
        for role in ('sent', 'received'):
            msg = {
                'message_id': f'{sid}-{role}', 'conversation_id': f'fmt-{sid}-{role}',
                'message_direction': role, 'sender_id': role, 'counterparty_name': '对手经纪商', 'raw_text': raw,
            }
            out = process_spot_message(msg, None)
            st = out['state']
            inqs = [i for i in st.get('inquiries', [])]
            quotes = [q for q in st.get('quotes', [])]
            res[sid][role] = {
                'intents': out['message_intents'],
                'needs_llm_fallback': out['message_analysis'].get('needs_llm_fallback'),
                'quote_count': len(quotes),
                'inquiry_count': len(inqs),
                'quotes': [
                    {k: q['fields'].get(k) for k in ('bond_code', 'bond_name', 'quote_side', 'bid_yield_pct', 'ofr_yield_pct', 'bid_volume_wan', 'ofr_volume_wan', 'valuation_cnbd')}
                    for q in quotes
                ][:40],
                'inquiries': [
                    {'inquiry_id': i['inquiry_id'], 'status': i.get('status'), **{k: i['fields'].get(k) for k in SLOT_FIELDS}}
                    for i in inqs
                ][:40],
                'attribution_reason': (out['message_analysis'].get('attribution_reason') or '')[:240],
            }
    return res


def _run_seq(seq: list[tuple[str, str]], conv: str) -> list[dict]:
    state = None
    rows = []
    for idx, (role, raw) in enumerate(seq, 1):
        t = {'id': f'{conv}-{idx}', 'excel_row': idx, 'direction': role, 'raw_text': raw}
        msg = {
            'message_id': t['id'], 'conversation_id': conv, 'message_direction': role,
            'sender_id': role, 'counterparty_name': '对手经纪商', 'raw_text': raw,
        }
        out = process_spot_message(msg, state)
        state = out['state']
        rows.append(_turn_record(t, out, None))
    return rows


MICRO = {
    # R66：在位数字不应挂询价
    'ack_digits_target': [('sent', '24镇城03 2.01 bid 3000'), ('received', '1')],
    # R223：小写 ref 撤单
    'lower_ref_cancel': [('sent', '24镇城03 2.01 bid 3000'), ('received', '满了 ref')],
    # B1 “都要了”/“点吧”
    'b1_dou_yao_le': [('sent', '24镇城03 2.01 bid'), ('received', '2.02 2000'), ('sent', '都要了')],
    'b1_dian_ba': [('sent', '24镇城03 2.01 bid'), ('received', '2.02 2000'), ('sent', '点吧')],
    # B3 对手“点”、“我点2k”
    'b3_counter_dian': [('sent', '24镇城03 2.02 bid 5000'), ('received', '点')],
    'b5_broker_hit_2k': [('sent', '24镇城03 2.01 bid'), ('received', '2.02 3000'), ('received', '我点2k')],
    # B4 “可以” 双向门控
    'b4_keyi_after_counter': [('sent', '24镇城03 2.01 bid'), ('received', '2.02 5000'), ('sent', '可以')],
    # “不动了”回退 firm_counter_yield_pct
    'hold_budongle': [('sent', '24镇城03 2.01 bid'), ('received', '2.05 2000'), ('sent', '2.03?'), ('received', '2.04'), ('received', '不动了')],
    # 铁律1：对手单报量不得填我方空量
    'counter_vol_only': [('sent', '24镇城03 2.01 bid'), ('received', '给1800w')],
    # 铁律2：对手单报量不得用我方价覆盖对手价
    'counter_vol_keeps_counter_y': [('sent', '24镇城03 2.455 bid'), ('received', '2.46 有'), ('received', '2k')],
    # 估值+BP 四舍五入
    'valuation_bp_round': [('received', '1.5Y 254939.SH 24镇城03 --/2.01* --/3000 中债估值:2.2306 私募'), ('sent', '估值+3 bid 2000')],
    # 疑问句门闩（已修）
    'question_gate': [('sent', '24镇城03 2.01 bid 3000'), ('received', '2.05能不能做？')],
    # “我要”→bid（已修）
    'wo_yao_bid': [('sent', '24镇城03 我要 2.01 3000')],
}


def probe_micro() -> dict:
    return {k: _run_seq(v, f'micro-{k}') for k, v in MICRO.items()}


def _fmt_prim(p: dict | None) -> str:
    if not p:
        return '—'
    return (
        f"{p.get('bond_name') or p.get('bond_code')} dir={p.get('our_direction')} "
        f"y={p.get('yield_pct')} cy={p.get('counter_yield_pct')} v={p.get('volume_wan')} cv={p.get('counter_volume_wan')} "
        f"st={p.get('status')}"
    )


def write_report(rows: list[dict], fmt: dict, micro: dict, recs: dict) -> str:
    by_id = {r['id']: r for r in rows}
    n_pass = sum(1 for r in rows if r['probe_pass'])
    n_bench = sum(1 for r in rows if r['bench_offline_pass'])
    agree = sum(1 for r in rows if r['probe_pass'] == bool(r['bench_offline_pass']))
    drift_ids = [r['id'] for r in rows if r['drift_vs_bench_now_offline']]
    lines = ['# msg_parser 规则层探针报告', '',
             f'- 136 条探针判定通过：**{n_pass}**（基准集记录离线通过 {n_bench}）；探针与基准 offline_pass 一致 {agree}/136。',
             f'- 当前输出与基准集 `now_offline` 快照存在字段漂移的用例：{len(drift_ids)} 条 {drift_ids[:40]}',
             '- 探针判定只看 field_constraints 的 set/keep 与本轮主询价单，权威口径以 eval-harness 为准。', '']
    lines.append('## 代表性用例证据')
    for grp, ids in REPRESENTATIVE.items():
        lines.append(f'\n### {grp}\n')
        lines.append('| 用例 | 发言 | 原文(截断) | 意图 / 门闩 | 快路径 | 主询价单(当前) | 探针 | 失败字段 |')
        lines.append('| --- | --- | --- | --- | --- | --- | --- | --- |')
        for rid in ids:
            r = by_id.get(rid)
            rec = r['current'] if r else recs.get(rid)
            if rec is None:
                continue
            raw = rec['raw_text'].replace('\n', '⏎').replace('|', '/')[:70]
            fails = ', '.join(f"{f['field']}:{f['actual']}≠{f['expected']}" for f in (r or {}).get('probe_fails', [])) if r else '（非 Bad Case）'
            lines.append(
                f"| {rid} | {rec['direction']} | {raw} | {rec['intents']} / {rec['gate_reasons']} | "
                f"{'LLM' if rec['needs_llm_fallback'] else 'fast'} | {_fmt_prim(rec['primary_inquiry'])} | "
                f"{'✅' if (r and r['probe_pass']) else ('❌' if r else '—')} | {fails} |"
            )
    lines.append('\n## 格式化行情 S01–S20（空会话，sent / received）\n')
    lines.append('| 样例 | sent: quotes / inq / 意图 | received: quotes / inq / 意图 |')
    lines.append('| --- | --- | --- |')
    for sid, v in fmt.items():
        s, rcv = v['sent'], v['received']
        lines.append(f"| {sid} | {s['quote_count']} / {s['inquiry_count']} / {s['intents']} | {rcv['quote_count']} / {rcv['inquiry_count']} / {rcv['intents']} |")
    lines.append('\n## 单点规则微型探针（最后一轮主询价单）\n')
    lines.append('| 探针 | 最后一轮原文 | 意图 / 门闩 | target_inquiry_ids | 主询价单 |')
    lines.append('| --- | --- | --- | --- | --- |')
    for k, seq in micro.items():
        last = seq[-1]
        lines.append(f"| {k} | {last['raw_text']} | {last['intents']} / {last['gate_reasons']} | {last['target_inquiry_ids']} | {_fmt_prim(last['primary_inquiry'])} |")
    return '\n'.join(lines) + '\n'


# ---------------------------------------------------------------------------
# 1138 条真实语料影响面估算（--corpus）
# 只统计“当前引擎在哪些消息上会走到待改分支”，用于评估 R1–R8 的回归半径；不判对错。
# ---------------------------------------------------------------------------
CORPUS_RUNS = ROOT / 'outputs' / '现券语料跑批结果' / 'runs.jsonl'

B_CONFIRM_RE = re.compile(
    r'^(?:好的?[,，\s]*)?(?:给我[吧了呀啊呗ba~～]*|给偶[吧了呀~～]*|也给我[吧了~～]*|(?:这个|这只|全部|全|都|也)?(?:要了|收了)'
    r'|(?:全部|全|都)(?:要|收)|要|拿|拿了[吧呀~～]*|拿下|点|点吧|点了吧|点一下|点点|点了|我点了?|tkn|taken'
    r'|(?:全部|全|都)?给你[吧了呀啊呗~～]*|(?:出|卖)给你[吧了~～]*|gvn|given|我拿了?|来吧|干了|不行干了'
    r'|可以[的呀吧~～]*|也行|行[的吧呀~～]*|好[的滴嘞呀吧~～]*|ok+|没问题|成'
    r'|我点\s*\d+(?:\.\d+)?\s*(?:k|w|万)?)\s*[!！。.~～]*$',
    re.I,
)
HOLD_RE = re.compile(r'(?:真)?不动了|(?:ofr|bid|价格)坚持了|最低了|最高了|退不了|让不了', re.I)


def corpus_impact() -> int:
    import huaxia.spot_bond_context as sbc

    calls: dict[str, int] = {}
    orig_short = sbc._is_short_form_sent_quote
    orig_open = sbc._open_or_update_inquiry_from_sent_quote

    def short_wrap(q):
        r = orig_short(q)
        if r:
            calls['short_form'] = calls.get('short_form', 0) + 1
        return r

    def open_wrap(*a, **kw):
        caller = sys._getframe(1).f_code.co_name
        key = f'open_from_sent_quote@{caller}'
        calls[key] = calls.get(key, 0) + 1
        return orig_open(*a, **kw)

    sbc._is_short_form_sent_quote = short_wrap
    sbc._open_or_update_inquiry_from_sent_quote = open_wrap

    msgs = [json.loads(ln) for ln in CORPUS_RUNS.open(encoding='utf-8')]
    msgs.sort(key=lambda r: (r['conversation_id'], int(r.get('session_seq') or 0)))
    stats: dict[str, list[str]] = {}

    def hit(key: str, mid: str) -> None:
        stats.setdefault(key, []).append(mid)

    states: dict[str, dict | None] = {}
    for r in msgs:
        conv = r['conversation_id']
        prev_state = states.get(conv)
        before = {i['inquiry_id']: copy.deepcopy(i) for i in (prev_state or {}).get('inquiries', [])}
        msg = {
            'message_id': r['message_id'], 'conversation_id': conv, 'message_direction': r['message_direction'],
            'sender_id': r['message_direction'], 'counterparty_name': r.get('session_pair'), 'raw_text': r['raw_text'],
        }
        calls.clear()
        out = process_spot_message(msg, prev_state)
        states[conv] = out['state']
        mid = r['message_id']
        ma = out['message_analysis']
        intents = out['message_intents']
        raw = str(r['raw_text'] or '')
        is_sent = r['message_direction'] == 'sent'
        st = out['state']
        after = {i['inquiry_id']: i for i in st.get('inquiries', [])}
        created = [i for i in st.get('inquiries', []) if i.get('created_message_id') == mid]
        hit('needs_llm_fallback' if ma.get('needs_llm_fallback') else 'fast_path', mid)
        for g in ma.get('gate_reasons') or []:
            hit(f'gate:{g}', mid)
        # R2 / R3
        if calls.get('short_form'):
            hit('R2:sent_short_form_converted_msgs', mid)
        if calls.get('open_from_sent_quote@_ingest_market_quote'):
            hit('R3:sent_quote_auto_inquiry_msgs', mid)
            for i in created:
                qid = (i.get('related_quote_ids') or [None])[0]
                q = next((x for x in st.get('quotes', []) if x['quote_id'] == qid), None)
                if q is None:
                    continue
                side = q['fields'].get('quote_side')
                d = i['fields'].get('our_direction')
                if (side == 'bid' and d == 'ofr') or (side == 'ofr' and d == 'bid'):
                    hit('R2:sent_quote_direction_reversed_inquiries', mid)
                if q['fields'].get('bid_yield_pct') is None and q['fields'].get('ofr_yield_pct') is None and i['fields'].get('yield_pct') is not None:
                    hit('R3:valuation_used_as_yield_inquiries', mid)
        if calls.get('open_from_sent_quote@_process_utterance_text'):
            hit('R7:confirm_opened_from_quote_msgs', mid)
        # R4：对手行情与无码询价同名却未关联
        if not is_sent and out.get('quote_results') and 'COUNTER_QUOTE' not in intents:
            names = {re.sub(r'\s+|\([^()]*\)|BC$', '', str(q['fields'].get('bond_name') or '')) for q in out['quote_results']}
            for i in before.values():
                if i.get('status') in ('cancelled', 'expired', 'filled'):
                    continue
                nm = re.sub(r'\s+|\([^()]*\)|BC$', '', str(i['fields'].get('bond_name') or ''))
                if nm and nm in names and not i['fields'].get('bond_code'):
                    hit('R4:name_only_inquiry_missed_by_coded_quote', mid)
                    break
        # R5：对手行情 + 尾句给你/给我，未建单
        if not is_sent and len(out.get('quote_results') or []) == 1 and re.search(r'\n[^\n]*(?:给你|给我)', raw) and not created and not ma.get('target_inquiry_ids'):
            hit('R5:quote_plus_directed_tail_swallowed', mid)
        # R6：对手发言写我方槽 / 用我方价覆盖对手价
        if not is_sent and 'MATCH_CONFIRM' not in intents:
            for iid in ma.get('target_inquiry_ids') or []:
                b, a = before.get(iid), after.get(iid)
                if not b or not a:
                    continue
                bf, af = b['fields'], a['fields']
                if bf.get('yield_pct') is None and af.get('yield_pct') is not None:
                    hit('R6:counter_filled_our_yield', mid)
                if bf.get('volume_wan') is None and af.get('volume_wan') is not None:
                    hit('R6:counter_filled_our_volume', mid)
                if (
                    bf.get('counter_yield_pct') is not None and af.get('counter_yield_pct') == bf.get('yield_pct')
                    and af.get('counter_yield_pct') != bf.get('counter_yield_pct') and not re.search(r'\d\.\d', raw)
                ):
                    hit('R6:our_yield_overwrote_counter_yield', mid)
        # R7：拍板词、僵持回退
        core = re.sub(r'\[/(?:face|pic)/[^\]]+\]', '', raw).strip()
        if B_CONFIRM_RE.match(core):
            if 'MATCH_CONFIRM' in intents:
                hit('R7:confirm_word_already_confirmed', mid)
            else:
                hit(f"R7:confirm_word_not_confirmed:{'sent' if is_sent else 'received'}", mid)
        if HOLD_RE.search(core) and not re.search(r'\d', core):
            hit('R7:hold_phrase', mid)
        # R8
        if 'ACK_DIGITS' in (ma.get('gate_reasons') or []) and ma.get('target_inquiry_ids'):
            hit('R8:ack_digits_attached_target', mid)
        if 'ACK' in intents and ma.get('target_inquiry_ids'):
            hit('R8:ack_attached_target', mid)
        if re.search(r'(?<![A-Za-z])ref(?![A-Za-z!])', core, re.I) and 'CANCEL' not in intents:
            hit('R8:lowercase_ref_not_cancel', mid)
        if re.search(r'估值\s*[+-]\s*\d', core):
            hit('R8:valuation_bp_expr', mid)
        for iid in ma.get('target_inquiry_ids') or []:
            b = before.get(iid)
            if b and b.get('status') == 'filled' and ma.get('attribution_level') in ('L3_UNIQUE_ACTIVE', 'L5_TEMPORAL_FOCUS'):
                hit('R8:attached_to_filled_inquiry_by_focus', mid)
                break
        if raw.lstrip().startswith('[withdraw msg]') and ma.get('llm_patch_allowed'):
            hit('HAZARD:withdraw_llm_patch_allowed', mid)

    sbc._is_short_form_sent_quote = orig_short
    sbc._open_or_update_inquiry_from_sent_quote = orig_open
    OUT.mkdir(parents=True, exist_ok=True)
    summary = {k: {'count': len(v), 'samples': v[:12]} for k, v in sorted(stats.items())}
    summary['_total_messages'] = len(msgs)
    (OUT / 'corpus_1138_impact.json').write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding='utf-8')
    for k, v in sorted(stats.items()):
        print(f'{k}\t{len(v)}')
    print(f'total={len(msgs)}')
    return 0


# ---------------------------------------------------------------------------
# 内存补丁实验（--experiment）：不改任何文件，只在进程内对 spot_bond_context 源码做字符串替换，
# 量化“最小改法”对 136 条（探针口径）与 tests/ 现有用例的影响，作为设计文档“回归风险”的证据。
# ---------------------------------------------------------------------------
EXPERIMENT_PATCHES: dict[str, list[tuple[str, str]]] = {
    # R6 铁律1/2：删除对手发言跨侧填我方空槽；对手单报量时仅在 counter_yield 为空且含“给/可以”时才继承我方价
    'R6': [
        (
            "                        if has_done_tail or f.get('yield_pct') is None:\n                            f['yield_pct'] = yield_pct\n",
            "                        if has_done_tail:\n                            f['yield_pct'] = yield_pct\n",
        ),
        (
            "                        if yield_pct is None and f.get('yield_pct') is not None:\n                            f['counter_yield_pct'] = f['yield_pct']\n                        if has_done_tail or f.get('volume_wan') is None:\n",
            "                        if yield_pct is None and f.get('counter_yield_pct') is None and f.get('yield_pct') is not None and re.search(r'给|可以', ln):\n                            f['counter_yield_pct'] = f['yield_pct']\n                        if has_done_tail:\n",
        ),
    ],
    # R5：同消息行情尾句含“给你/给我”时不并入行情，放行到情况 C 定向建单
    'R5': [
        (
            "            and not re.search(r'你\\s*(?:bid|ofr)', ln, re.I)\n            and not has_done_tail\n        ):",
            "            and not re.search(r'你\\s*(?:bid|ofr)', ln, re.I)\n            and not has_done_tail\n            and not re.search(r'给你|给我', ln)\n        ):",
        ),
    ],
    # R2（最小近似）：我方单券、无斜杠/估值/票面/评级/经纪商的行，即使带期限也按我方单边询价处理（保留字面方向）
    'R2': [
        ("        and q.get('quote_side') in ('bid', 'ofr')\n        and not q.get('tenor_raw')\n", "        and q.get('quote_side') in ('bid', 'ofr')\n"),
    ],
    # R3：我方纯格式化行情不再自动建询价（口语尾句仍可经 same_message_anchor 建单）
    'R3': [
        ("    else:\n        # 我方直接发送行情切片 -> 同步开启询价单\n", "    elif direction == '__never__':\n        # 我方直接发送行情切片 -> 同步开启询价单\n"),
    ],
    # R8a：在位数字/ACK 不挂询价
    'R8a': [
        (
            "                if state.get('focus_inquiry_id'):\n                    target_inquiry_ids.append(state['focus_inquiry_id'])\n                    attribution_records.append(('L5_TEMPORAL_FOCUS', f\"整句 '{bare_core}' 表示收到/在位，关联焦点询价 {state['focus_inquiry_id']}，不改价\"))\n",
            "                attribution_records.append(('NONE', f\"整句 '{bare_core}' 表示收到/在位，不关联询价\"))\n",
        ),
    ],
}


def _build_patched_module(keys: list[str]):
    import types
    import huaxia
    src_path = ROOT / 'huaxia' / 'spot_bond_context.py'
    src = src_path.read_text(encoding='utf-8')
    for k in keys:
        for old, new in EXPERIMENT_PATCHES[k]:
            if old not in src:
                raise RuntimeError(f'patch {k} target not found: {old[:80]!r}')
            src = src.replace(old, new, 1)
    mod = types.ModuleType('huaxia.spot_bond_context')
    mod.__file__ = str(src_path)
    exec(compile(src, str(src_path), 'exec'), mod.__dict__)
    sys.modules['huaxia.spot_bond_context'] = mod
    huaxia.spot_bond_context = mod
    return mod


def experiment() -> int:
    import importlib
    import io
    import unittest

    bench = json.loads(BENCH.read_text(encoding='utf-8'))
    global process_spot_message
    base_fn = process_spot_message
    base_rows = {r['id']: r for r in judge_badcases(bench, replay_231(bench))}
    only_eval = '--no-tests' in sys.argv
    # 权威口径：复用 eval-harness 的 evaluate/compare（doc 模式 = 文档口径，可复现 59/136）
    try:
        sys.path.insert(0, str(ROOT / 'scripts'))
        import eval_spot_badcase as ev  # type: ignore
    except Exception as exc:  # noqa: BLE001
        ev = None
        print('eval-harness 不可用，只用探针口径：', exc)
    base_eval = ev.evaluate(lambda m, s, h: (lambda r: (r, r['state']))(base_fn(m, s)), formatted=True, batch=False) if ev else None
    combos = [['R6'], ['R5'], ['R2', 'R3'], ['R8a'], ['R5', 'R6'], ['R2', 'R3', 'R5', 'R6', 'R8a']]
    test_mods = [
        'tests.test_spot_bond_workflow',
        'tests.test_spot_reference_sessions_and_public_api',
        'tests.test_review_batch2_engines',
        'tests.test_dify_118_and_spot_batch_api',
    ]
    report = {}
    for combo in combos:
        mod = _build_patched_module(combo)
        process_spot_message = mod.process_spot_message
        rows = {r['id']: r for r in judge_badcases(bench, replay_231(bench))}
        improved = [k for k in rows if rows[k]['probe_pass'] and not base_rows[k]['probe_pass']]
        worsened = [k for k in rows if not rows[k]['probe_pass'] and base_rows[k]['probe_pass']]
        ev_info = None
        if ev:
            fn = mod.process_spot_message
            new_eval = ev.evaluate(lambda m, s, h, fn=fn: (lambda r: (r, r['state']))(fn(m, s)), formatted=True, batch=False)
            cmp = ev.compare(base_eval, new_eval)
            ev_info = {
                'doc_passed': new_eval['summary']['doc']['passed'],
                'doc_confirmed_passed': (new_eval['summary'].get('doc_confirmed') or {}).get('passed'),
                'strict_confirmed_passed': (new_eval['summary'].get('strict_confirmed') or {}).get('passed'),
                'turns_strict_confirmed_passed': (new_eval['summary'].get('turns_strict_confirmed') or {}).get('passed'),
                'gate_passed_confirmed': cmp.get('gate_passed'),
                'strict_passed': new_eval['summary']['strict']['passed'],
                'turns_strict_passed': new_eval['summary']['turns_strict']['passed'],
                'formatted_gates': new_eval.get('formatted', {}).get('gates'),
                'regressions': cmp['regressions'],
                'improvements': cmp['improvements'],
            }
            print('  eval doc', ev_info['doc_passed'], 'doc_confirmed', ev_info['doc_confirmed_passed'], 'strict', ev_info['strict_passed'], 'turns', ev_info['turns_strict_passed'],
                  'reg_doc', cmp['regressions']['cases_doc'], 'imp_doc', cmp['improvements']['cases_doc'])
        if only_eval:
            report['+'.join(combo)] = {'probe_pass': sum(1 for r in rows.values() if r['probe_pass']), 'improved': improved, 'worsened': worsened, 'eval': ev_info}
            continue
        # 现有单测（仅覆盖直接 import spot_bond_context / spot_bond_workflow 的用例；DSL 内嵌引擎不受内存补丁影响）
        for tm in test_mods:
            sys.modules.pop(tm, None)
        sys.modules.pop('huaxia.spot_bond_workflow', None)
        suite = unittest.TestSuite()
        for tm in test_mods:
            try:
                suite.addTests(unittest.defaultTestLoader.loadTestsFromModule(importlib.import_module(tm)))
            except Exception as exc:  # noqa: BLE001
                print('load fail', tm, exc)
        buf = io.StringIO()
        res = unittest.TextTestRunner(stream=buf, verbosity=0).run(suite)
        failed = [str(t[0]) for t in res.failures + res.errors]
        key = '+'.join(combo)
        report[key] = {
            'probe_pass': sum(1 for r in rows.values() if r['probe_pass']),
            'improved': improved,
            'worsened': worsened,
            'tests_run': res.testsRun,
            'tests_failed': failed,
            'fail_details': [t[1][-1200:] for t in res.failures + res.errors][:6],
            'eval': ev_info,
        }
        print(key, 'probe_pass', report[key]['probe_pass'], 'improved', len(improved), 'worsened', worsened, 'tests', res.testsRun, 'failed', failed)
    process_spot_message = base_fn
    report['_baseline_probe_pass'] = sum(1 for r in base_rows.values() if r['probe_pass'])
    if base_eval:
        report['_baseline_eval'] = {
            'doc_passed': base_eval['summary']['doc']['passed'],
            'doc_confirmed_passed': (base_eval['summary'].get('doc_confirmed') or {}).get('passed'),
            'strict_passed': base_eval['summary']['strict']['passed'],
            'turns_strict_passed': base_eval['summary']['turns_strict']['passed'],
            'formatted_gates': base_eval.get('formatted', {}).get('gates'),
        }
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / 'experiment_inmemory_patches.json').write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding='utf-8')
    return 0


def main() -> int:
    if '--experiment' in sys.argv:
        return experiment()
    if '--corpus' in sys.argv:
        return corpus_impact()
    OUT.mkdir(parents=True, exist_ok=True)
    bench = json.loads(BENCH.read_text(encoding='utf-8'))
    recs = replay_231(bench)
    with (OUT / 'turns_231.jsonl').open('w', encoding='utf-8') as fh:
        for t in bench['full_231_turns']:
            fh.write(json.dumps(recs[t['id']], ensure_ascii=False) + '\n')
    rows = judge_badcases(bench, recs)
    (OUT / 'badcase_probe.json').write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding='utf-8')
    fmt = probe_formatted(load_formatted_samples())
    (OUT / 'formatted_samples.json').write_text(json.dumps(fmt, ensure_ascii=False, indent=1), encoding='utf-8')
    micro = probe_micro()
    (OUT / 'micro_probes.json').write_text(json.dumps(micro, ensure_ascii=False, indent=1), encoding='utf-8')
    report = write_report(rows, fmt, micro, recs)
    (OUT / 'probe_report.md').write_text(report, encoding='utf-8')
    n_pass = sum(1 for r in rows if r['probe_pass'])
    print(f'probe_pass={n_pass}/136 bench_offline_pass={sum(1 for r in rows if r["bench_offline_pass"])}')
    print(f'outputs -> {OUT}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
