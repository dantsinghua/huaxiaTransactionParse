/**
 * 纯静态前端直连后端 `/v1/mq/ws` 的 Kafka MQ 实时 WebSocket 保序消费模块 (ES Module)
 * 严格遵循：所有消息的 `sendTime` 为消息真实发送时间，消费端严格按照 `(sendTime, seq)` 升序保序合并与投递渲染。
 */
export class MqRealtimeConsumer {
  constructor(apiClient, { onStatusChange = null, onEventsUpdated = null } = {}) {
    this.api = apiClient;
    this.onStatusChange = onStatusChange;
    this.onEventsUpdated = onEventsUpdated;
    this.ws = null;
    this.connected = false;
    this.source = 'kafka';
    this.kafkaBootstrap = '';
    this.kafkaConnected = false;
    this.topics = [];
    this.eventsOrdered = [];
    this.seenIds = new Set();
    this._reconnectTimer = null;
    this._manualStop = false;
  }

  start() {
    this._manualStop = false;
    this._connect();
  }

  stop() {
    this._manualStop = true;
    if (this._reconnectTimer) {
      clearTimeout(this._reconnectTimer);
      this._reconnectTimer = null;
    }
    if (this.ws) {
      try {
        this.ws.close();
      } catch (_e) {
        // ignore close error
      }
      this.ws = null;
    }
    this.connected = false;
    this._emitStatus('disconnected');
  }

  reconnect() {
    this.stop();
    this.eventsOrdered = [];
    this.seenIds.clear();
    this.start();
  }

  _emitStatus(state) {
    if (typeof this.onStatusChange === 'function') {
      this.onStatusChange({
        state,
        connected: this.connected,
        source: this.source,
        kafkaBootstrap: this.kafkaBootstrap,
        kafkaConnected: this.kafkaConnected,
        topics: this.topics,
        totalConsumed: this.eventsOrdered.length,
      });
    }
  }

  _insertSortedBySendTime(ev) {
    if (!ev || !ev.mq_message_id) return false;
    const id = String(ev.mq_message_id);
    if (this.seenIds.has(id)) return false;
    this.seenIds.add(id);

    const st = Number(ev.sendTime || 0);
    const seq = Number(ev.seq || 0);
    let lo = 0;
    let hi = this.eventsOrdered.length;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      const cur = this.eventsOrdered[mid];
      const curSt = Number(cur.sendTime || 0);
      const curSeq = Number(cur.seq || 0);
      if (curSt < st || (curSt === st && curSeq <= seq)) {
        lo = mid + 1;
      } else {
        hi = mid;
      }
    }
    this.eventsOrdered.splice(lo, 0, ev);
    if (this.eventsOrdered.length > 1200) {
      const dropped = this.eventsOrdered.shift();
      if (dropped && dropped.mq_message_id) {
        this.seenIds.delete(String(dropped.mq_message_id));
      }
    }
    return true;
  }

  getEvents({ domain = '', sessionId = '', topic = '', limit = 200 } = {}) {
    let list = this.eventsOrdered;
    if (domain) list = list.filter((e) => e.domain === domain);
    if (sessionId) list = list.filter((e) => !e.session_id || e.session_id === sessionId);
    if (topic) list = list.filter((e) => e.topic === topic);
    return list.slice(-Math.max(1, limit));
  }

  _connect() {
    if (this._manualStop || typeof WebSocket === 'undefined') return;
    if (this._reconnectTimer) {
      clearTimeout(this._reconnectTimer);
      this._reconnectTimer = null;
    }
    let wsUrl = '';
    try {
      wsUrl = this.api.buildWsUrl('/v1/mq/ws', { limit: 400 });
    } catch (_e) {
      return;
    }

    this._emitStatus('connecting');
    let sock;
    try {
      sock = new WebSocket(wsUrl);
    } catch (_err) {
      this._scheduleReconnect();
      return;
    }
    this.ws = sock;

    sock.onopen = () => {
      if (this.ws !== sock) return;
      this.connected = true;
      this._emitStatus('connected');
    };

    sock.onmessage = (msgEvt) => {
      if (this.ws !== sock) return;
      let frame = null;
      try {
        frame = JSON.parse(msgEvt.data);
      } catch (_e) {
        return;
      }
      if (!frame || typeof frame !== 'object') return;

      if (frame.type === 'mq_snapshot') {
        this.source = frame.source || this.source;
        this.kafkaBootstrap = frame.kafka_bootstrap_servers || '';
        this.kafkaConnected = Boolean(frame.kafka_consumer_connected);
        this.topics = Array.isArray(frame.topics) ? frame.topics : [];
        const added = [];
        for (const ev of frame.events || []) {
          if (this._insertSortedBySendTime(ev)) added.push(ev);
        }
        this._emitStatus('connected');
        if (typeof this.onEventsUpdated === 'function') {
          this.onEventsUpdated(this.eventsOrdered, added, true);
        }
      } else if (frame.type === 'mq_event' && frame.event) {
        const isNew = this._insertSortedBySendTime(frame.event);
        this._emitStatus('connected');
        if (isNew && typeof this.onEventsUpdated === 'function') {
          this.onEventsUpdated(this.eventsOrdered, [frame.event], false);
        }
      }
    };

    sock.onerror = () => {
      if (this.ws !== sock) return;
      this.connected = false;
    };

    sock.onclose = () => {
      if (this.ws !== sock) return;
      this.connected = false;
      this.ws = null;
      if (!this._manualStop) {
        this._emitStatus('reconnecting');
        this._scheduleReconnect();
      }
    };
  }

  _scheduleReconnect() {
    if (this._manualStop || this._reconnectTimer) return;
    this._reconnectTimer = setTimeout(() => {
      this._reconnectTimer = null;
      this._connect();
    }, 2500);
  }
}
