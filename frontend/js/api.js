/**
 * 前后端彻底分离：纯后端 REST API 客户端 (直连 msg_receiver /v1/*，零 Python BFF 依赖)
 */
const STORAGE_URL_KEY = 'huaxia.apiBaseUrl';
const STORAGE_TOKEN_KEY = 'huaxia.apiKey';

export class BackendApiClient {
  constructor() {
    const runtimeCfg = window.HUAXIA_FRONTEND_CONFIG || {};
    const savedUrl = window.localStorage?.getItem(STORAGE_URL_KEY);
    const savedKey = window.localStorage?.getItem(STORAGE_TOKEN_KEY);
    this.baseUrl = this._normalizeBaseUrl(savedUrl !== null ? savedUrl : (runtimeCfg.apiBaseUrl ?? 'http://127.0.0.1:18181'));
    this.apiKey = (savedKey !== null ? savedKey : (runtimeCfg.apiKey ?? '')).trim();
  }

  _normalizeBaseUrl(url) {
    const s = String(url || '').trim();
    return s.replace(/\/+$/, '');
  }

  setConnection(baseUrl, apiKey) {
    this.baseUrl = this._normalizeBaseUrl(baseUrl);
    this.apiKey = String(apiKey || '').trim();
    try {
      window.localStorage?.setItem(STORAGE_URL_KEY, this.baseUrl);
      window.localStorage?.setItem(STORAGE_TOKEN_KEY, this.apiKey);
    } catch (_e) {
      // ignore storage quota errors
    }
  }

  buildUrl(path) {
    return `${this.baseUrl}${path}`;
  }

  buildDownloadUrl(path) {
    const base = this.buildUrl(path);
    if (!this.apiKey) return base;
    const sep = base.includes('?') ? '&' : '?';
    return `${base}${sep}api_key=${encodeURIComponent(this.apiKey)}`;
  }

