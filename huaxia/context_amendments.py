"""Stable business IDs and evidence-bound, review-required amendment proposals."""
import copy
import hashlib
import math
import re
from decimal import Decimal, InvalidOperation

AM_FIELDS = {'our_account_raw', 'counterparty_institution_raw', 'tenor', 'funding_direction', 'counterparty_trader_raw', 'amount_wan', 'rate_pct', 'collateral_conditions', 'our_trader_raw', 'counterparty_account_raw'}
AM_NUM = r'\d+(?:\.\d+)?'
AM_UNIT = r'kw|万元|亿元|万|亿|元|k|w|e'


def am_sync(state):
    registry=state.setdefault('business_quotes',{})
    links=state.setdefault('message_quote_links',{})
    for kind,items in [('quote',state.get('quotes',[])),('inquiry',state.get('inquiries',[]))]:
        for item in items:
            entity=item.get('quote_id') if kind=='quote' else item['inquiry_id']
            qid=item.get('business_quote_id') or (entity if kind=='quote' else 'qi-'+hashlib.sha256(entity.encode()).hexdigest()[:18])
            item['business_quote_id']=qid
            record=registry.setdefault(qid,{'quote_id':qid,'entity_type':kind,'entity_id':entity,'version':0,
                'fields':{},'review_status':'not_required','message_ids':[],
                'source_account_id':state['source_account_id'],'conversation_id':state['conversation_id'],
                'business_date':state['business_date'],'counterparty_sender_id':item.get('counterparty_sender_id') or (item.get('sender_id') if item.get('message_direction')=='received' else None)})
            if record['review_status']!='needs_clarification':
                record['fields']=copy.deepcopy(item['fields'])
                record['version']=max(record['version'],item.get('version',1),1)
            else:
                item['fields']=copy.deepcopy(record['fields'])
                if kind=='inquiry' and item.get('status')!='cancelled':item['status']='needs_clarification'
            record['active']=item.get('status')!='cancelled' and not item.get('superseded_by_quote_id')
            mids=[item.get('source_message_id'),item.get('created_message_id'),item.get('updated_message_id')]
            for mid in mids:
                if mid:
                    if mid not in record['message_ids']:record['message_ids'].append(mid)
                    values=links.setdefault(mid,[])
                    if qid not in values:values.append(qid)
    return registry


def am_reference(message):
    ref=message.get('reply_reference',{})
    if ref is None:ref={}
    if not isinstance(ref,dict):return None,True,'REFERENCE_INVALID'
    if 'reply_to_message_id' in message and message['reply_to_message_id'] is not None and (not isinstance(message['reply_to_message_id'],str) or not message['reply_to_message_id'].strip()):return None,True,'REFERENCE_ID_INVALID'
    mid=message.get('reply_to_message_id') or ref.get('message_id')
    present=bool(mid or ref)
    if message.get('reply_to_message_id') and ref.get('message_id') and message['reply_to_message_id']!=ref['message_id']:return None,True,'REFERENCE_ID_CONFLICT'
    if present and ref.get('status') in ('unresolved','ambiguous','unsupported'):return None,True,'REFERENCE_UNRESOLVED'
    for field in ('source_account_id','conversation_id'):
        value=message.get('reference_'+field) or ref.get(field)
        if value and value!=message[field]:return None,True,'REFERENCE_SCOPE_MISMATCH'
    if mid is not None and (not isinstance(mid,str) or not mid.strip()):return None,True,'REFERENCE_ID_INVALID'
    return mid,present,None


def am_intent(message):
    original=message['raw_text'].strip()
    if re.match(r'^(?:麻烦|辛苦|帮我)?\s*(?:提醒|通知|转告|催)',original):return 'REMINDER'
    if re.search(r'不是单独发|原先.*笔.*的|并到.*笔|加在.*笔',original):return 'MODIFY'
    raw=am_action_text(original)
    if re.search(r'另(?:开|起|来)(?:一)?笔|新(?:开|增)(?:一)?笔|再(?:开|来|要)一笔|加(?:一笔|个单)|另一笔|新询价|新报价',raw):return 'NEW_INQUIRY'
    if re.match(r'^(?:麻烦|辛苦|帮我)?\s*(?:提醒|通知|转告|催)',raw):return 'REMINDER'
    conditions=am_condition_rules(raw)
    if conditions and re.search(r'出|借',raw) and not re.search(r'这笔|本笔|改|更正',raw):return None
    if conditions:return 'MODIFY'
    if re.search(r'不是单独发|原先.*笔.*的|并到.*笔|加在.*笔',raw):return 'MODIFY'
    if re.search(r'改|更正|调整|换券|换成|加(?!油|班)|减|多发|少发|上浮|下浮|上调|下调|涨|降|升到|升至|降至|总共|总计|合计',raw) or re.match(r'^\s*[+\-＋－]\s*\d',raw):return 'MODIFY'
    if (message.get('reply_to_message_id') or message.get('reply_reference')) and re.fullmatch(r'\d+\.\d+\s*%?|\d+\s*%',raw):return 'MODIFY'
    return None


