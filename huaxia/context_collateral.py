"""Evidence-bound collateral outputs; no external verification or trading I/O."""
import copy
import hashlib
import json
import re

CC_KINDS = ('COLLATERAL_REQUEST', 'COLLATERAL_RESULT', 'BOND_LIST')


def cc_parser(text):
    parser = globals().get('_CONTEXT_COLLATERAL_PARSE')
    if parser is None:
        from huaxia.collateral_rules import parse_collateral
        parser = parse_collateral
    return parser(text)


def cc_validator(items, message, evidence=None):
    validate = globals().get('_CONTEXT_COLLATERAL_VALIDATE')
    if validate is None:
        from huaxia.guard import validate
    normalize_amount = globals().get('_CONTEXT_AMOUNT_TO_WAN')
    if normalize_amount is None:
        from huaxia.guard import amount_to_wan as normalize_amount
    if not isinstance(items, list) or any(not isinstance(i, dict) or i.get('kind') not in CC_KINDS for i in items):
        return None, ['COLLATERAL_ITEMS_INVALID']
    source = evidence if evidence is not None else message['raw_text']
    normalized = validate({'intents': list(dict.fromkeys(i['kind'] for i in items)), 'items': items},
                          message['message_id'], source, message['message_direction'], 'text')
    if normalized['processing_status'] != 'success':
        return None, normalized['issues']
    # A model cannot infer approval from a code or discount alone.
    for item in normalized['items']:
        for bond in item.get('bond_items', []):
            code = bond.get('bond_code')
            lines = [line for line in re.split(r'[\n；;]', source) if code and code in line]
            row = '\n'.join(lines)
            if bond.get('eligibility') is not None and not re.search(r'通过|合格|可质押|不通过|不合格|不可质押|(?:^|[\s,|])(?:是|否)(?:$|[\s,|])', row):
                return None, ['COLLATERAL_APPROVAL_WITHOUT_EVIDENCE']
            if bond.get('discount_ratio') is not None and not bond.get('discount_raw'):
                return None, ['COLLATERAL_DISCOUNT_WITHOUT_EVIDENCE']
            if bond.get('discount_raw') and bond['discount_raw'] not in row:
                return None, ['COLLATERAL_DISCOUNT_NOT_IN_BOND_ROW']
            if bond.get('bond_name_raw') and bond['bond_name_raw'] not in row:
                return None, ['COLLATERAL_NAME_NOT_IN_BOND_ROW']
            numbers = row
            for value in (code, bond.get('bond_name_raw'), bond.get('discount_raw')):
                if value: numbers = numbers.replace(value, '')
            candidates = set()
            for match in re.finditer(r'\d+(?:\.\d+)?\s*(?:kw|k|w|e|亿元|万元|亿|万|元)?', numbers, re.I):
                candidates.add(normalize_amount(match[0]))
            for field in ('face_amount_wan','discounted_amount_wan','quantity'):
                values = set(candidates)
                label = {'face_amount_wan':r'券面金额|券面|面额|面值','discounted_amount_wan':r'折后金额','quantity':r'数量'}[field]
                unit = re.search(r'(?:'+label+r')\s*[（(]\s*(万元|亿元|元|万|亿)\s*[）)]', source)
                if unit:
                    for match in re.finditer(r'\d+(?:\.\d+)?',numbers): values.add(normalize_amount(match[0]+unit[1]))
                if bond.get(field) is not None and not any(abs(bond[field]-v)<1e-8 for v in values):
                    return None, ['COLLATERAL_NUMBER_NOT_IN_SOURCE:'+field]
    return normalized['items'], []


def cc_candidate(message):
    # Missing image placeholders do not erase explicitly supplied text.
    text = re.sub(r'\[/pic/[^\]]+\]', '', message['raw_text']).strip()
    candidate = cc_parser(text)
    if candidate and set(candidate.get('intents', [])) <= set(CC_KINDS):
        for item in candidate['items']: item['evidence_text'] = message['raw_text']
        return candidate
    return None


def cc_same_peer(record, message):
    if message.get('conversation_type') != 'group' or message['message_direction'] == 'sent':
        return True
    return record.get('counterparty_sender_id') in (None, message['sender_id'])


