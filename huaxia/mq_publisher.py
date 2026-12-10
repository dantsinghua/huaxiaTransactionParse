"""解析结果零篡改 Kafka MQ 消息队列发布与 Outbox 持久化模块（纯标准库）。

核心红线（严格执行《14-森浦Quebee三接口适配.md》与 Kafka 实时消费规范）：
1. 所有 MQ 报文格式与业务字段（现券森浦 Quebee 三接口：询价 `quebee.inquiry` / 批量行情 `quebee.quote_new` / 成交 `quebee.deal_details`，
   以及独立隔离的资金回购 `huaxia.repo.parse`）均已在 `bond_parser`、`repo_parser` 解析动作内一次性构造并序列化为 `payload_json`；
2. 所有消息的 `sendTime` 均严格等于消息真实发送时间（毫秒时间戳），写入 Kafka Record 时间戳并驱动消费端按 `sendTime` 升序消费；
3. 资金回购报文严禁进入现券森浦三套队列（硬校验拦截）；
4. 从 `bond_parser` / `repo_parser` 输出进入 MQ 队列、落库 `hx_mq_outbox`、退避重试到写入 Kafka Broker 全链路，
   **严禁修改任何结果载荷字段或字节**（发送前后强制校验 `payload_sha256` 一致）。
"""
from __future__ import annotations

from collections import deque
import copy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable
import urllib.error
import urllib.request

from huaxia.kafka_wire import PureKafkaProducer

QUEBEE_SPOT_TOPICS: frozenset[str] = frozenset({
    'quebee.inquiry',
    'quebee.quote_new',
    'quebee.deal_details',
})


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z'


def _epoch_ms_now() -> int:
    return int(time.time() * 1000)


class ImmutablePayloadViolationError(RuntimeError):
    """当检测到 MQ 待发送载荷与解析阶段锁定的 SHA-256 不一致，或资金消息越界进入现券森浦三队列时抛出。"""


def build_http_mq_bridge_transport(
    gateway_url: str,
    *,
    api_key: str = '',
    timeout_s: float = 10.0,
) -> Callable[[str, str, bytes], bool]:
    clean_url = str(gateway_url).rstrip('/')
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _send(topic: str, partition_key: str, raw_payload_bytes: bytes) -> bool:
        hdrs = {
            'Content-Type': 'application/json; charset=utf-8',
            'X-Huaxia-MQ-Topic': topic,
            'X-Huaxia-MQ-Partition-Key': partition_key,
            'X-Huaxia-Payload-SHA256': hashlib.sha256(raw_payload_bytes).hexdigest(),
        }
        if api_key:
            hdrs['Authorization'] = f'Bearer {api_key}'
        req = urllib.request.Request(clean_url, data=raw_payload_bytes, headers=hdrs, method='POST')
        with opener.open(req, timeout=timeout_s) as resp:
            return 200 <= resp.status < 300

    return _send


def _extract_send_time_ms(payload_json: str, explicit_ms: int | None = None) -> int:
    if isinstance(explicit_ms, int) and not isinstance(explicit_ms, bool) and explicit_ms > 0:
        return explicit_ms
    try:
        doc = json.loads(payload_json)
        if isinstance(doc, dict):
            st = doc.get('sendTime')
            if isinstance(st, (int, float)) and not isinstance(st, bool) and st > 0:
                return int(st)
            if isinstance(st, str) and st.strip():
                if st.strip().isdigit():
                    return int(st.strip())
                dt = datetime.fromisoformat(st.strip().replace('Z', '+00:00'))
                return int(dt.timestamp() * 1000)
            data = doc.get('data')
            if isinstance(data, dict):
                fq = data.get('fqUpdateTime')
                if isinstance(fq, (int, float)) and not isinstance(fq, bool) and fq > 0:
                    return int(fq)
    except Exception:  # noqa: BLE001
        pass
    return _epoch_ms_now()