def am_action_text(raw):
    parts = re.split('([，,；;。\\n]|(?:但是|但|不过|而)(?=价格|利率|价|金额|本金|期限|户名|账户|交易员|券|总量))', raw)
    for index, part in enumerate(parts):
        if re.search('(?:不|别|不要|不用|无需|不能)\\s*(?:(?:再|继续|又|额外|另外|进一步|先|去)\\s*){0,3}(?:加|减|增加|减少|改|调整|变更|替换|修改|上调|下调|上浮|下浮|涨|降|换|新开|另开|新增)', part):
            parts[index] = ' ' * len(part)
    value = ''.join(parts)
    return re.sub('(?:换算成?|换成|折合|折算成?)\\s*(?:万元|亿元|元|千元)\\s*(?:就是|为|是|等于)', '单位说明', value)


def am_target(message, state, e, *, use_focus=False, preferred_quote_id=None):
    registry = am_sync(state)
    ref, present, error = am_reference(message)
    if error:
        return (None, [], error)
    explicit = message.get('target_quote_id')
    if explicit is not None and (not isinstance(explicit, str) or not explicit.strip()):
        return (None, [], 'TARGET_ID_INVALID')
    explicit = explicit or preferred_quote_id
    if present:
        source = state.get('sources', {}).get(ref)
        if not source:
            return (None, [], 'REFERENCE_NOT_FOUND')
        if source.get('conversation_id') != message['conversation_id'] or source.get('source_account_id') != message['source_account_id']:
            return (None, [], 'REFERENCE_SCOPE_MISMATCH')
        if e['_privacy_filtered'](source):
            return (None, [], 'REFERENCE_PRIVATE_SOURCE')
        if e['_instant'](source) >= e['_instant'](message) and ref == message['message_id']:
            return (None, [], 'REFERENCE_NOT_PRIOR')
        if e['_instant'](source) > e['_instant'](message):
            return (None, [], 'REFERENCE_NOT_PRIOR')
        ids = state.get('message_quote_links', {}).get(ref, [])
        if explicit and explicit not in ids:
            return (None, ids, 'REFERENCE_TARGET_CONFLICT')
        method = 'quoted_message'
    elif explicit:
        ids = [explicit] if explicit in registry else []
        method = 'explicit_quote_id'
    else:
        ids = [qid for qid, r in registry.items() if r.get('active')]
        inquiries = [qid for qid in ids if registry[qid]['entity_type'] == 'inquiry']
        if inquiries:
            ids = inquiries
        raw = message['raw_text']
        account_matches = [qid for qid in ids if any((registry[qid]['fields'].get(k) and registry[qid]['fields'][k] in raw for k in ('our_account_raw', 'counterparty_account_raw')))]
        if account_matches:
            ids = account_matches
        tenors = e['_source_tenors'](raw)
        if len(tenors) == 1 and (not re.search('(?:期限|天数).*改|改(?:成|为|到)?\\s*(?:隔夜|\\d+\\s*[dDmM天日])', raw)):
            ids = [qid for qid in ids if registry[qid]['fields'].get('tenor') in tenors]
        if use_focus and re.search('这笔|本笔|当前这笔', raw) and (state.get('active_business_quote_id') in ids):
            ids = [state['active_business_quote_id']]
        method = 'unique_context'
    ids = list(dict.fromkeys(ids))
    if len(ids) != 1:
        return (None, ids, 'TARGET_NOT_FOUND' if not ids else 'TARGET_AMBIGUOUS')
    record = registry.get(ids[0])
    if not record or not record.get('active'):
        return (None, ids, 'TARGET_INACTIVE')
    if any((record.get(k) != state.get(k) for k in ('source_account_id', 'conversation_id'))):
        return (None, ids, 'REFERENCE_SCOPE_MISMATCH')
    if message.get('conversation_type') == 'group' and message['message_direction'] == 'received' and (record.get('counterparty_sender_id') != message['sender_id']):
        return (None, ids, 'REFERENCE_PARTICIPANT_MISMATCH')
    return (record, ids, method)


def am_amount(number,unit,e):
    return float(Decimal(number)*e['UNITS'][unit.lower() if unit else 'w'])


def am_condition_rules(raw):
    handler=globals().get('qc_rules')
    if handler is None:
        from huaxia.quote_conditions import qc_rules as handler
    return handler(raw)[0]


