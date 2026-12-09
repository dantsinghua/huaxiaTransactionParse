"""Strict semantic scoring. Failed requests remain in every denominator."""
import copy
import json
import re
from .guard import load_contract

IGNORED = {'evidence_text', 'direction_evidence'}


def canonical_item(item):
    c = load_contract()
    kind = item.get('kind')
    key = 'repo_defaults' if str(kind).startswith('REPO_') else ('request_defaults' if kind == 'COLLATERAL_REQUEST' else 'bond_group_defaults')
    output = copy.deepcopy(c[key]); output.update(copy.deepcopy(item))
    for key in IGNORED:
        output.pop(key, None)
    output['bond_items'] = [dict(copy.deepcopy(c['bond_defaults']), **b) for b in output.get('bond_items', [])]
    for b in output['bond_items']:
        for k in IGNORED:
            b.pop(k, None)
    # Tags, enumerated eligible bond types and tenor alternatives are sets.
    # Quote/bond row order and duplicate source entries are preserved.
    for key in ('tags', 'collateral_types', 'tenor_options'):
        if key in output:
            output[key] = sorted(output[key])
    return output


def canonical(output):
    if not isinstance(output, dict) or not isinstance(output.get('items', []), list) or not isinstance(output.get('intents', []), list):
        raise ValueError('INVALID_OUTPUT_STRUCTURE')
    if any(not isinstance(i, dict) for i in output.get('items', [])) or any(not isinstance(i, str) for i in output.get('intents', [])):
        raise ValueError('INVALID_OUTPUT_ITEMS')
    return {'processing_status': output.get('processing_status'),
            'intents': sorted(output.get('intents', [])),
            'items': [canonical_item(i) for i in output.get('items', [])]}


def flatten(value, prefix=''):
    if isinstance(value, dict):
        result = {}
        for key, val in value.items(): result.update(flatten(val, prefix+'.'+key if prefix else key))
        return result
    if isinstance(value, list):
        result = {prefix+'.length': len(value)}
        for index, val in enumerate(value): result.update(flatten(val, f'{prefix}[{index}]'))
        return result
    return {prefix: value}


def score(expected, actual, transport_error=False):
    e = canonical(expected)
    try:
        a = canonical(actual)
    except (ValueError, TypeError, KeyError, AttributeError):
        a = {'processing_status': '__invalid_output__', 'intents': [], 'items': []}
    ef, af = flatten(e), flatten(a)
    keys = sorted(set(ef) | set(af))
    diffs = [{'field': k, 'expected': ef.get(k, '<absent>'), 'actual': af.get(k, '<absent>')} for k in keys if k not in ef or k not in af or ef[k] != af[k]]
    populated = [k for k in keys if ef.get(k) is not None and not k.endswith('.length')]
    return {'exact_match': not transport_error and not diffs, 'intent_match': not transport_error and e['intents'] == a['intents'],
            'item_count_match': not transport_error and len(e['items']) == len(a['items']),
            'field_total': len(keys), 'field_correct': 0 if transport_error else len(keys)-len(diffs),
            'populated_field_total': len(populated),
            'populated_field_correct': 0 if transport_error else sum(k in af and ef.get(k) == af.get(k) for k in populated),
            'unexpected_nonnull_fields': sum(ef.get(k) is None and af.get(k) is not None for k in keys),
            'diffs': diffs}


def percentile(values, p):
    if not values: return None
    values = sorted(values)
    return values[max(0, min(len(values)-1, __import__('math').ceil(p*len(values))-1))]


def summarize(rows):
    n = len(rows)
    def ratio(num, den): return num/den if den else None
    timings = [r['elapsed_seconds'] for r in rows if r.get('elapsed_seconds') is not None]
    out = {'samples': n, 'exact_accuracy': ratio(sum(r['score']['exact_match'] for r in rows), n),
           'intent_accuracy': ratio(sum(r['score']['intent_match'] for r in rows), n),
           'item_count_accuracy': ratio(sum(r['score']['item_count_match'] for r in rows), n),
           'field_accuracy': ratio(sum(r['score']['field_correct'] for r in rows), sum(r['score']['field_total'] for r in rows)),
           'populated_field_accuracy': ratio(sum(r['score']['populated_field_correct'] for r in rows), sum(r['score']['populated_field_total'] for r in rows)),
           'unexpected_nonnull_fields': sum(r['score']['unexpected_nonnull_fields'] for r in rows),
           'transport_failures': sum(bool(r.get('error')) for r in rows),
           'latency_p50_seconds': percentile(timings, .5), 'latency_p95_seconds': percentile(timings, .95),
           'latency_p99_seconds': percentile(timings, .99), 'latency_max_seconds': max(timings) if timings else None,
           'successful_under_5s_rate': ratio(sum(not r.get('error') and isinstance(r.get('actual'),dict) and r['actual'].get('processing_status') in ('success','direction_unresolved') and r.get('elapsed_seconds') is not None and r['elapsed_seconds'] < 5 for r in rows), n)}
    for category in ('sample_type', 'content_type', 'split'):
        out[category] = {}
        for name in sorted({r.get(category, 'unknown') for r in rows}):
            subset = [r for r in rows if r.get(category, 'unknown') == name]
            out[category][name] = {'samples': len(subset), 'exact_accuracy': sum(r['score']['exact_match'] for r in subset)/len(subset)}
    return out