def cc_short_reply(message, state):
    text = message['raw_text'].strip()
    match = re.fullmatch(r'(?:这些|这批|上述|券)?(?:都|全部|均)?(通过|过了|合格|可质押|没过|未通过|不通过|不可质押)(?:了)?[。！!~～]?', text)
    if not match:
        return None
    eligible = [r for r in state.get('collateral_records', [])
                if r['kind'] in ('COLLATERAL_REQUEST', 'BOND_LIST') and r.get('bond_items')
                and r.get('request_kind', 'request') == 'request' and cc_same_peer(r, message)]
    if len(eligible) != 1:
        return {'items': [{'kind': 'COLLATERAL_RESULT', 'evidence_text': text, 'bond_items': []}],
                'issues': ['COLLATERAL_REPLY_TARGET_UNRESOLVED']}
    parent = eligible[0]
    status = '不通过' if match[1] in ('没过', '未通过', '不通过', '不可质押') else '通过'
    bonds = copy.deepcopy(parent['bond_items'])
    for bond in bonds:
        bond['eligibility'] = status
    item = {k: copy.deepcopy(parent[k]) for k in ('borrower_account_raw', 'lender_account_raw', 'tenor', 'counterparty_grade_raw') if parent.get(k) is not None}
    item.update(kind='COLLATERAL_RESULT', bond_items=bonds, evidence_text=text)
    return {'items': [item], 'parent_id': parent['record_id'], 'issues': [],
            'source_ids': parent['source_message_ids'], 'complete': parent.get('source_text_complete', True)}


def cc_merge_bonds(previous, incoming):
    codes = [(b.get('bond_code'), b.get('market')) for b in incoming]
    if len(codes) != len(set(codes)):
        return copy.deepcopy(incoming)
    result = copy.deepcopy(previous)
    for bond in incoming:
        candidates = [i for i, old in enumerate(result) if old.get('bond_code') == bond.get('bond_code')
                      and (old.get('market') == bond.get('market') or not old.get('market') or not bond.get('market'))]
        if len(candidates) == 1:
            result[candidates[0]].update({k: v for k, v in bond.items() if v is not None})
        else:
            result.append(copy.deepcopy(bond))
    return result