def am_operations(message, e):
    raw = am_action_text(e['_norm'](message['raw_text']))
    rate_raw = re.sub('[^，,；;\\n。]*(?:折扣|折算|换券)[^，,；;\\n。]*', lambda match: ' ' * len(match[0]), raw)
    ops = []
    conditions = am_condition_rules(raw)
    if conditions:
        return [{'field': 'pricing_conditions', 'operation': 'conditions', 'value': conditions, 'unit': '条件价', 'source_text': raw.strip()}]
    for m in re.finditer('([+\\-]|增加|减少|上浮|下浮|上调|下调|加|减|降|涨)\\s*(' + AM_NUM + ')\\s*bp(?![A-Za-z0-9_])', raw, re.I):
        sign = -1 if m[1] in ('-', '减少', '下浮', '下调', '减', '降') else 1
        ops.append({'field': 'rate_pct', 'operation': 'delta', 'delta': float(Decimal(m[2]) * sign / 100), 'unit': '百分点', 'source_text': m[0]})
    for m in re.finditer('([+\\-]|增加|减少|多发|少发|加|减)\\s*(' + AM_NUM + ')\\s*(' + AM_UNIT + ')?(?![A-Za-z0-9_.%])', raw, re.I):
        if re.search('折扣|折算|利率|价格', raw[max(0, m.start() - 5):m.start()]):
            continue
        if not m[3] and re.match('\\s*(?:bp(?![A-Za-z0-9_])|%|百分点|号|期|类|年|天|日|个月|折|个|只)', raw[m.end():], re.I):
            continue
        if not m[3] and '.' in m[2] and (not re.search('金额|量|本金', raw[:m.start()])):
            continue
        sign = -1 if m[1] in ('-', '减少', '少发', '减') else 1
        ops.append({'field': 'amount_wan', 'operation': 'delta', 'delta': am_amount(m[2], m[3], e) * sign, 'unit': '万元', 'source_text': m[0]})
    for m in re.finditer('(?:金额|本金|总量|量)?\\s*(?:改成|改为|改到|调整为|调整到|变成|总共|总计|合计|减到|增至|改)\\s*(' + AM_NUM + ')\\s*(' + AM_UNIT + ')?(?![A-Za-z0-9_.%])', raw, re.I):
        if re.search('利率|报价|价格|折扣|折算|期限', raw[max(0, m.start() - 5):m.start()]):
            continue
        if not m[2] and re.match('\\s*(?:bp(?![A-Za-z0-9_])|%|百分点)', raw[m.end():], re.I):
            continue
        if not m[2] and '.' in m[1] and (not re.search('金额|本金|总量|量', m[0])):
            continue
        ops.append({'field': 'amount_wan', 'operation': 'set', 'value': am_amount(m[1], m[2], e), 'unit': '万元', 'source_text': m[0]})
    if rate_raw.strip():
        rate_tail_guard = '(?!(?:[A-Za-z0-9_.%]|\\s*(?:(?:bp|kw|k|w|e)(?![A-Za-z0-9_])|亿元|万元|亿|万|元|千元|千|本金|金额|号|期|类|年|天|日|个月|折|个|只|笔)))'
        for m in re.finditer('(?:(利率|报价|价格|价)\\s*)?(?:改成|改为|改到|调整到|调整为|调到|调至|降到|降至|升到|升至|涨到|涨至|改价|改)\\s*(' + AM_NUM + ')\\s*(%)?' + rate_tail_guard, rate_raw, re.I):
            if m[1] or m[3] or '.' in m[2]:
                ops.append({'field': 'rate_pct', 'operation': 'set', 'value': float(m[2]), 'unit': '%', 'source_text': m[0]})
        if not ops and re.fullmatch('\\d+\\.\\d+\\s*%?|\\d+\\s*%', rate_raw):
            ops.append({'field': 'rate_pct', 'operation': 'set', 'value': float(rate_raw.rstrip('%').strip()), 'unit': '%', 'source_text': rate_raw})
        for m in re.finditer('(?:利率|价格|价)?\\s*([+\\-])\\s*(\\d+\\.\\d+)\\s*(%)?' + rate_tail_guard, rate_raw, re.I):
            ops.append({'field': 'rate_pct', 'operation': 'delta', 'delta': float(Decimal(m[2]) * (-1 if m[1] == '-' else 1)), 'unit': '百分点', 'source_text': m[0]})
        for m in re.finditer('(?:利率|价格|价)\\s*(上调|下调|上浮|下浮|涨|降)(?!(?:到|至))\\s*(' + AM_NUM + ')\\s*(%)?' + rate_tail_guard, rate_raw, re.I):
            ops.append({'field': 'rate_pct', 'operation': 'delta', 'delta': float(Decimal(m[2]) * (-1 if m[1] in ('下调', '下浮', '降') else 1)), 'unit': '百分点', 'source_text': m[0]})
    m = re.search('(?:期限|天数)?\\s*(?:改成|改为|改到|改)\\s*(隔夜|\\d+\\s*(?:[dDmM天日]|个月))', raw)
    if m:
        ops.append({'field': 'tenor', 'operation': 'set', 'value': e['_tenor'](m[1]), 'unit': None, 'source_text': m[0]})
    if re.search('换券|(?:押券|抵押券|折扣|折算).*?(?:改|换|加|减)|(?:改|换)(?:成|为|一下|押|用)?\\s*(?:国债|存单|信用债|利率债)', raw):
        value = {'change_raw': raw, 'verification_status': 'not_executed'}
        dm = re.search('折(?:扣|算).*?(?:改为|改成|改|调到)\\s*(' + AM_NUM + ')\\s*(%|折)?', raw)
        if dm:
            ratio = Decimal(dm[1])
            ratio = ratio / 100 if dm[2] == '%' or ratio > 10 else ratio / 10 if ratio > 1 else ratio
            value['discount_ratio'] = float(ratio)
            code = re.search('(?<!\\d)(\\d{6,12})(?:\\.[A-Za-z]{2})?(?!\\d)', raw)
            value['bond_code'] = code[1] if code else None
        ops.append({'field': 'collateral_conditions', 'operation': 'set', 'value': value, 'unit': None, 'source_text': raw})
    return ops


