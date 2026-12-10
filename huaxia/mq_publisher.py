"""解析结果 MQ 待投递暂存模块（支持 bond_parser 现券与 repo_parser 资金统一入队，预留外部 MQ 格式与传输适配器）。

设计约定：
1. 下游具体 MQ 协议格式给出前，统一以 `mq-staging-1.0` 标准信封准备好全量业务可感知字段、独立成交单（`bd-...` / `rd-...`）、询价单（`si-...` / `i-...`）、行情单、快路径标记与规则/模型冲突风险标记；
2. 默认持久化写入关系库 `hx_mq_outbox`（`status='staged'`）与内存环形队列，保证多会话并发安全、同会话按 `turn_no` 严格保序且重启不丢数据；
3. 后续接入具体 MQ（Kafka / RocketMQ / RabbitMQ / 行内自定义总线）时，仅需注入 `wire_formatter` 与 `transport` 即可平滑投递。
"""
from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import threading
from typing import Any, Callable


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z'


def make_mq_event_id(domain: str, session_id: str, session_epoch: str, message_id: str) -> str:
    digest = hashlib.sha256(f'mq|{domain}|{session_id}|{session_epoch}|{message_id}'.encode('utf-8')).hexdigest()[:24]
    return f'mq-{digest}'


def build_mq_staging_envelope(
    *,
    domain: str,
    session_id: str,
    session_epoch: str,
    turn_no: int,
    message: dict[str, Any],
    engine_result: dict[str, Any],
    business_rows: list[dict[str, Any]],
    fast_path: bool,
    risk_flags: list[dict[str, Any]],
    execution_engine: str,
    collector_id: str | None = None,
    route_decision: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """构造下游系统可直接消费的标准化 MQ 预备载荷。"""
    is_bond = (domain == 'spot_bond')
    topic = 'huaxia.parse.bond' if is_bond else 'huaxia.parse.repo'
    parser_service = 'bond_parser' if is_bond else 'repo_parser'
    mid = str(message.get('message_id') or '')
    event_id = make_mq_event_id(domain, session_id, session_epoch, mid)

    deals = [
        {
            'deal_id': d.get('deal_id'),
            'inquiry_id': d.get('inquiry_id'),
            'status': d.get('status'),
            'version': d.get('version', 1),
            'confirmation_stage': d.get('confirmation_stage'),
            'fields': d.get('fields') or {},
        }
        for d in (engine_result.get('deal_results') or [])
        if isinstance(d, dict)
    ]
    inquiries = [
        {
            'inquiry_id': i.get('inquiry_id'),
            'status': i.get('status'),
            'version': i.get('version', 1),
            'fields': i.get('fields') or {},
        }
        for i in (engine_result.get('current_results') or [])
        if isinstance(i, dict) and i.get('inquiry_id') and not i.get('deal_id')
    ]
    quotes = [
        {
            'quote_id': q.get('quote_id'),
            'status': q.get('status', 'active'),
            'fields': q.get('fields') if isinstance(q.get('fields'), dict) else q,
        }
        for q in (engine_result.get('quote_results') or [])
        if isinstance(q, dict)
    ]

    return {
        'schema_version': 'mq-staging-1.0',
        'event_id': event_id,
        'topic': topic,
        'parser_service': parser_service,
        'collector_id': collector_id or str(message.get('collector_id') or ''),
        'route_decision': dict(route_decision) if isinstance(route_decision, dict) else None,
        'domain': domain,
        'session_id': session_id,
        'session_epoch': session_epoch,
        'turn_no': int(turn_no),
        'partition_key': f'{domain}::{session_id}',
        'message': {
            'message_id': mid,
            'conversation_id': message.get('conversation_id') or session_id,
            'message_direction': message.get('message_direction'),
            'sender_id': message.get('sender_id'),
            'sender_name': message.get('sender_name'),
            'counterparty_name': message.get('counterparty_name'),
            'message_time': message.get('message_time'),
            'raw_text': message.get('raw_text'),
        },
        'execution': {
            'engine': execution_engine,
            'fast_path': bool(fast_path),
            'risk_flags': list(risk_flags or []),
            'has_risk_conflict': bool(risk_flags),
        },
        'business_rows': list(business_rows or []),
        'deals': deals,
        'inquiries': inquiries,
        'quotes': quotes,
        'staged_at': _utc_now_iso(),
    }


class MqStagingPublisher:
    """线程安全的 MQ 暂存与可插拔发布中心（支持数据库 Outbox + 可选 JSONL 文件 + 外部 Broker Transport）。"""

    def __init__(
        self,
        *,
        db_store: Any | None = None,
        spool_path: Path | str | None = None,
        wire_formatter: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        transport: Callable[[str, str, dict[str, Any]], bool] | None = None,
        max_memory_items: int = 2000,
    ) -> None:
        self.db_store = db_store
        self.spool_path = Path(spool_path) if spool_path else None
        self.wire_formatter = wire_formatter
        self.transport = transport
        self._lock = threading.Lock()
        self._recent: deque[dict[str, Any]] = deque(maxlen=max(64, int(max_memory_items)))
        self._counts: dict[str, int] = {'total': 0, 'spot_bond': 0, 'money_market': 0, 'with_deals': 0, 'with_risk_flags': 0}

    def stage_parsed_turn(
        self,
        *,
        domain: str,
        session_id: str,
        session_epoch: str,
        turn_no: int,
        message: dict[str, Any],
        engine_result: dict[str, Any],
        business_rows: list[dict[str, Any]],
        fast_path: bool,
        risk_flags: list[dict[str, Any]],
        execution_engine: str,
        collector_id: str | None = None,
        route_decision: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        envelope = build_mq_staging_envelope(
            domain=domain,
            session_id=session_id,
            session_epoch=session_epoch,
            turn_no=turn_no,
            message=message,
            engine_result=engine_result,
            business_rows=business_rows,
            fast_path=fast_path,
            risk_flags=risk_flags,
            execution_engine=execution_engine,
            collector_id=collector_id,
            route_decision=route_decision,
        )
        wire_payload = self.wire_formatter(envelope) if callable(self.wire_formatter) else envelope
        status = 'staged'
        last_error: str | None = None

        if callable(self.transport):
            try:
                ok = bool(self.transport(envelope['topic'], envelope['partition_key'], wire_payload))
                status = 'published' if ok else 'retry_pending'
            except Exception as exc:  # noqa: BLE001
                status = 'retry_pending'
                last_error = f'{type(exc).__name__}:{exc}'[:250]

        rec = {
            'event_id': envelope['event_id'],
            'topic': envelope['topic'],
            'parser_service': envelope['parser_service'],
            'domain': domain,
            'session_id': session_id,
            'session_epoch': session_epoch,
            'turn_no': int(turn_no),
            'message_id': str(message.get('message_id') or ''),
            'partition_key': envelope['partition_key'],
            'fast_path': bool(fast_path),
            'has_deal': bool(envelope['deals']),
            'has_risk_conflict': bool(risk_flags),
            'status': status,
            'last_error': last_error,
            'payload': wire_payload,
            'created_at': envelope['staged_at'],
        }

        if self.db_store is not None and hasattr(self.db_store, 'save_mq_outbox_record'):
            self.db_store.save_mq_outbox_record(rec)

        if self.spool_path is not None:
            with self._lock:
                self.spool_path.parent.mkdir(parents=True, exist_ok=True)
                with self.spool_path.open('a', encoding='utf-8') as sf:
                    sf.write(json.dumps(rec, ensure_ascii=False) + '\n')

        with self._lock:
            self._recent.appendleft(rec)
            self._counts['total'] += 1
            self._counts[domain] = self._counts.get(domain, 0) + 1
            if rec['has_deal']:
                self._counts['with_deals'] += 1
            if rec['has_risk_conflict']:
                self._counts['with_risk_flags'] += 1
        return rec

    def list_staged(
        self,
        *,
        domain: str | None = None,
        topic: str | None = None,
        session_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        if self.db_store is not None and hasattr(self.db_store, 'list_mq_outbox_records'):
            return self.db_store.list_mq_outbox_records(
                domain=domain,
                topic=topic,
                session_id=session_id,
                status=status,
                limit=limit,
            )
        with self._lock:
            items = list(self._recent)
        if domain:
            items = [x for x in items if x.get('domain') == domain]
        if topic:
            items = [x for x in items if x.get('topic') == topic]
        if session_id:
            items = [x for x in items if x.get('session_id') == session_id]
        if status:
            items = [x for x in items if x.get('status') == status]
        return items[: max(1, min(int(limit), 500))]

    def stats_snapshot(self) -> dict[str, Any]:
        if self.db_store is not None and hasattr(self.db_store, 'mq_outbox_counts_snapshot'):
            return {
                'mode': 'broker' if callable(self.transport) else 'staged_outbox',
                'counts': self.db_store.mq_outbox_counts_snapshot(),
            }
        with self._lock:
            return {
                'mode': 'broker' if callable(self.transport) else 'staged_memory',
                'counts': dict(self._counts),
            }