  buildWsUrl(path = '/v1/mq/ws', params = {}) {
    let base = this.baseUrl;
    if (!base && typeof window !== 'undefined' && window.location) {
      base = `${window.location.protocol}//${window.location.host}`;
    }
    const wsBase = String(base || 'http://127.0.0.1:18181')
      .replace(/^https:\/\//i, 'wss://')
      .replace(/^http:\/\//i, 'ws://')
      .replace(/\/+$/, '');
    const qs = new URLSearchParams();
    Object.entries(params || {}).forEach(([k, v]) => {
      if (v !== undefined && v !== null && v !== '') qs.set(k, String(v));
    });
    if (this.apiKey) {
      qs.set('api_key', this.apiKey);
    }
    const qStr = qs.toString();
    return `${wsBase}${path}${qStr ? '?' + qStr : ''}`;
  }

  _headers(extra = {}) {
    const h = { Accept: 'application/json', ...extra };
    if (this.apiKey) {
      h.Authorization = `Bearer ${this.apiKey}`;
    }
    return h;
  }

  async requestJson(method, path, body = undefined) {
    const opts = {
      method,
      headers: this._headers(body !== undefined ? { 'Content-Type': 'application/json; charset=utf-8' } : {}),
    };
    if (body !== undefined) {
      opts.body = JSON.stringify(body);
    }
    const resp = await fetch(this.buildUrl(path), opts);
    let data = {};
    try {
      data = await resp.json();
    } catch (_e) {
      data = { error: `HTTP_${resp.status}` };
    }
    return { ok: resp.ok, status: resp.status, data };
  }

  async requestBinary(method, path, arrayBuffer, contentType = 'application/octet-stream') {
    const resp = await fetch(this.buildUrl(path), {
      method,
      headers: this._headers({ 'Content-Type': contentType }),
      body: arrayBuffer,
    });
    let data = {};
    try {
      data = await resp.json();
    } catch (_e) {
      data = { error: `HTTP_${resp.status}` };
    }
    return { ok: resp.ok, status: resp.status, data };
  }

  // 健康与元信息
  getHealth() {
    return this.requestJson('GET', '/v1/health');
  }

  getMeta() {
    return this.requestJson('GET', '/v1/meta');
  }

  getDbStats() {
    return this.requestJson('GET', '/v1/db/stats');
  }

  // 语料目录、导入与会话解析
  getPresets(domain = '') {
    const q = domain ? `?domain=${encodeURIComponent(domain)}` : '';
    return this.requestJson('GET', `/v1/presets${q}`);
  }

  parseMessage(payload) {
    return this.requestJson('POST', '/v1/messages/parse', payload);
  }

  listSessions(domain = '', limit = 100) {
    const params = new URLSearchParams({ limit: String(limit) });
    if (domain) params.set('domain', domain);
    return this.requestJson('GET', `/v1/sessions?${params.toString()}`);
  }

  getSessionDetail(domain, sessionId) {
    return this.requestJson('GET', `/v1/sessions/${encodeURIComponent(domain)}/${encodeURIComponent(sessionId)}`);
  }

  resetSession(domain, sessionId, purge = false) {
    return this.requestJson('POST', '/v1/sessions/reset', { domain, session_id: sessionId, purge });
  }

  parseImportText(text) {
    return this.requestJson('POST', '/v1/imports/parse-text', { text });
  }

  parseImportFile(filename, arrayBuffer) {
    return this.requestBinary('POST', `/v1/imports/parse-file?filename=${encodeURIComponent(filename)}`, arrayBuffer);
  }

  // 数据库结构化台账查询 (询价单/成交单 & 版本修订历史 & 消息检索)
  queryInquiries({ domain = '', isDeal = '', bondCode = '', limit = 50 } = {}) {
    const params = new URLSearchParams({ limit: String(limit) });
    if (domain) params.set('domain', domain);
    if (isDeal !== '') params.set('is_deal', String(isDeal));
    if (bondCode) params.set('bond_code', bondCode);
    return this.requestJson('GET', `/v1/inquiries?${params.toString()}`);
  }

  getInquiryRevisions(domain, sessionId, inquiryId) {
    return this.requestJson(
      'GET',
      `/v1/inquiries/${encodeURIComponent(domain)}/${encodeURIComponent(sessionId)}/${encodeURIComponent(inquiryId)}/revisions`
    );
  }

  // 下游 Outbox 审计与死信手工重推
  listDeliveries({ route = '', status = '', domain = '', sessionId = '', limit = 50 } = {}) {
    const params = new URLSearchParams({ limit: String(limit) });
    if (route) params.set('route', route);
    if (status) params.set('status', status);
    if (domain) params.set('domain', domain);
    if (sessionId) params.set('session_id', sessionId);
    return this.requestJson('GET', `/v1/deliveries?${params.toString()}`);
  }

  retryDelivery(deliveryId) {
    return this.requestJson('POST', `/v1/deliveries/${encodeURIComponent(deliveryId)}/retry`, {});
  }

  updateDownstreamConfig(payload) {
    return this.requestJson('POST', '/v1/downstream/config', payload);
  }

  // 上游企点采集席位与路由管理
  getQidianSources() {
    return this.requestJson('GET', '/v1/qidian/sources');
  }

  updateQidianRouting(payload) {
    return this.requestJson('POST', '/v1/qidian/sources/routing', payload);
  }

  // 工作流配置与探测
  getWorkflowsConfig() {
    return this.requestJson('GET', '/v1/workflows/config');
  }

  updateWorkflowsConfig(payload) {
    return this.requestJson('POST', '/v1/workflows/config', payload);
  }

  probeWorkflow(payload) {
    return this.requestJson('POST', '/v1/workflows/probe', payload);
  }

  // ES 主数据模糊匹配与同步（支持文件定时 file_schedule / 数据库定时抽取 db_schedule / 数据库实时直查 db_direct）
  getEsStatus(preview = 20) {
    return this.requestJson('GET', `/v1/entities/es-status?preview=${encodeURIComponent(preview)}`);
  }

  updateEsConfig(payload) {
    return this.requestJson('POST', '/v1/entities/es-config', payload);
  }

  probeMasterDb(masterDb) {
    return this.requestJson('POST', '/v1/entities/db-probe', { master_db: masterDb });
  }

  lookupEntityByPk(entityType, primaryKey) {
    const q = new URLSearchParams({
      entity_type: String(entityType || ''),
      primary_key: String(primaryKey || ''),
    });
    return this.requestJson('GET', `/v1/entities/by-pk?${q.toString()}`);
  }

  syncEs(payload) {
    return this.requestJson('POST', '/v1/entities/es-sync', payload);
  }

  uploadEsSyncFile(filename, arrayBuffer, { replaceType = '1', okPresent = '0' } = {}) {
    const q = `filename=${encodeURIComponent(filename)}&replace_type=${replaceType}&ok_present=${okPresent}`;
    return this.requestBinary('POST', `/v1/entities/es-sync-upload?${q}`, arrayBuffer);
  }

  fuzzyMatch(payload) {
    return this.requestJson('POST', '/v1/entities/fuzzy-match', payload);
  }

  // 标准采集端原始消息上报接口（即收即写入 huaxia.repo.message）
  postCollectorMessage(payload, { parse = true } = {}) {
    return this.requestJson('POST', `/v1/messages?parse=${parse ? '1' : '0'}`, payload);
  }

  // Kafka MQ 队列消息按 sendTime 查询与手工重推
  listMqMessages({ domain = '', sessionId = '', topic = '', status = '', limit = 200 } = {}) {
    const params = new URLSearchParams({ limit: String(limit) });
    if (domain) params.set('domain', domain);
    if (sessionId) params.set('session_id', sessionId);
    if (topic) params.set('topic', topic);
    if (status) params.set('status', status);
    return this.requestJson('GET', `/v1/mq/messages?${params.toString()}`);
  }

  drainMq(limit = 100) {
    return this.requestJson('POST', '/v1/mq/drain', { limit });
  }

  retryMqMessage(mqMessageId) {
    return this.requestJson('POST', `/v1/mq/messages/${encodeURIComponent(mqMessageId)}/retry`, {});
  }
}