def am_apply_candidate(state,record,fields,message):
    previous_fields=copy.deepcopy(record['fields'])
    direction=fields.get('funding_direction')
    fields['huaxia_repo_direction']='正回购' if direction=='借' else '逆回购' if direction=='出' else None
    if record['review_status']!='needs_clarification':record['baseline_fields']=copy.deepcopy(record['fields'])
    record['fields']=copy.deepcopy(fields);record['version']+=1;record['review_status']='needs_clarification'
    record['updated_message_id']=message['message_id']
    items=state['inquiries'] if record['entity_type']=='inquiry' else state['quotes']
    for item in items:
        ident=item.get('inquiry_id') if record['entity_type']=='inquiry' else item.get('quote_id')
        if ident!=record['entity_id']:continue
        item['fields']=copy.deepcopy(fields);item['updated_message_id']=message['message_id']
        item['review_status']='needs_clarification';item['business_quote_id']=record['quote_id']
        for key,value in fields.items():
            if previous_fields.get(key)!=value:
                item.setdefault('field_sources',{})[key]={'message_ids':[message['message_id']],'kind':'review_required_candidate','evidence_complete':message.get('source_text_complete',True)}
        if record['entity_type']=='inquiry':
            item['status']='needs_clarification'
            item['issues']=list(dict.fromkeys(item.get('issues',[])+['AMENDMENT_REVIEW_REQUIRED']))
            state.setdefault('blocked_inquiries',{})[ident]=message['message_id']
        else:item['condition_evaluation_required']=True


def am_account_role_supported(field, value, message, record):
    if field not in ("our_account_raw", "counterparty_account_raw"):
        return True
    text = message["raw_text"]
    roles = set()
    labels = r"(华夏(?:理财)?|本方|对方|对手方|对手|我方|我们|我|你方|你们|你|借入方|融资方|出资方|出借方)(?:的)?\s*(?:账户|帐户|户名|产品户)"
    for clause in re.split(r"[，,；;。\n]", text):
        if str(value) not in clause:
            continue
        prefix = clause[:clause.find(str(value))]
        for match in re.finditer(labels, prefix):
            role = match[1]
            if role in ("华夏", "华夏理财", "本方"):
                local = True
            elif role in ("对方", "对手方", "对手"):
                local = False
            elif role in ("我", "我方", "我们", "你", "你方", "你们"):
                local = (message["message_direction"] == "sent") == (role in ("我", "我方", "我们"))
            else:
                direction = record["fields"].get("funding_direction")
                if direction not in ("借", "出"):
                    return False
                local = (direction == "借") == (role in ("借入方", "融资方"))
            roles.add("our_account_raw" if local else "counterparty_account_raw")
    if roles:
        return roles == {field}
    bound = [k for k in ("our_account_raw", "counterparty_account_raw") if record["fields"].get(k)]
    mentioned = [k for k in bound if record["fields"][k] in text]
    return (mentioned if mentioned else bound) == [field]


