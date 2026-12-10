"""repo_parser 内置资金（回购）MQ 报文构造器（严格与森浦 Quebee 现券三接口隔离，解析动作内一次性序列化）。"""
from __future__ import annotations

import copy
import hashlib
import json
import os
from typing import Any

from huaxia.bond_parser.extractors import format_epoch_ms, format_trade_date_yyyymmdd

REPO_MQ_TOPIC_DEFAULT = 'huaxia.repo.parse'


def build_repo_mq_messages(
    enriched_result: dict[str, Any],
    *,
    message: dict[str, Any],
    session_id: str,
    session_epoch: str = '',
    es_resolved: dict[str, Any] | None = None,
    business_rows: list[dict[str, Any]] | None = None,
    topic_repo: str | None = None,
) -> list[dict[str, Any]]:
    """在 `repo_parser` 解析动作内构造不可变资金回购 MQ 消息（绝不进入现券森浦三套队列）。"""
    if enriched_result.get('processing_status') in ('security_blocked', 'duplicate'):
        return []

    topic = (topic_repo or os.environ.get('MQ_TOPIC_REPO') or REPO_MQ_TOPIC_DEFAULT).strip()
    msg_id = str(message.get('message_id') or '')
    raw_text = str(message.get('raw_text') or '')
    msg_dir = str(message.get('message_direction') or 'sent').strip().lower()
    is_sent = (msg_dir == 'sent')
    our_name = str(message.get('our_trader_name') or message.get('source_account_id') or '华夏资金交易员').strip()
    peer_name = str(message.get('counterparty_name') or '对手方资金台').strip()
    raw_st = message.get('send_time_ms') if message.get('send_time_ms') is not None else message.get('sendTime')
    eff_time_src = raw_st if (raw_st is not None and str(raw_st).strip() != '') else message.get('message_time')
    send_time_ms = format_epoch_ms(eff_time_src)
    trade_date = format_trade_date_yyyymmdd(eff_time_src)

    fuzzy_info = enriched_result.get('fuzzy_entity_recognitions') or {}
    es_info = es_resolved or enriched_result.get('es_entity_recognitions') or {}

    deals = [
        {
            'deal_id': d.get('deal_id'),
            'inquiry_id': d.get('inquiry_id'),
            'status': d.get('status'),
            'version': d.get('version', 1),
            'confirmation_stage': d.get('confirmation_stage'),
            'fields': copy.deepcopy(d.get('fields') or {}),
        }
        for d in (enriched_result.get('deal_results') or [])
        if isinstance(d, dict)
    ]
    inquiries = [
        {
            'inquiry_id': i.get('inquiry_id'),
            'status': i.get('status'),
            'version': i.get('version', 1),
            'missing_fields': list(i.get('missing_fields') or []),
            'fields': copy.deepcopy(i.get('fields') or {}),
        }
        for i in (enriched_result.get('current_results') or [])
        if isinstance(i, dict) and i.get('inquiry_id')
    ]
    quotes = [
        copy.deepcopy(q)
        for q in (enriched_result.get('quote_results') or [])
        if isinstance(q, dict)
    ]
    collaterals = [
        copy.deepcopy(c)
        for c in (enriched_result.get('collateral_results') or [])
        if isinstance(c, dict)
    ]

    if not (deals or inquiries or quotes or collaterals or fuzzy_info.get('matches')):
        return []

    payload = {
        'schemaVersion': 'huaxia.repo.mq.v1',
        'eventType': 'repo_parse_result',
        'domain': 'money_market',
        'parserService': 'repo_parser',
        'sessionID': session_id,
        'msgID': msg_id,
        'sendTime': send_time_ms,
        'tradeDate': trade_date,
        'messageDirection': msg_dir,
        'fromName': our_name if is_sent else peer_name,
        'toName': peer_name if is_sent else our_name,
        'origMsg': raw_text,
        'intents': list(enriched_result.get('message_intents') or []),
        'data': {
            'deals': deals,
            'inquiries': inquiries,
            'quotes': quotes,
            'collaterals': collaterals,
            'businessRows': copy.deepcopy(business_rows or []),
            'entities': {
                'ourAccountEntity': copy.deepcopy(es_info.get('our_account_entity')),
                'counterpartyAccountEntity': copy.deepcopy(es_info.get('counterparty_account_entity')),
                'counterpartyInstitutionEntity': copy.deepcopy(es_info.get('counterparty_institution_entity')),
                'products': copy.deepcopy(fuzzy_info.get('products') or []),
                'plans': copy.deepcopy(fuzzy_info.get('plans') or []),
                'institutions': copy.deepcopy(fuzzy_info.get('institutions') or []),
                'bonds': copy.deepcopy(fuzzy_info.get('bonds') or []),
                'matches': copy.deepcopy(fuzzy_info.get('matches') or []),
            },
        },
    }

    payload_json = json.dumps(payload, ensure_ascii=False, allow_nan=False)
    payload_sha256 = hashlib.sha256(payload_json.encode('utf-8')).hexdigest()
    id_seed = f'mq-repo|{topic}|{session_id}|{session_epoch}|{msg_id}'
    mq_id = 'mq-' + hashlib.sha256(id_seed.encode('utf-8')).hexdigest()[:28]

    return [{
        'mq_message_id': mq_id,
        'topic': topic,
        'route': 'repo_result',
        'domain': 'money_market',
        'parser_service': 'repo_parser',
        'partition_key': f'money_market::{session_id}',
        'message_id': msg_id,
        'sub_key': 'repo-0',
        'send_time_ms': int(send_time_ms),
        'payload': payload,
        'payload_json': payload_json,
        'payload_sha256': payload_sha256,
    }]