def attach_collateral(output, message, model_items=None, candidate=None, images_missing=False):
    """Attach visible message facts and the conversation's current collateral view."""
    state = output['state']
    existing_records = state.get('collateral_records', [])
    mid = message['message_id']
    output['message_items'] = []
    output['message_intents'] = []
    if output.get('quote_results') and all(q.get('condition_schema_version') for q in output['quote_results']):
        # The complete message was parsed as a market quote. In particular,
        # "宽松对券" is a quotation qualifier, not a request to verify bonds.
        output['collateral_results'] = copy.deepcopy(existing_records)
        output['message_intents'] = ['REPO_QUOTE']
        return output
    # Rolled-back apply_events, idempotent retransmission, security block, and privacy filtering must not mutate state.
    applied_in_state = (state.get('last_message_id') == mid and mid in state.get('seen_message_ids', []))
    if (
        not applied_in_state
        or output.get('privacy_filtered')
        or output.get('processing_status') in ('duplicate', 'security_blocked')
        or mid in state.get('collateral_seen_ids', [])
    ):
        output['collateral_results'] = copy.deepcopy(existing_records)
        return output
    records = state.setdefault('collateral_records', [])
    state.setdefault('collateral_seen_ids', [])
    instant = globals().get('_instant')
    if instant is None:
        from huaxia.context_engine import _instant as instant
    if state.get('last_message_time') and instant(message) < instant({'message_time': state['last_message_time']}):
        output['collateral_results'] = copy.deepcopy(records)
        return output
    candidate = candidate or cc_candidate(message)
    issues = []
    bound = None
    if candidate:
        items, issues = cc_validator(candidate['items'], message)
    else:
        bound = cc_short_reply(message, state)
        if bound is not None:
            items, issues = bound['items'], bound['issues']
        elif model_items:
            items, issues = cc_validator(model_items, message)
        else:
            items = []
    if items is None:
        items = []
    if not items and not issues and re.search(r'(?:验|核对|对|兑|看)(?:一下|一波|对|看)?券', message['raw_text']):
        # Recognition failures stay visible; never synthesize a passed result.
        kind = 'COLLATERAL_RESULT' if re.search(r'(?:验|对|兑|看)券结果', message['raw_text']) else 'COLLATERAL_REQUEST'
        item = {'kind': kind, 'evidence_text': message['raw_text'], 'bond_items': []}
        if kind == 'COLLATERAL_REQUEST': item['request_kind'] = 'request'
        items = [item]
        issues = ['COLLATERAL_DETAILS_UNRESOLVED']
    if items or issues:
        state['collateral_seen_ids'] = (state['collateral_seen_ids'] + [mid])[-1000:]
    for index, item in enumerate(items):
        warnings = list(issues)
        if message.get('source_text_complete') is False or (bound and bound.get('complete') is False):
            warnings.append('SOURCE_TEXT_INCOMPLETE')
        if images_missing:
            warnings.append('IMAGE_ORIGINAL_MISSING')
        parent = None
        if bound and bound.get('parent_id'):
            parent = next(r for r in records if r['record_id'] == bound['parent_id'])
        elif item['kind'] == 'COLLATERAL_RESULT' and item.get('bond_items'):
            codes = {b.get('bond_code') for b in item['bond_items'] if b.get('bond_code')}
            candidates = [r for r in records if codes and codes <= {b.get('bond_code') for b in r.get('bond_items', [])}
                          and cc_same_peer(r, message) and all(not item.get(k) or not r.get(k) or r[k] == item[k]
                          for k in ('borrower_account_raw', 'lender_account_raw', 'tenor'))
                          and all(any(old.get('bond_code')==b.get('bond_code') and
                              (not old.get('market') or not b.get('market') or old['market']==b['market'])
                              for old in r.get('bond_items',[])) for b in item['bond_items'])]
            if len(candidates) == 1: parent = candidates[0]
            elif len(candidates) > 1: warnings.append('COLLATERAL_REPLY_TARGET_UNRESOLVED')
        if parent:
            previous = {k: copy.deepcopy(parent.get(k)) for k in ('kind', 'bond_items', 'source_message_ids', 'extraction_status')}
            parent['history'] = (parent.get('history', []) + [previous])[-5:]
            parent['bond_items'] = cc_merge_bonds(parent.get('bond_items', []), item.get('bond_items', []))
            parent.update({k: copy.deepcopy(v) for k, v in item.items() if k != 'bond_items' and v is not None})
            parent['source_message_ids'] = list(dict.fromkeys(parent['source_message_ids'] + [mid]))
            if parent.get('counterparty_sender_id') is None and message['message_direction']=='received':
                parent['counterparty_sender_id']=message['sender_id']
            warnings = list(dict.fromkeys(parent.get('issues', []) + warnings))
            record = parent
        else:
            identity = '|'.join((message['source_account_id'], message['conversation_id'], mid, str(index)))
            record = dict(copy.deepcopy(item), record_id='c-' + hashlib.sha256(identity.encode()).hexdigest()[:18],
                          source_message_ids=[mid], counterparty_sender_id=message['sender_id'] if message['message_direction'] == 'received' else None,
                          history=[])
            records.append(record)
        record.update(source_message_id=mid, source_text_complete=not ('SOURCE_TEXT_INCOMPLETE' in warnings),
                      verification_status='not_executed', extraction_status='needs_review' if warnings else 'parsed',
                      issues=warnings)
    if len(records) > 50:
        state['collateral_records'] = records[-50:]
        issues.append('COLLATERAL_HISTORY_WINDOW_LIMIT')
    output['collateral_results'] = copy.deepcopy(state['collateral_records'])
    output['message_items'] = copy.deepcopy(items)
    output['message_intents'] = list(dict.fromkeys(i['kind'] for i in items))
    warnings = list(dict.fromkeys(issues + [issue for r in output['collateral_results'] if mid in r['source_message_ids'] for issue in r['issues']]))
    if warnings:
        output['issues'] = list(output.get('issues', [])) + [{'message_id': mid, 'code': code} for code in warnings]
        output['processing_status'] = 'needs_clarification'
    return output