def am_model_operations(events, record, message, e, existing):
    if not isinstance(events, list) or len(events) > 40:
        return ([], ['MODEL_EVENTS_INVALID'])
    operations, errors, seen = ([], [], set())
    active_message = dict(message, raw_text=am_action_text(message["raw_text"]))
    ruled = {op['field'] for op in existing}
    for event in events:
        if not isinstance(event, dict):
            errors.append('MODEL_EVENT_INVALID')
            continue
        if event.get('event_type') in ('noop', 'ack', 'question', 'collateral'):
            continue
        if event.get('event_type') not in ('update', 'open', 'quote') or event.get('target_id') not in (None, record['quote_id'], record['entity_id']):
            errors.append('MODEL_AMENDMENT_TARGET_CONFLICT')
            continue
        fields = event.get('fields', {})
        if not isinstance(fields, dict):
            errors.append('MODEL_FIELDS_INVALID')
            continue
        for key, value in fields.items():
            if key in ('our_account_raw', 'counterparty_account_raw') and value is not None:
                roles = [field for field in ('our_account_raw', 'counterparty_account_raw')
                         if am_account_role_supported(field, value, active_message, record)]
                if len(roles) != 1:
                    errors.append('MODEL_AMENDMENT_ROLE_UNRESOLVED')
                    continue
                # The raw message and communication direction determine the slot,
                # not the model's guessed account-field name.
                key = roles[0]
            if key in ruled or value is None or value == record['fields'].get(key):
                continue
            if key not in AM_FIELDS or key == 'collateral_conditions':
                errors.append('MODEL_AMENDMENT_FIELD_INVALID')
                continue
            if not am_account_role_supported(key, value, active_message, record):
                errors.append('MODEL_AMENDMENT_ROLE_UNRESOLVED')
                continue
            try:
                value = e['_check_field'](key, value, [active_message], {}, {'fields': record['fields']}, event)
            except (ValueError, TypeError, KeyError):
                errors.append('MODEL_AMENDMENT_EVIDENCE_INVALID')
                continue
            if key in seen:
                previous = [op for op in operations if op['field'] == key]
                if len(previous) == 1 and previous[0]['value'] == value:
                    continue
                # Conflicting values invalidate this field, including its first
                # proposal. Unrelated well-grounded fields remain eligible.
                operations[:] = [op for op in operations if op['field'] != key]
                errors.append('MODEL_AMENDMENT_FIELD_CONFLICT')
                continue
            seen.add(key)
            operations.append({'field': key, 'operation': 'set', 'value': value, 'unit': '万元' if key == 'amount_wan' else '%' if key == 'rate_pct' else '字段值', 'source_text': message['raw_text']})
    return (operations, errors)