class MqQueuePublisher:
    """线程安全的零篡改 Kafka MQ 消息队列与 Outbox 发布中心。"""

    def __init__(
        self,
        *,
        db_store: Any | None = None,
        spool_path: Path | str | None = None,
        kafka_bootstrap_servers: str | None = None,
        kafka_producer: PureKafkaProducer | None = None,
        ws_hub: Any | None = None,
        transport: Callable[[str, str, bytes], bool] | None = None,
        max_attempts: int = 8,
        retry_base_ms: int = 1500,
        max_memory_items: int = 2000,
    ) -> None:
        self.db_store = db_store
        self.spool_path = Path(spool_path) if spool_path else None
        self.kafka_bootstrap_servers = (kafka_bootstrap_servers or '').strip()
        self.kafka_producer = kafka_producer or (
            PureKafkaProducer(self.kafka_bootstrap_servers) if self.kafka_bootstrap_servers else None
        )
        self.ws_hub = ws_hub
        self.transport = transport
        self.max_attempts = max(1, int(max_attempts))
        self.retry_base_ms = max(100, int(retry_base_ms))
        self._lock = threading.Lock()
        self._recent: deque[dict[str, Any]] = deque(maxlen=max(64, int(max_memory_items)))
        self._by_id: dict[str, dict[str, Any]] = {}
        self._counts: dict[str, int] = {'total': 0}

    @classmethod
    def from_env(
        cls,
        env: dict[str, str] | None = None,
        *,
        db_store: Any | None = None,
        spool_path: Path | str | None = None,
        ws_hub: Any | None = None,
    ) -> 'MqQueuePublisher':
        src = os.environ if env is None else env
        kafka_bs = str(src.get('KAFKA_BOOTSTRAP_SERVERS') or '').strip()
        gw_url = str(src.get('MQ_HTTP_GATEWAY_URL') or '').strip()
        gw_key = str(src.get('MQ_HTTP_GATEWAY_API_KEY') or '').strip()
        transport = build_http_mq_bridge_transport(gw_url, api_key=gw_key) if gw_url else None
        return cls(
            db_store=db_store,
            spool_path=spool_path,
            kafka_bootstrap_servers=kafka_bs,
            ws_hub=ws_hub,
            transport=transport,
            max_attempts=int(src.get('MQ_OUTBOX_MAX_ATTEMPTS') or src.get('OUTBOX_MAX_ATTEMPTS') or '8'),
            retry_base_ms=int(src.get('MQ_OUTBOX_RETRY_BASE_MS') or src.get('OUTBOX_RETRY_BASE_MS') or '1500'),
        )

    def close(self) -> None:
        if self.kafka_producer is not None:
            self.kafka_producer.close()
        if self.ws_hub is not None and hasattr(self.ws_hub, 'stop'):
            self.ws_hub.stop()

    @staticmethod
    def _verify_immutable_item(
        domain: str,
        topic: str,
        parser_service: str,
        payload_json: str,
        expected_sha256: str,
    ) -> bytes:
        if (domain == 'money_market' or parser_service == 'repo_parser') and (
            topic in QUEBEE_SPOT_TOPICS or topic.startswith('quebee.')
        ):
            raise ImmutablePayloadViolationError(f'REPO_FORBIDDEN_IN_QUEBEE_SPOT_QUEUES:{topic}')
        raw_bytes = payload_json.encode('utf-8')
        actual_sha = hashlib.sha256(raw_bytes).hexdigest()
        if expected_sha256 and actual_sha != expected_sha256:
            raise ImmutablePayloadViolationError(
                f'MQ_PAYLOAD_MUTATION_DETECTED:expected={expected_sha256},actual={actual_sha}'
            )
        return raw_bytes

    def _deliver_raw_bytes(
        self,
        *,
        mq_message_id: str,
        domain: str,
        route: str,
        session_id: str,
        topic: str,
        partition_key: str,
        raw_bytes: bytes,
        payload_sha256: str,
        send_time_ms: int,
        prior_attempts: int = 0,
    ) -> tuple[str, int, str | None, str | None, int, int | None, int | None]:
        """将原始不可变字节推送至真实 Kafka Broker 或自定义 Transport。"""
        if self.kafka_producer is None and not callable(self.transport):
            return 'staged', int(prior_attempts), None, None, 0, None, None

        attempts = int(prior_attempts) + 1
        err: str | None = None
        if self.kafka_producer is not None:
            try:
                k_res = self.kafka_producer.send_immutable(
                    topic,
                    partition_key,
                    raw_bytes,
                    send_time_ms=int(send_time_ms),
                    headers=[
                        ('mq_message_id', mq_message_id.encode('utf-8')),
                        ('domain', domain.encode('utf-8')),
                        ('route', route.encode('utf-8')),
                        ('session_id', session_id.encode('utf-8')),
                        ('payload_sha256', payload_sha256.encode('utf-8')),
                        ('send_time_ms', str(int(send_time_ms)).encode('utf-8')),
                    ],
                )
                return (
                    'published',
                    attempts,
                    None,
                    _utc_now_iso(),
                    0,
                    int(k_res['partition']),
                    int(k_res['offset']),
                )
            except Exception as exc:  # noqa: BLE001
                err = f'Kafka:{type(exc).__name__}:{exc}'[:240]
        elif callable(self.transport):
            try:
                ok = bool(self.transport(topic, partition_key, raw_bytes))
                if ok:
                    return 'published', attempts, None, _utc_now_iso(), 0, None, None
                err = 'TRANSPORT_RETURNED_FALSE'
            except urllib.error.HTTPError as he:
                err = f'HTTP_{he.code}'
                if he.code < 500 and he.code not in (408, 429):
                    return 'dead_letter', attempts, err, None, 0, None, None
            except Exception as exc:  # noqa: BLE001
                err = f'{type(exc).__name__}:{exc}'[:240]

        if attempts < self.max_attempts:
            backoff_ms = min(300_000, self.retry_base_ms * (2 ** max(0, attempts - 1)))
            return 'retry_pending', attempts, err, None, _epoch_ms_now() + backoff_ms, None, None
        return 'dead_letter', attempts, err, None, 0, None, None

    def enqueue_prebuilt_messages(
        self,
        *,
        domain: str,
        session_id: str,
        session_epoch: str,
        turn_no: int,
        mq_messages: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """按 `sendTime` 升序将 `bond_parser` 或 `repo_parser` 构造完毕的 `mq_messages` 原样写入 Kafka / Outbox（零数据篡改）。"""
        records: list[dict[str, Any]] = []
        now_iso = _utc_now_iso()

        # 若单批含多条，先按消息真实 sendTime 升序排列
        ordered_inputs = sorted(
            [m for m in (mq_messages or []) if isinstance(m, dict)],
            key=lambda m: _extract_send_time_ms(str(m.get('payload_json') or '{}'), m.get('send_time_ms')),
        )

        for item in ordered_inputs:
            topic = str(item['topic'])
            route = str(item.get('route') or '')
            parser_service = str(item.get('parser_service') or ('bond_parser' if domain == 'spot_bond' else 'repo_parser'))
            payload_json = str(item['payload_json'])
            payload_sha256 = str(item['payload_sha256'])
            raw_bytes = self._verify_immutable_item(domain, topic, parser_service, payload_json, payload_sha256)
            send_time_ms = _extract_send_time_ms(payload_json, item.get('send_time_ms'))
            payload_view = json.loads(payload_json)
            mq_id = str(item['mq_message_id'])
            partition_key = str(item.get('partition_key') or f'{domain}::{session_id}')
            message_id = str(item.get('message_id') or '')

            status, attempts, last_error, published_at, next_retry_ms, k_part, k_off = self._deliver_raw_bytes(
                mq_message_id=mq_id,
                domain=domain,
                route=route,
                session_id=session_id,
                topic=topic,
                partition_key=partition_key,
                raw_bytes=raw_bytes,
                payload_sha256=payload_sha256,
                send_time_ms=send_time_ms,
                prior_attempts=0,
            )

            rec = {
                'mq_message_id': mq_id,
                'topic': topic,
                'route': route,
                'parser_service': parser_service,
                'domain': domain,
                'session_id': session_id,
                'session_epoch': session_epoch,
                'turn_no': int(turn_no),
                'message_id': message_id,
                'partition_key': partition_key,
                'send_time_ms': send_time_ms,
                'kafka_partition': k_part,
                'kafka_offset': k_off,
                'payload_json': payload_json,
                'payload_sha256': payload_sha256,
                'payload': payload_view,
                'status': status,
                'attempts': attempts,
                'max_attempts': self.max_attempts,
                'next_retry_at_ms': next_retry_ms,
                'last_error': last_error,
                'created_at': now_iso,
                'published_at': published_at,
                'updated_at': now_iso,
            }

            if self.db_store is not None and hasattr(self.db_store, 'save_mq_outbox_record'):
                self.db_store.save_mq_outbox_record(rec)

            if self.spool_path is not None:
                with self._lock:
                    self.spool_path.parent.mkdir(parents=True, exist_ok=True)
                    with self.spool_path.open('a', encoding='utf-8') as sf:
                        sf.write(json.dumps({k: v for k, v in rec.items() if k != 'payload'}, ensure_ascii=False) + '\n')

            with self._lock:
                self._recent.appendleft(rec)
                self._by_id[mq_id] = rec
                while len(self._by_id) > self._recent.maxlen * 2:
                    oldest_k = next(iter(self._by_id))
                    self._by_id.pop(oldest_k, None)
                self._counts['total'] = self._counts.get('total', 0) + 1
                self._counts[f'{topic}:{status}'] = self._counts.get(f'{topic}:{status}', 0) + 1

            if self.ws_hub is not None and hasattr(self.ws_hub, 'ingest_local_record'):
                self.ws_hub.ingest_local_record(rec)

            records.append(copy.deepcopy(rec))
        return records

    def publish_existing_record(self, rec: dict[str, Any]) -> dict[str, Any]:
        raw_bytes = self._verify_immutable_item(
            str(rec['domain']),
            str(rec['topic']),
            str(rec['parser_service']),
            str(rec['payload_json']),
            str(rec['payload_sha256']),
        )
        send_time_ms = _extract_send_time_ms(str(rec['payload_json']), rec.get('send_time_ms'))
        prior = int(rec.get('attempts') or 0)
        if prior >= self.max_attempts:
            prior = 0
        status, attempts, last_error, published_at, next_retry_ms, k_part, k_off = self._deliver_raw_bytes(
            mq_message_id=str(rec['mq_message_id']),
            domain=str(rec['domain']),
            route=str(rec.get('route') or ''),
            session_id=str(rec['session_id']),
            topic=str(rec['topic']),
            partition_key=str(rec['partition_key']),
            raw_bytes=raw_bytes,
            payload_sha256=str(rec['payload_sha256']),
            send_time_ms=send_time_ms,
            prior_attempts=prior,
        )
        updated = {
            **rec,
            'send_time_ms': send_time_ms,
            'kafka_partition': k_part if k_part is not None else rec.get('kafka_partition'),
            'kafka_offset': k_off if k_off is not None else rec.get('kafka_offset'),
            'payload': json.loads(rec['payload_json']),
            'status': status,
            'attempts': attempts,
            'max_attempts': self.max_attempts,
            'next_retry_at_ms': next_retry_ms,
            'last_error': last_error,
            'published_at': published_at or rec.get('published_at'),
            'updated_at': _utc_now_iso(),
        }
        if self.db_store is not None and hasattr(self.db_store, 'update_mq_outbox_delivery_state'):
            self.db_store.update_mq_outbox_delivery_state(updated)
        with self._lock:
            self._by_id[updated['mq_message_id']] = updated
            self._counts[f"{updated['topic']}:{status}"] = self._counts.get(f"{updated['topic']}:{status}", 0) + 1
        if self.ws_hub is not None and hasattr(self.ws_hub, 'ingest_local_record'):
            self.ws_hub.ingest_local_record(updated)
        return copy.deepcopy(updated)

    def retry_by_id(self, mq_message_id: str) -> dict[str, Any] | None:
        rec = None
        if self.db_store is not None and hasattr(self.db_store, 'get_mq_outbox_record'):
            rec = self.db_store.get_mq_outbox_record(mq_message_id)
        if rec is None:
            with self._lock:
                rec = copy.deepcopy(self._by_id.get(mq_message_id))
        if rec is None:
            return None
        return self.publish_existing_record(rec)

    def drain(self, *, max_items: int = 100) -> dict[str, Any]:
        if self.kafka_producer is None and not callable(self.transport):
            return {'drained': 0, 'stats': self.stats_snapshot()}
        drained = 0
        limit = max(1, min(int(max_items), 500))
        if self.db_store is not None and hasattr(self.db_store, 'claim_due_mq_outbox_records'):
            due_items = self.db_store.claim_due_mq_outbox_records(limit=limit)
            due_items.sort(key=lambda r: _extract_send_time_ms(str(r.get('payload_json') or '{}'), r.get('send_time_ms')))
            for item in due_items:
                self.publish_existing_record(item)
                drained += 1
        else:
            now_ms = _epoch_ms_now()
            with self._lock:
                candidates = [
                    copy.deepcopy(x)
                    for x in reversed(self._recent)
                    if x.get('status') in ('staged', 'retry_pending') and int(x.get('next_retry_at_ms') or 0) <= now_ms
                ][:limit]
            candidates.sort(key=lambda r: _extract_send_time_ms(str(r.get('payload_json') or '{}'), r.get('send_time_ms')))
            for item in candidates:
                self.publish_existing_record(item)
                drained += 1
        return {'drained': drained, 'stats': self.stats_snapshot()}

    def list_messages(
        self,
        *,
        domain: str | None = None,
        topic: str | None = None,
        route: str | None = None,
        session_id: str | None = None,
        status: str | None = None,
        order_by_send_time: bool = True,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        if self.db_store is not None and hasattr(self.db_store, 'list_mq_outbox_records'):
            items = self.db_store.list_mq_outbox_records(
                domain=domain,
                topic=topic,
                route=route,
                session_id=session_id,
                status=status,
                limit=limit,
                offset=offset,
            )
            for it in items:
                it['send_time_ms'] = _extract_send_time_ms(str(it.get('payload_json') or '{}'), it.get('send_time_ms'))
        else:
            with self._lock:
                items = [copy.deepcopy(x) for x in self._recent]
            if domain:
                items = [x for x in items if x.get('domain') == domain]
            if topic:
                items = [x for x in items if x.get('topic') == topic]
            if route:
                items = [x for x in items if x.get('route') == route]
            if session_id:
                items = [x for x in items if x.get('session_id') == session_id]
            if status:
                items = [x for x in items if x.get('status') == status]
            off = max(0, int(offset))
            lim = max(1, min(int(limit), 500))
            items = items[off : off + lim]
        if order_by_send_time:
            items.sort(key=lambda r: (int(r.get('send_time_ms') or 0), int(r.get('turn_no') or 0)))
        return items

    def stats_snapshot(self) -> dict[str, Any]:
        mode = 'kafka' if self.kafka_producer is not None else ('broker' if callable(self.transport) else ('staged_outbox' if self.db_store is not None else 'staged_memory'))
        topics = {
            'spot_inquiry': os.environ.get('MQ_TOPIC_BOND_INQUIRY', 'quebee.inquiry'),
            'spot_quote': os.environ.get('MQ_TOPIC_BOND_QUOTE', 'quebee.quote_new'),
            'spot_deal': os.environ.get('MQ_TOPIC_BOND_DEAL', 'quebee.deal_details'),
            'repo_deal': os.environ.get('MQ_TOPIC_REPO_DEAL') or os.environ.get('MQ_TOPIC_REPO') or 'huaxia.repo.deal',
            'repo_quote': os.environ.get('MQ_TOPIC_REPO_QUOTE', 'huaxia.repo.quote'),
            'repo_collateral_match': os.environ.get('MQ_TOPIC_REPO_COLLATERAL_MATCH', 'huaxia.repo.collateral.match'),
            'repo_collateral_verify': os.environ.get('MQ_TOPIC_REPO_COLLATERAL_VERIFY', 'huaxia.repo.collateral.verify'),
            'repo_message': os.environ.get('MQ_TOPIC_REPO_MESSAGE', 'huaxia.repo.message'),
        }
        ws_snap = self.ws_hub.status_snapshot() if (self.ws_hub is not None and hasattr(self.ws_hub, 'status_snapshot')) else None
        if self.db_store is not None and hasattr(self.db_store, 'mq_outbox_counts_snapshot'):
            return {
                'mode': mode,
                'kafka_bootstrap_servers': self.kafka_bootstrap_servers,
                'topics': topics,
                'counts': self.db_store.mq_outbox_counts_snapshot(),
                'ws_consumer': ws_snap,
            }
        with self._lock:
            return {
                'mode': mode,
                'kafka_bootstrap_servers': self.kafka_bootstrap_servers,
                'topics': topics,
                'counts': dict(self._counts),
                'ws_consumer': ws_snap,
            }