def path_value(value, path):
    if not path:
        return value
    for key, index in re.findall(r'([^\.\[\]]+)|\[(\d+)\]', path):
        value = value[int(index)] if index else value[key]
    return value


def partial(actual, expected):
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(k in actual and partial(actual[k], v) for k, v in expected.items())
    if isinstance(expected, list):
        return isinstance(actual, list) and len(actual) == len(expected) and all(partial(a, b) for a, b in zip(actual, expected))
    if isinstance(expected, bool):
        return actual is expected
    if isinstance(expected, (int, float)):
        return not isinstance(actual, bool) and isinstance(actual, (int, float)) and actual == expected
    return actual == expected


def deref(value, bindings):
    if isinstance(value, dict):
        if set(value) == {'$ref'}:
            return bindings[value['$ref']]
        return {k: deref(v, bindings) for k, v in value.items()}
    if isinstance(value, list):
        return [deref(x, bindings) for x in value]
    return value


def selected(result, rule, bindings):
    value = path_value(result, rule['path'])
    if 'where' in rule:
        where = deref(rule['where'], bindings)
        value = [x for x in value if all(partial(path_value(x, k), v) for k, v in where.items())]
    if 'select_path' in rule:
        value = [path_value(x, rule['select_path']) for x in value]
    return value


def checkpoint_score(result, checkpoint, bindings):
    errors = []
    for key, spec in checkpoint.get('bindings', {}).items():
        try:
            value = selected(result, spec, bindings)
            if not isinstance(value, list) or len(value) != 1 or not isinstance(value[0], str):
                raise ValueError('UNIQUE_ACTUAL_ID_REQUIRED')
            bindings[key] = value[0]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            errors.append('binding:' + key + ':' + type(exc).__name__)
    for i, rule in enumerate(checkpoint['assertions']):
        try:
            got = selected(result, rule, bindings)
            want = deref(rule['value'], bindings)
            op = rule['op']
            if op == 'count_eq':
                if 'select_path' in rule:
                    if not isinstance(got, list) or len(got) != 1:
                        raise ValueError('UNIQUE_SELECTED_ROW_REQUIRED')
                    got = got[0]
                ok = isinstance(got, list) and len(got) == want
            elif op == 'eq':
                ok = partial(got[0], want) if 'select_path' in rule and isinstance(got, list) and len(got) == 1 else partial(got, want)
            elif op == 'contains_object':
                ok = isinstance(got, list) and any(partial(x, want) for x in got)
            elif op == 'contains':
                ok = isinstance(got, list) and any(want in x if isinstance(x, list) else x == want for x in got)
            elif op == 'all_equal':
                ok = isinstance(got, list) and bool(got) and all(partial(x, want) for x in got)
            elif op == 'none_prefix':
                ok = isinstance(got, list) and not any(str(x.get('code', '') if isinstance(x, dict) else x).startswith(tuple(want)) for x in got)
            else:
                raise ValueError('UNKNOWN_ASSERTION')
            if not ok:
                errors.append({'index': i, 'path': rule['path'], 'op': op, 'expected': want, 'actual': got})
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            errors.append({'index': i, 'path': rule['path'], 'error': type(exc).__name__})
    return not errors, errors


def entity_score(result, want):
    errors = []
    for key, value in want.items():
        if key == 'match_status_one_of':
            ok = result.get('match_status') in value
        elif key == 'candidate_entity_ids':
            ok = set(x['entity_id'] for x in result.get('candidates', [])) == set(value)
        else:
            ok = key in result and partial(result[key], value)
        if not ok:
            errors.append(key)
    return not errors, errors