def am_special(message, state, e, model_events=None):
    intent = am_intent(message)
    ref, present, ref_error = am_reference(message)
    if not intent and (not present):
        return None
    state = copy.deepcopy(state)
    am_sync(state)
    preferred = None
    if am_condition_rules(message['raw_text']) and (not present) and (not message.get('target_quote_id')):
        events = e['_structured_quote_events'](message, state)
        if not events or len(events) != 1:
            return None
        preferred = events[0].get('base_quote_id')
        if not preferred:
            detail = events[0].get('quote_details', {})
            if events[0].get('fields') or any((detail.get(k) for k in ('tenor_min', 'tenor_max', 'tenor_options', 'amount_parts_wan', 'quote_party_raw'))):
                return None
            previous = state.get('last_message_id')
            candidates = []
            for qid in state.get('message_quote_links', {}).get(previous, []):
                record = state['business_quotes'].get(qid)
                if not record or record['entity_type'] != 'quote' or record['fields'].get('rate_pct') is None:
                    continue
                quote = next((q for q in state['quotes'] if q['quote_id'] == record['entity_id']), {})
                if quote.get('sender_id') == message['sender_id'] and quote.get('message_direction') == message['message_direction']:
                    candidates.append(qid)
            if len(candidates) != 1:
                return None
            preferred = candidates[0]
    if message['message_id'] in state.get('amendment_messages', {}):
        old = state.get('sources', {}).get(message['message_id'], {})
        if any((old.get(k) != message.get(k) for k in ('raw_text', 'sender_id', 'message_direction', 'message_time', 'reply_to_message_id', 'reply_reference', 'target_quote_id'))):
            out = e['_state_output'](state, [], message, 'needs_clarification')
            out['message_analysis'] = {'intent': intent or 'OTHER', 'target_quote_id': None, 'candidate_quote_ids': [], 'target_resolution': 'MESSAGE_ID_CONTENT_CONFLICT', 'reply_to_message_id': ref}
            out['amendment_results'] = []
            return out
        cached = copy.deepcopy(state['amendment_messages'][message['message_id']])
        out = e['_state_output'](state, [], message, 'duplicate')
        out.update(cached)
        out['replayed'] = True
        return out
    if message['message_id'] in state.get('message_quote_links', {}):
        return e['apply_events'](message, state, [])
    if message['message_id'] in state.get('seen_message_ids', []):
        return None
    if intent == 'NEW_INQUIRY':
        fields = {}
        amounts = e['_amounts'](message['raw_text'])
        rates = e['_rates'](message['raw_text'])
        tenors = e['_source_tenors'](message['raw_text'])
        if len(amounts) == 1:
            fields['amount_wan'] = amounts[0]
        if len(rates) == 1:
            fields['rate_pct'] = rates[0]
        if len(tenors) == 1:
            fields['tenor'] = next(iter(tenors))
        direction = e['_direction_from_source'](message, 'sender')
        if direction:
            fields['funding_direction'] = direction
        kind = 'quote' if re.search('(?:另开一笔|新开一笔|另一笔)\\s*出', message['raw_text']) else 'open'
        return e['apply_events'](message, state, [{'event_type': kind, 'fields': fields}])
    intent = intent or ('REMINDER' if re.search('提醒|催|通知|交易员|处理|看下|看一下', message['raw_text']) else 'OTHER')
    record, ids, resolution = am_target(message, state, e, use_focus=True, preferred_quote_id=preferred)
    if state.get('last_message_time') and e['_instant'](message) < e['_instant']({'message_time': state['last_message_time']}):
        record = None
        resolution = 'LATE_MESSAGE_REPLAY_REQUIRED'
    analysis = {'intent': intent, 'target_quote_id': record['quote_id'] if record else None, 'candidate_quote_ids': ids, 'target_resolution': resolution, 'reply_to_message_id': ref}
    proposals = []
    status = 'ok'
    changes = []
    if intent == 'MODIFY':
        status = 'needs_clarification'
        ops = am_operations(message, e)
        entity_change = bool(re.search('(?:户名|账户|帐户|产品户|交易员|机构).{0,12}(?:改|换|更正)|(?:改|换|更正).{0,8}(?:户名|账户|帐户|交易员|机构)', am_action_text(message['raw_text'])))
        if record and model_events is None and (not ops or entity_change):
            return None
        errors = [] if record else [resolution]
        if record and model_events is not None and (entity_change or not ops):
            proposed, proposal_errors = am_model_operations(model_events, record, message, e, ops)
            ops.extend(proposed)
            errors.extend(proposal_errors)
            if entity_change and (not any((op['field'].endswith('_raw') for op in ops))):
                errors.append('ENTITY_MODIFICATION_DETAILS_REQUIRED')
        candidate = copy.deepcopy(record['fields']) if record else {}
        if record and ops:
            merged_ops = []
            by_field = {}
            for op in ops:
                by_field.setdefault(op['field'], []).append(op)
            handled_fields = set()
            for op in ops:
                fld = op['field']
                f_ops = by_field[fld]
                if len(f_ops) == 2 and {o['operation'] for o in f_ops} == {'delta', 'set'}:
                    if fld in handled_fields:
                        continue
                    old_v = candidate.get(fld)
                    d_op = next(o for o in f_ops if o['operation'] == 'delta')
                    s_op = next(o for o in f_ops if o['operation'] == 'set')
                    d_val = d_op.get('delta')
                    s_val = s_op.get('value')
                    if (
                        old_v is not None
                        and not isinstance(old_v, bool)
                        and isinstance(old_v, (int, float))
                        and math.isfinite(old_v)
                        and d_val is not None
                        and not isinstance(d_val, bool)
                        and isinstance(d_val, (int, float))
                        and math.isfinite(d_val)
                        and s_val is not None
                        and not isinstance(s_val, bool)
                        and isinstance(s_val, (int, float))
                        and math.isfinite(s_val)
                        and abs(float(Decimal(str(old_v)) + Decimal(str(d_val))) - float(s_val)) < 1e-8
                    ):
                        combined = copy.deepcopy(d_op)
                        combined['source_text'] = f"{d_op.get('source_text', '')} / {s_op.get('source_text', '')}".strip(' /')
                        merged_ops.append(combined)
                        handled_fields.add(fld)
                        continue
                merged_ops.append(op)
            ops = merged_ops
        seen = set()
        invalid_fields = set()
        valid_fields = set()
        computed = []
        for op in ops:
            op = copy.deepcopy(op)
            field = op['field']
            old = candidate.get(field)
            op['old_value'] = old
            op.setdefault('delta', None)
            if not op.get('unit'):
                op['unit'] = '期限' if field == 'tenor' else '结构化条件'
            if field in seen:
                errors.append('MULTIPLE_OPERATIONS_FOR_FIELD')
                invalid_fields.add(field)
                valid_fields.discard(field)
                if record:
                    if field in record['fields']:
                        candidate[field] = copy.deepcopy(record['fields'][field])
                    else:
                        candidate.pop(field, None)
                continue
            seen.add(field)
            value = op.get('value')
            if op['operation'] == 'conditions':
                handler = globals().get('qc_price')
                if handler is None:
                    from huaxia.quote_conditions import qc_price as handler
                incoming = [dict(handler(c, candidate.get('rate_pct')), condition_source_message_ids=[message['message_id']]) for c in value]
                predicates = {(c['amount_condition']['operator'], c['amount_condition']['value']) for c in incoming}
                value = [c for c in candidate.get('pricing_conditions', []) if (c.get('amount_condition', {}).get('operator'), c.get('amount_condition', {}).get('value')) not in predicates] + incoming
            if any((isinstance(op.get(k), (int, float)) and (not math.isfinite(op[k])) for k in ('value', 'delta'))):
                errors.append('NUMERIC_VALUE_NOT_FINITE')
                op.update(value=None, delta=None, new_value=None)
                computed.append(op)
                continue
            if op['operation'] == 'delta':
                if old is None or isinstance(old, bool) or (not isinstance(old, (int, float))):
                    value = None
                    errors.append('BASE_VALUE_MISSING')
                else:
                    value = float(Decimal(str(old)) + Decimal(str(op['delta'])))
            if isinstance(value, (int, float)) and (not math.isfinite(value)):
                value = None
                errors.append('NUMERIC_VALUE_NOT_FINITE')
            op['new_value'] = value
            computed.append(op)
            if value is not None:
                if field == 'amount_wan' and value <= 0:
                    errors.append('NONPOSITIVE_AMOUNT')
                elif field == 'rate_pct' and (not 0 <= value <= 100):
                    errors.append('RATE_OUT_OF_RANGE')
                else:
                    candidate[field] = value
                    valid_fields.add(field)
        if not ops:
            errors.append('MODIFICATION_DETAILS_REQUIRED')
        if record and any((o['field'] == 'rate_pct' and o['new_value'] is not None for o in computed)) and candidate.get('pricing_conditions'):
            handler = globals().get('qc_price')
            if handler is None:
                from huaxia.quote_conditions import qc_price as handler
            candidate['pricing_conditions'] = [dict(handler(c, candidate['rate_pct']), base_source_message_ids=[message['message_id']]) for c in candidate['pricing_conditions']]
        applied = bool(record and (valid_fields - invalid_fields))
        version = record['version'] if record else None
        if applied:
            am_apply_candidate(state, record, candidate, message)
            changes = [{'event_type': 'amendment', 'quote_id': record['quote_id'], 'candidate_only': True}]
        elif record:
            if record['review_status'] != 'needs_clarification':
                record['baseline_fields'] = copy.deepcopy(record['fields'])
            record['review_status'] = 'needs_clarification'
            if record['entity_type'] == 'inquiry':
                state.setdefault('blocked_inquiries', {})[record['entity_id']] = message['message_id']
        proposal = {'message_id': message['message_id'], 'quote_id': record['quote_id'] if record else None, 'base_version': version, 'version': record['version'] if record else None, 'operations': computed, 'candidate_fields': candidate, 'processing_status': 'needs_clarification', 'applied_to_candidate': applied, 'issues': list(dict.fromkeys(errors or ['AMENDMENT_REVIEW_REQUIRED']))}
        proposals = [proposal]
    elif not record and present:
        status = 'needs_clarification'
    if record:
        state['message_quote_links'][message['message_id']] = [record['quote_id']]
        if intent == 'MODIFY' and message['message_id'] not in record['message_ids']:
            record['message_ids'].append(message['message_id'])
    e['_record_source'](state, message)
    state['version'] += 1
    state['last_message_id'] = message['message_id']
    if resolution != 'LATE_MESSAGE_REPLAY_REQUIRED':
        state['last_message_time'] = message['message_time']
    state['seen_message_ids'] = (state.get('seen_message_ids', []) + [message['message_id']])[-200:]
    extra = {'message_analysis': analysis, 'amendment_results': proposals}
    state.setdefault('amendment_messages', {})[message['message_id']] = copy.deepcopy(extra)
    out = e['_state_output'](state, changes, message, status)
    out.update(extra)
    if status == 'needs_clarification':
        out['issues'].append({'message_id': message['message_id'], 'code': proposals[0]['issues'][0] if proposals else resolution})
    return out


def am_finalize(out,message):
    state=out['state'];registry=state.setdefault('business_quotes',{});blocked_inqs=state.get('blocked_inquiries',{})
    # A model-originated update must follow the same review policy as lexical amendments.
    if 'message_analysis' not in out:
        for change in out.get('changes',[]):
            if change.get('event_type')!='update':continue
            iid=change.get('inquiry_id')
            record=next((r for r in registry.values() if r['entity_id']==iid),None)
            if not record:continue
            inq_obj=next((i for i in state.get('inquiries',[]) if i.get('inquiry_id')==iid),None)
            if record.get('review_status')=='needs_clarification' and iid not in blocked_inqs and (inq_obj is not None and 'AMENDMENT_REVIEW_REQUIRED' not in inq_obj.get('issues',[])):
                continue
            patch=change.get('revision',{}).get('changed_fields',{});candidate=copy.deepcopy(record['fields']);ops=[]
            for field,delta in patch.items():
                if field not in AM_FIELDS or not isinstance(delta,dict) or 'new' not in delta:continue
                previous=candidate.get(field);candidate[field]=delta['new']
                if previous is not None and previous!=delta['new']:
                    ops.append({'field':field,'operation':'set','old_value':previous,'delta':None,'new_value':delta['new'],'unit':'万元' if field=='amount_wan' else '%' if field=='rate_pct' else '字段值'})
            if ops:
                version=record['version'];am_apply_candidate(state,record,candidate,message)
                out['processing_status']='needs_clarification'
                out.setdefault('amendment_results',[]).append({'message_id':message['message_id'],'quote_id':record['quote_id'],'base_version':version,'version':record['version'],'operations':ops,'candidate_fields':candidate,'processing_status':'needs_clarification','applied_to_candidate':True,'issues':['AMENDMENT_REVIEW_REQUIRED']})
                out['message_analysis']={'intent':'MODIFY','target_quote_id':record['quote_id'],'candidate_quote_ids':[record['quote_id']],'target_resolution':'validated_model_event','reply_to_message_id':None}
            elif record['review_status']=='needs_clarification':record['fields']=candidate
    newly_amended_qids={p.get('quote_id') for p in (out.get('amendment_results') or []) if p.get('quote_id')}
    if out.get('message_analysis',{}).get('intent')=='MODIFY' and out['message_analysis'].get('target_quote_id'):
        newly_amended_qids.add(out['message_analysis']['target_quote_id'])
    blocked_inqs=state.get('blocked_inquiries',{})
    for inq in state.get('inquiries',[]):
        iid=inq.get('inquiry_id')
        qid=inq.get('business_quote_id')
        rec=registry.get(qid) if qid else next((r for r in registry.values() if r.get('entity_type')=='inquiry' and r.get('entity_id')==iid),None)
        if (
            rec is not None
            and rec.get('review_status')=='needs_clarification'
            and rec.get('quote_id') not in newly_amended_qids
            and iid not in blocked_inqs
            and 'AMENDMENT_REVIEW_REQUIRED' not in inq.get('issues',[])
        ):
            rec['review_status']='not_required'
            rec['fields']=copy.deepcopy(inq['fields'])
            rec.pop('baseline_fields',None)
            inq.pop('review_status',None)
            for cur_item in out.get('current_results',[]):
                if cur_item.get('inquiry_id')==iid:
                    cur_item.pop('review_status',None)
                    cur_item['fields']=copy.deepcopy(inq['fields'])
    registry=am_sync(state);links=state['message_quote_links'];ids=[]
    for change in out.get('changes',[]):
        entity=change.get('inquiry_id') or change.get('quote_id')
        for qid,record in registry.items():
            if entity in (record['entity_id'],qid):ids.append(qid)
    if ids:
        links[message['message_id']]=list(dict.fromkeys(ids))
        if len(set(ids))==1:state['active_business_quote_id']=ids[0]
    # Legacy event extraction also exposes business intent; an empty collateral intent is not CHAT.
    if 'message_analysis' not in out:
        kinds={c.get('event_type') for c in out.get('changes',[])}
        intent='NEW_INQUIRY' if 'open' in kinds else 'NEW_QUOTE' if 'quote' in kinds else 'SUPPLEMENT' if 'update' in kinds else 'CANCEL' if 'cancel' in kinds else 'OTHER'
        out['message_analysis']={'intent':intent,'target_quote_id':ids[0] if len(set(ids))==1 else None,'candidate_quote_ids':list(dict.fromkeys(ids)),'target_resolution':'event_sources','reply_to_message_id':message.get('reply_to_message_id')}
        out['amendment_results']=[]
    for proposal in out.get('amendment_results',[]):
        record=registry.get(proposal.get('quote_id'))
        if record and record['entity_type']=='quote' and not any(q.get('quote_id')==record['entity_id'] for q in out.get('quote_results',[])):
            item=next((q for q in state['quotes'] if q['quote_id']==record['entity_id']),None)
            if item:out.setdefault('quote_results',[]).append(copy.deepcopy(item))
    for arr,kind in [('current_results','inquiry'),('quote_results','quote')]:
        for item in out.get(arr,[]):
            entity=item.get('inquiry_id') if kind=='inquiry' else item.get('quote_id')
            record=next((r for r in registry.values() if r['entity_type']==kind and r['entity_id']==entity),None)
            if record:
                if kind=='quote':item['quote_snapshot_id']=entity
                item['quote_id']=record['quote_id'];item['quote_version']=record['version']
                if record['review_status']=='needs_clarification':
                    item['fields']=copy.deepcopy(record['fields']);item['review_status']='needs_clarification'
                    if kind=='inquiry' and item.get('status')!='cancelled':item['status']='needs_clarification'
    out['final_results']=[r for r in out.get('current_results',[]) if r.get('status')=='confirmed']
    out['business_records']=copy.deepcopy(list(registry.values()))
    out['message_intents']=list(dict.fromkeys(out.get('message_intents',[])+([out['message_analysis']['intent']] if out['message_analysis']['intent']!='OTHER' else [])))
    return out
