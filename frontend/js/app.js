/**
 * 华夏理财（现券 + 资金 + ES模糊匹配 + 数据库台账与接入监控）前后端彻底分离主应用模块 (ES Module)
 * 100% 直连纯后端 msg_receiver `/v1/*` 标准 REST 接口，零有状态 BFF 依赖。
 */
import { BackendApiClient } from './api.js';
import {
  ES_QUERY_PRESETS,
  ES_TYPE_NAMES_CN,
  FIELD_LABELS_CN,
  MONEY_PASTE_SAMPLE,
  SPOT_PASTE_SAMPLE,
  escapeHtml,
  fmtNum,
  syntaxHighlight,
} from './utils.js';

const api = new BackendApiClient();

let currentDomain = 'spot_bond';
let composerRole = 'sent';
let sessionTurns = [];
let selectedTurnIdx = -1;
let deliveryTab = 'current';
let cachedOutboxByRoute = { inquiry: [], deal: [], batch_quote: [], money_result: [] };
let presetCatalog = [];
let loadedSessionKey = '';
let loadSeq = 0;
let isBusy = false;

let esSelectedTypes = [];
let esStatusCache = null;
let esPreviewType = 'bond';
let esBottomTab = 'json';
let esHasRunInitialQuery = false;

const domainPartyState = {
  spot_bond: { our: '我方交易员', peer: '平安信用债', sid: '我方交易员-平安信用债' },
  money_market: { our: '华夏资金交易员', peer: '股份行资金台', sid: '华夏资金交易员-股份行资金台' },
};

const playback = {
  running: false,
  paused: false,
  aborted: false,
  stepDelayMs: Number(window.HUAXIA_FRONTEND_CONFIG?.demoStepDelayMs) || 2000,
};

function syncDownloadLinks() {
  const xlsxLinks = document.querySelectorAll('.js-dl-xlsx');
  xlsxLinks.forEach((a) => { a.href = api.buildDownloadUrl('/v1/templates/import.xlsx'); });
  const csvLinks = document.querySelectorAll('.js-dl-csv');
  csvLinks.forEach((a) => { a.href = api.buildDownloadUrl('/v1/templates/import.csv'); });
  ['bond', 'org', 'plan', 'prod'].forEach((kind) => {
    const el = document.getElementById(`es-dl-${kind}`);
    if (el) el.href = api.buildDownloadUrl(`/v1/entities/es-samples/${kind}`);
  });
}

function setBusy(flag, hintText = '') {
  isBusy = flag;
  document.querySelectorAll('.js-action-btn, #btn-reset, .preset-pill, .domain-btn').forEach((b) => {
    b.disabled = flag;
  });
  if (hintText) {
    document.getElementById('send-hint').textContent = hintText;
  }
}

function saveCurrentPartyInputs() {
  if (currentDomain !== 'spot_bond' && currentDomain !== 'money_market') return;
  domainPartyState[currentDomain] = {
    our: document.getElementById('our-party').value.trim() || (currentDomain === 'spot_bond' ? '我方交易员' : '华夏资金交易员'),
    peer: document.getElementById('peer-party').value.trim() || (currentDomain === 'spot_bond' ? '平安信用债' : '股份行资金台'),
    sid: document.getElementById('session-id').value.trim(),
  };
}

function previewSessionId() {
  const our = document.getElementById('our-party').value.trim() || '我方';
  const peer = document.getElementById('peer-party').value.trim() || '对手方';
  document.getElementById('session-id').value = `${our}-${peer}`;
  saveCurrentPartyInputs();
}

function commitPartyChange() {
  previewSessionId();
  loadSessionHistory();
}

function onManualSessionIdChange() {
  saveCurrentPartyInputs();
  loadSessionHistory();
}

function applyDomainUI(dom) {
  const isSpot = dom === 'spot_bond';
  const isMoney = dom === 'money_market';
  const isEs = dom === 'es_fuzzy';
  const isDb = dom === 'db_ops';

  document.getElementById('tab-spot').classList.toggle('active', isSpot);
  const moneyBtn = document.getElementById('tab-money');
  moneyBtn.classList.toggle('active', isMoney);
  moneyBtn.classList.toggle('money-active', isMoney);
  const esBtn = document.getElementById('tab-es');
  esBtn.classList.toggle('active', isEs);
  esBtn.classList.toggle('es-active', isEs);
  const dbBtn = document.getElementById('tab-db');
  if (dbBtn) {
    dbBtn.classList.toggle('active', isDb);
    dbBtn.classList.toggle('db-active', isDb);
  }

  document.getElementById('chat-workspace').style.display = (isSpot || isMoney) ? 'grid' : 'none';
  document.getElementById('es-workspace').style.display = isEs ? 'grid' : 'none';
  document.getElementById('db-workspace').style.display = isDb ? 'grid' : 'none';

  if (isEs || isDb) return;

  document.getElementById('spot-inspector-group').style.display = isSpot ? 'flex' : 'none';
  document.getElementById('money-inspector-group').style.display = isMoney ? 'flex' : 'none';
  document.getElementById('msg-input').placeholder = isSpot
    ? '输入现券对话、非标数字报价（如 985 / 2575 / 57给我吧）、批量私域行情或成交回执单...'
    : '输入资金回购询价、市场行情、改利率改量、押券清单或逐券折扣验券回复（如：青禾稳健19号借7D 6200万 1.57%）...';

  document.getElementById('import-paste-text').value = isSpot ? SPOT_PASTE_SAMPLE : MONEY_PASTE_SAMPLE;
  renderPresetStrip();
}

function switchDomain(dom) {
  if (isBusy || playback.running || currentDomain === dom) return;
  saveCurrentPartyInputs();
  currentDomain = dom;
  if (dom === 'es_fuzzy') {
    applyDomainUI(dom);
    loadEsStatus().then(() => {
      if (!esHasRunInitialQuery) {
        esHasRunInitialQuery = true;
        runEsFuzzyQuery();
      }
    });
    return;
  }
  if (dom === 'db_ops') {
    applyDomainUI(dom);
    refreshDbOpsWorkspace();
    return;
  }
  const saved = domainPartyState[dom];
  document.getElementById('our-party').value = saved.our;
  document.getElementById('peer-party').value = saved.peer;
  document.getElementById('session-id').value = saved.sid || `${saved.our}-${saved.peer}`;
  applyDomainUI(dom);
  loadSessionHistory();
}

function selectComposerRole(role) {
  composerRole = role;
  document.getElementById('radio-our').classList.toggle('active', role === 'sent');
  document.getElementById('radio-peer').classList.toggle('active', role === 'received');
  const sendBtn = document.getElementById('btn-primary-send');
  const lbl = document.getElementById('send-btn-label');
  if (role === 'sent') {
    sendBtn.classList.remove('peer-mode');
    lbl.textContent = '以【我方】发送并解析';
  } else {
    sendBtn.classList.add('peer-mode');
    lbl.textContent = '以【对手方】接收并解析';
  }
}

async function loadPresets() {
  try {
    const { ok, data } = await api.getPresets();
    if (ok) {
      presetCatalog = data.presets || [];
      renderPresetStrip();
    }
  } catch (err) {
    console.error('Failed to load presets:', err);
  }
}

function renderPresetStrip() {
  const strip = document.getElementById('preset-strip');
  const isSpot = currentDomain === 'spot_bond';
  const filtered = presetCatalog.filter((p) => p.domain === currentDomain).slice(0, 3);
  let html = `<span class="preset-label">${isSpot ? '现券演示流：' : '资金演示流：'}</span>`;
  filtered.forEach((p) => {
    const fullTitle = p.label || '';
    html += `<button class="preset-pill${isSpot ? '' : ' money-pill'}" title="${escapeHtml(fullTitle)}" onclick="window.hxApp.runPresetSequential('${escapeHtml(p.preset_id)}')">${escapeHtml(fullTitle)}</button>`;
  });
  strip.innerHTML = html;
}

async function checkBackendHealth() {
  try {
    const { ok, status, data } = await api.getHealth();
    const pill = document.getElementById('status-pill');
    if (status === 404 && data && data.error === 'NOT_FOUND') {
      // 后端处于公开模式（MSG_RECEIVER_PUBLIC_ONLY=1）：只对外部 IM 采集端开放 POST /v1/messages（单条消息事件）与 POST /v1/files（附件转存），
      // 测试台的解析、导入、台账等功能依赖内部路由，需把后端设为 MSG_RECEIVER_PUBLIC_ONLY=0 才可用
      pill.classList.remove('offline');
      document.getElementById('backend-status-text').textContent =
        `公开模式在线 · 测试台功能不可用（需 MSG_RECEIVER_PUBLIC_ONLY=0） (${api.baseUrl || '同源'})`;
      return { status: 'ok', public_only: true, service: 'msg_receiver（公开模式）', database: null };
    }
    const isOnline = ok && data && data.status === 'ok';
    pill.classList.toggle('offline', !isOnline);
    if (isOnline) {
      const drv = currentDomain === 'money_market' ? data.money_active_driver : data.spot_active_driver;
      const dbTag = data.database && data.database.enabled ? `DB:${data.database.dialect}` : 'RAM';
      document.getElementById('backend-status-text').textContent =
        `直连在线 · ${drv || data.engine_mode} · ${dbTag} · ${data.total_messages_parsed}条`;
      const counts = (data.downstream && data.downstream.counts) || {};
      const sumRoute = (r) => Object.entries(counts)
        .filter(([k]) => k.startsWith(r + ':'))
        .reduce((acc, [, v]) => acc + Number(v || 0), 0);
      document.getElementById('cnt-inquiry').textContent = sumRoute('inquiry');
      document.getElementById('cnt-deal').textContent = sumRoute('deal');
      document.getElementById('cnt-batch_quote').textContent = sumRoute('batch_quote');
    } else {
      document.getElementById('backend-status-text').textContent = `后端离线 (${api.baseUrl || '同源'})`;
    }
    return data;
  } catch (_err) {
    document.getElementById('status-pill').classList.add('offline');
    document.getElementById('backend-status-text').textContent = `无法连接后端 (${api.baseUrl || '同源'})`;
    return null;
  }
}

async function loadSessionHistory() {
  if (currentDomain !== 'spot_bond' && currentDomain !== 'money_market') return;
  const sid = document.getElementById('session-id').value.trim();
  if (!sid) return;
  const targetKey = `${currentDomain}::${sid}`;
  const mySeq = ++loadSeq;
  try {
    const { ok, status, data } = await api.getSessionDetail(currentDomain, sid);
    if (mySeq !== loadSeq) return;
    loadedSessionKey = targetKey;
    if (status === 404 || !ok) {
      sessionTurns = [];
      selectedTurnIdx = -1;
      renderChatList({ scrollToBottom: false });
      clearResultPane();
      return;
    }
    sessionTurns = data.turns || [];
    selectedTurnIdx = sessionTurns.length - 1;
    renderChatList({ scrollToBottom: true });
    if (selectedTurnIdx >= 0) {
      renderTurnResult(sessionTurns[selectedTurnIdx]);
    } else {
      clearResultPane();
    }
  } catch (e) {
    console.error(e);
  }
}

async function fadeOutExistingChatBubbles() {
  const box = document.getElementById('chat-list');
  const rows = box.querySelectorAll('.msg-row');
  if (!rows.length) return;
  rows.forEach((r) => {
    r.classList.remove('fade-in');
    r.classList.add('fade-out');
  });
  await new Promise((r) => setTimeout(r, 380));
}

function appendPendingBubble(direction, senderName, rawText, stepIdx, totalSteps) {
  const box = document.getElementById('chat-list');
  const empty = box.querySelector('.empty-state');
  if (empty) empty.remove();
  const isSent = direction !== 'received';
  const row = document.createElement('div');
  row.id = 'pending-msg-row';
  row.className = `msg-row ${isSent ? 'sent' : 'received'} pending selected fade-in`;
  box.querySelectorAll('.msg-row').forEach((el) => el.classList.remove('selected'));
  row.innerHTML = `
    <div class="msg-header">
      <span class="role-badge">${isSent ? '我方发送' : '对手接收'}</span>
      <span>${escapeHtml(senderName)}</span>
      <span class="mono">⏳ 正在调用后端 Dify 流程解析并写入数据库${totalSteps > 1 ? ` (${stepIdx}/${totalSteps})` : ''}...</span>
    </div>
    <div class="msg-bubble">${escapeHtml(rawText)}</div>
  `;
  box.appendChild(row);
  box.scrollTop = box.scrollHeight;
}

async function sendChatMessage(forceDirection) {
  if (isBusy || playback.running) return;
  const input = document.getElementById('msg-input');
  const text = input.value.trim();
  if (!text) return;
  selectComposerRole(forceDirection);
  const our = document.getElementById('our-party').value.trim() || (currentDomain === 'spot_bond' ? '我方交易员' : '华夏资金交易员');
  const peer = document.getElementById('peer-party').value.trim() || (currentDomain === 'spot_bond' ? '平安信用债' : '股份行资金台');
  const sid = document.getElementById('session-id').value.trim() || `${our}-${peer}`;
  const targetKey = `${currentDomain}::${sid}`;

  setBusy(true, '正在直连 /v1/messages/parse 实时解析...');
  try {
    if (loadedSessionKey !== targetKey) {
      await loadSessionHistory();
    }
    input.value = '';
    appendPendingBubble(forceDirection, forceDirection === 'sent' ? our : peer, text, 1, 1);

    const { ok, status, data } = await api.parseMessage({
      domain: currentDomain,
      session_id: sid,
      our_party: our,
      counterparty: peer,
      message_direction: forceDirection,
      raw_text: text,
    });
    if (!ok) {
      document.getElementById('pending-msg-row')?.remove();
      input.value = text;
      alert('解析失败: ' + (data.error || status));
      return;
    }
    loadedSessionKey = targetKey;
    sessionTurns.push(data);
    selectedTurnIdx = sessionTurns.length - 1;
    settleLatestTurnBubble(data, selectedTurnIdx);
    renderTurnResult(data);
    document.getElementById('send-hint').textContent =
      `第 #${data.turn_no} 轮实时解析落库完成 · ${data.ui_view.elapsed_ms}ms · ${data.execution_engine}`;

    if (document.getElementById('auto-flip-role').checked) {
      selectComposerRole(forceDirection === 'sent' ? 'received' : 'sent');
    }
    input.focus();
    checkBackendHealth();
    if (currentDomain === 'spot_bond') {
      refreshDeliveries(false);
    }
  } catch (err) {
    alert('请求异常: ' + err);
  } finally {
    setBusy(false);
  }
}

function onStepDelayChange() {
  playback.stepDelayMs = Number(document.getElementById('step-delay-select').value) || 0;
}

function togglePlaybackPause() {
  if (!playback.running) return;
  playback.paused = !playback.paused;
  document.getElementById('btn-pause-play').textContent = playback.paused ? '▶ 继续' : '⏸ 暂停';
}

function stopPlayback() {
  if (!playback.running) return;
  playback.aborted = true;
  playback.paused = false;
}

async function waitPlaybackStep(ms) {
  let elapsed = 0;
  while (!playback.aborted && (playback.paused || elapsed < ms)) {
    await new Promise((r) => setTimeout(r, 60));
    if (!playback.paused) elapsed += 60;
  }
}

async function playMessagesSequentially(rawMessages, { domain, resetBefore = true, label = '逐条实时演示' } = {}) {
  if (isBusy || playback.running || !rawMessages || !rawMessages.length) return;
  const targetDomain = domain || currentDomain;
  if (targetDomain !== currentDomain) {
    switchDomain(targetDomain);
  }

  const first = rawMessages[0];
  const our = first.our_party || document.getElementById('our-party').value.trim() || '我方';
  const peer = first.counterparty || document.getElementById('peer-party').value.trim() || '对手方';
  const sid = first.session_id || `${our}-${peer}`;

  document.getElementById('our-party').value = our;
  document.getElementById('peer-party').value = peer;
  document.getElementById('session-id').value = sid;
  saveCurrentPartyInputs();

  playback.running = true;
  playback.paused = false;
  playback.aborted = false;
  document.getElementById('btn-pause-play').textContent = '⏸ 暂停';
  document.getElementById('playback-bar').classList.add('active');
  setBusy(true, `正在启动 ${label}...`);

  try {
    if (resetBefore) {
      await fadeOutExistingChatBubbles();
      const resetSessionSet = new Set();
      for (const msgItem of rawMessages) {
        const rOur = msgItem.our_party || our;
        const rPeer = msgItem.counterparty || peer;
        const rSid = msgItem.session_id || `${rOur}-${rPeer}`;
        const rKey = `${currentDomain}::${rSid}`;
        if (!resetSessionSet.has(rKey)) {
          resetSessionSet.add(rKey);
          await api.resetSession(currentDomain, rSid);
        }
      }
      loadedSessionKey = `${currentDomain}::${sid}`;
      sessionTurns = [];
      selectedTurnIdx = -1;
      renderChatList({ scrollToBottom: false });
      clearResultPane();
    } else if (loadedSessionKey !== `${currentDomain}::${sid}`) {
      await loadSessionHistory();
    }

    const total = rawMessages.length;
    for (let i = 0; i < total; i++) {
      if (playback.aborted) break;
      while (playback.paused && !playback.aborted) {
        await new Promise((r) => setTimeout(r, 80));
      }
      if (playback.aborted) break;

      const item = rawMessages[i];
      const mOur = item.our_party || our;
      const mPeer = item.counterparty || peer;
      const mSid = item.session_id || `${mOur}-${mPeer}`;
      const roleStr = String(item.role || item.message_direction || '我方').trim().toLowerCase();
      const dir = ['对方', '对手', '对手方', 'received', 'peer'].includes(roleStr) ? 'received' : 'sent';

      document.getElementById('playback-fill').style.width = `${Math.round(((i + 0.4) / total) * 100)}%`;
      document.getElementById('playback-text').textContent = `正在实时解析 ${i + 1}/${total} (${dir === 'sent' ? '我方' : '对手方'})`;
      selectComposerRole(dir);
      appendPendingBubble(dir, dir === 'sent' ? mOur : mPeer, item.raw_text, i + 1, total);

      const { ok, status, data: turnData } = await api.parseMessage({
        domain: currentDomain,
        session_id: mSid,
        our_party: mOur,
        counterparty: mPeer,
        role: item.role || dir,
        raw_text: item.raw_text,
      });
      if (!ok) {
        document.getElementById('pending-msg-row')?.remove();
        alert(`第 ${i + 1} 条消息解析失败: ` + (turnData.error || status));
        break;
      }

      if (mSid !== document.getElementById('session-id').value) {
        document.getElementById('our-party').value = mOur;
        document.getElementById('peer-party').value = mPeer;
        document.getElementById('session-id').value = mSid;
        saveCurrentPartyInputs();
        sessionTurns = [turnData];
        loadedSessionKey = `${currentDomain}::${mSid}`;
        selectedTurnIdx = 0;
        renderChatList({ scrollToBottom: true });
      } else {
        sessionTurns.push(turnData);
        loadedSessionKey = `${currentDomain}::${mSid}`;
        selectedTurnIdx = sessionTurns.length - 1;
        settleLatestTurnBubble(turnData, selectedTurnIdx);
      }
      renderTurnResult(turnData);

      document.getElementById('playback-fill').style.width = `${Math.round(((i + 1) / total) * 100)}%`;
      document.getElementById('send-hint').textContent =
        `[${i + 1}/${total}] 第 #${turnData.turn_no} 轮解析落库完成 (${turnData.ui_view.elapsed_ms}ms · ${turnData.execution_engine})`;

      if (i < total - 1 && !playback.aborted) {
        const secTxt = (playback.stepDelayMs / 1000).toFixed(1).replace(/\.0$/, '');
        document.getElementById('playback-text').textContent = `第 ${i + 1}/${total} 条完成 · ${secTxt}s 后发送下一条...`;
        await waitPlaybackStep(playback.stepDelayMs);
      }
    }

    checkBackendHealth();
    if (currentDomain === 'spot_bond') {
      refreshDeliveries(false);
    }
  } finally {
    playback.running = false;
    playback.paused = false;
    document.getElementById('playback-bar').classList.remove('active');
    setBusy(false);
  }
}

async function runPresetSequential(presetId) {
  const preset = presetCatalog.find((p) => p.preset_id === presetId);
  if (!preset) return;
  await playMessagesSequentially(preset.messages, {
    domain: preset.domain,
    resetBefore: true,
    label: preset.label,
  });
}

async function simulateQuickRound() {
  const our = document.getElementById('our-party').value.trim() || (currentDomain === 'spot_bond' ? '我方交易员' : '华夏资金交易员');
  const peer = document.getElementById('peer-party').value.trim() || (currentDomain === 'spot_bond' ? '平安信用债' : '股份行资金台');
  const sid = document.getElementById('session-id').value.trim() || `${our}-${peer}`;
  const pair = currentDomain === 'spot_bond'
    ? [
        { role: '我方', our_party: our, counterparty: peer, session_id: sid, raw_text: '242580034.IB 25成都银行永续债01 我要收券，实际bid 2.55，询ofr 2.60 2000万' },
        { role: '对方', our_party: our, counterparty: peer, session_id: sid, raw_text: '2.57最低了，2000万可以出' },
      ]
    : [
        { role: '我方', our_party: our, counterparty: peer, session_id: sid, raw_text: '青禾稳健19号借7D，5000万，1.55%，发海岳信托锦程8号。' },
        { role: '对方', our_party: our, counterparty: peer, session_id: sid, raw_text: '上面这笔利率改成1.54%，其他不动。' },
      ];
  await playMessagesSequentially(pair, {
    domain: currentDomain,
    resetBefore: false,
    label: '双步实时收发模拟',
  });
}

async function resetCurrentSession() {
  if (isBusy || playback.running) return;
  const sid = document.getElementById('session-id').value.trim();
  setBusy(true, `正在重置会话 ${sid}...`);
  try {
    await fadeOutExistingChatBubbles();
    await api.resetSession(currentDomain, sid);
    loadedSessionKey = `${currentDomain}::${sid}`;
    sessionTurns = [];
    selectedTurnIdx = -1;
    renderChatList({ scrollToBottom: false });
    clearResultPane();
    selectComposerRole('sent');
    document.getElementById('send-hint').textContent = `会话 ${sid} 已重置并切换新 Epoch`;
  } finally {
    setBusy(false);
  }
}

function selectTurnInPlace(idx) {
  if (idx < 0 || idx >= sessionTurns.length) return;
  selectedTurnIdx = idx;
  const box = document.getElementById('chat-list');
  box.querySelectorAll('.msg-row').forEach((el, i) => {
    el.classList.toggle('selected', i === idx);
  });
  renderTurnResult(sessionTurns[idx]);
}

function getTurnRiskFlags(turn) {
  if (!turn) return [];
  const raw = [
    ...(Array.isArray(turn.risk_flags) ? turn.risk_flags : []),
    ...(Array.isArray(turn.review_flags) ? turn.review_flags : []),
    ...((turn.parser && Array.isArray(turn.parser.risk_flags)) ? turn.parser.risk_flags : []),
  ];
  const seen = new Set();
  const out = [];
  raw.forEach((f) => {
    if (!f || typeof f !== 'object') return;
    const key = `${f.source || ''}|${f.code || ''}|${f.field || ''}|${f.target_ref || ''}`;
    if (!seen.has(key)) {
      seen.add(key);
      out.push(f);
    }
  });
  return out;
}

function isTurnFastPath(turn) {
  if (turn && turn.parser && typeof turn.parser.fast_path === 'boolean') {
    return turn.parser.fast_path;
  }
  const eng = String((turn && turn.execution_engine) || '');
  return !eng.startsWith('dify-http:');
}

function renderRiskFlagsCard(turn, cardId, countId, bodyId) {
  const card = document.getElementById(cardId);
  if (!card) return;
  const flags = getTurnRiskFlags(turn);
  if (!flags.length) {
    card.style.display = 'none';
    return;
  }
  card.style.display = 'flex';
  document.getElementById(countId).textContent = `${flags.length} 项冲突风险`;
  document.getElementById(bodyId).innerHTML = flags.map((fl) => {
    const fldLabel = fl.field ? (FIELD_LABELS_CN[fl.field] || fl.field) : '';
    const rv = fl.rule_value !== undefined && fl.rule_value !== null ? JSON.stringify(fl.rule_value) : '—';
    const sv = fl.suspected_value !== undefined && fl.suspected_value !== null ? JSON.stringify(fl.suspected_value) : '—';
    const cmpHtml = (fl.rule_value !== undefined || fl.suspected_value !== undefined)
      ? `<div class="mono" style="margin-top:3px;font-size:11px;color:#FDE68A;">规则保留值: <strong>${escapeHtml(rv)}</strong> ｜ 模型冲突建议值: <strong style="color:#FCA5A5;">${escapeHtml(sv)}</strong></div>`
      : '';
    return `
      <div class="risk-flag-item">
        <div><strong class="mono" style="color:#FCA5A5;">[${escapeHtml(fl.code || 'RISK_FLAG')}]</strong>${fldLabel ? ` · 字段: <strong>${escapeHtml(fldLabel)}</strong>` : ''}${fl.source ? ` <span class="mono" style="font-size:10.5px;color:#CBD5E1;">(${escapeHtml(fl.source)})</span>` : ''}</div>
        ${cmpHtml}
        ${fl.reason ? `<div style="margin-top:2px;font-size:11px;color:#E2E8F0;">原因: ${escapeHtml(fl.reason)}</div>` : ''}
      </div>
    `;
  }).join('');
}

function renderSpotBusinessCard(turn) {
  const card = document.getElementById('spot-biz-card');
  if (!card) return;
  const fast = isTurnFastPath(turn);
  const fpBadge = document.getElementById('spot-fastpath-badge');
  if (fpBadge) {
    fpBadge.className = `mini-badge ${fast ? 'fast-path' : 'llm-path'} mono`;
    fpBadge.textContent = fast ? '⚡ 纯规则直出' : '🤖 大模型辅助';
  }
  const rows = Array.isArray(turn.business_rows) ? turn.business_rows : [];
  if (!rows.length) {
    card.style.display = 'none';
    return;
  }
  card.style.display = 'flex';
  document.getElementById('spot-biz-tbody').innerHTML = rows.map((r) => {
    const ourPx = r.our_price != null ? `${r.our_price}${r.our_price_form && r.our_price_form !== '收益率' ? '(' + r.our_price_form + ')' : '%'}` : '--';
    const cntPx = r.counter_price != null ? `${r.counter_price}${r.counter_price_form && r.counter_price_form !== '收益率' ? '(' + r.counter_price_form + ')' : '%'}` : '--';
    const idCol = r.deal_id
      ? `<span style="color:#6EE7B7;font-weight:700;">${escapeHtml(r.deal_id)}</span>${r.inquiry_id ? '<br><span style="font-size:10px;color:var(--text-muted);">源:' + escapeHtml(r.inquiry_id) + '</span>' : ''}`
      : escapeHtml(r.inquiry_id || '—');
    const dealSix = r.intent_category === '成交'
      ? `${escapeHtml(r.deal_price_display || '--')} × ${escapeHtml(fmtNum(r.deal_volume_wan, '万'))} ｜ ${escapeHtml(r.exercise_type || '—')} ｜ ${escapeHtml(r.counterparty_name || '--')} ｜ ${escapeHtml(r.settlement_date || '—')}`
      : '—';
    const riskCell = r.risk_flags_text
      ? `<span class="mini-badge risk mono">${escapeHtml(r.risk_flags_text)}</span>`
      : '<span style="color:var(--text-muted);">无冲突</span>';
    return `
      <tr>
        <td><strong>${escapeHtml(r.intent_category)}</strong><br><span style="font-size:10.5px;color:#93C5FD;">${escapeHtml(r.sub_intent || '')}</span></td>
        <td><strong>${escapeHtml(r.bond_name || '—')}</strong><br><span class="mono" style="font-size:10.5px;color:var(--text-secondary);">${escapeHtml(r.bond_code || '')}</span></td>
        <td class="mono">${escapeHtml(r.our_direction || '—')}</td>
        <td class="mono">${escapeHtml(ourPx)} / ${escapeHtml(r.our_volume_wan != null ? r.our_volume_wan : '--')}</td>
        <td class="mono">${escapeHtml(cntPx)} / ${escapeHtml(r.counter_volume_wan != null ? r.counter_volume_wan : '--')}</td>
        <td class="mono">${idCol}</td>
        <td style="font-size:11px;">${dealSix}</td>
        <td>${riskCell}</td>
      </tr>
    `;
  }).join('');
}

function renderRepoDealsAndBusinessCard(turn) {
  const dealCard = document.getElementById('mm-deal-card');
  const deals = (turn.engine_result && Array.isArray(turn.engine_result.deal_results)) ? turn.engine_result.deal_results : [];
  if (dealCard) {
    if (deals.length) {
      dealCard.style.display = 'flex';
      document.getElementById('mm-deal-id-label').textContent = deals.map((d) => d.deal_id).join(', ');
      document.getElementById('mm-deal-tbody').innerHTML = deals.map((d) => {
        const df = d.fields || {};
        const cp = df.counterparty_account_raw || df.counterparty_institution_raw || '—';
        return `
          <tr>
            <td class="mono" style="color:#6EE7B7;font-weight:700;">${escapeHtml(d.deal_id || '')}</td>
            <td class="mono" style="color:var(--text-secondary);">${escapeHtml(d.inquiry_id || '独立口头成交')}</td>
            <td>${escapeHtml(df.huaxia_repo_direction || df.funding_direction || '—')}</td>
            <td class="mono">${escapeHtml(df.tenor || '—')}</td>
            <td class="mono" style="color:#FCD34D;">${df.rate_pct != null ? escapeHtml(df.rate_pct) + '%' : '—'}</td>
            <td class="mono">${df.amount_wan != null ? escapeHtml(df.amount_wan) : '—'}</td>
            <td>${escapeHtml([df.our_account_raw, cp].filter(Boolean).join(' → '))}</td>
            <td class="mono">${escapeHtml(df.settlement_speed || 'T+0')}</td>
          </tr>
        `;
      }).join('');
    } else {
      dealCard.style.display = 'none';
    }
  }

  const bizCard = document.getElementById('mm-biz-card');
  if (!bizCard) return;
  const fast = isTurnFastPath(turn);
  const fpBadge = document.getElementById('mm-fastpath-badge');
  if (fpBadge) {
    fpBadge.className = `mini-badge ${fast ? 'fast-path' : 'llm-path'} mono`;
    fpBadge.textContent = fast ? '⚡ 纯规则直出' : '🤖 大模型辅助';
  }
  const rows = Array.isArray(turn.business_rows) ? turn.business_rows : [];
  if (!rows.length) {
    bizCard.style.display = 'none';
    return;
  }
  bizCard.style.display = 'flex';
  document.getElementById('mm-biz-tbody').innerHTML = rows.map((r) => {
    const idCol = r.deal_id
      ? `<span style="color:#6EE7B7;font-weight:700;">${escapeHtml(r.deal_id)}</span>${r.inquiry_id ? '<br><span style="font-size:10px;color:var(--text-muted);">源:' + escapeHtml(r.inquiry_id.slice(0, 14)) + '</span>' : ''}`
      : escapeHtml(r.inquiry_id ? String(r.inquiry_id).slice(0, 14) : '—');
    const riskCell = r.risk_flags_text
      ? `<span class="mini-badge risk mono">${escapeHtml(r.risk_flags_text)}</span>`
      : '<span style="color:var(--text-muted);">无冲突</span>';
    return `
      <tr>
        <td><strong>${escapeHtml(r.intent_category)}</strong><br><span style="font-size:10.5px;color:#6EE7B7;">${escapeHtml(r.sub_intent || '')}</span></td>
        <td class="mono">${escapeHtml(r.repo_direction || r.our_direction || '—')} · ${escapeHtml(r.tenor || '—')}</td>
        <td class="mono">${r.our_rate_pct != null ? escapeHtml(r.our_rate_pct) + '%' : '--'} / ${r.our_amount_wan != null ? escapeHtml(r.our_amount_wan) : '--'}</td>
        <td class="mono">${r.counter_rate_pct != null ? escapeHtml(r.counter_rate_pct) + '%' : '--'} / ${r.counter_amount_wan != null ? escapeHtml(r.counter_amount_wan) : '--'}</td>
        <td class="mono">${idCol}</td>
        <td style="font-size:11px;">${escapeHtml([r.our_account, r.counterparty_name, r.settlement_speed].filter(Boolean).join(' ｜ ') || '—')}</td>
        <td>${riskCell}</td>
      </tr>
    `;
  }).join('');
}

function buildTurnRowElement(turn, idx, { animateIn = false } = {}) {
  const v = turn.ui_view;
  const isSent = v.message_direction !== 'received';
  const row = document.createElement('div');
  row.className = `msg-row ${isSent ? 'sent' : 'received'}${idx === selectedTurnIdx ? ' selected' : ''}${animateIn ? ' fade-in' : ''}`;
  row.onclick = () => selectTurnInPlace(idx);

  let statusTag = '';
  if (turn.domain === 'spot_bond') {
    if (v.is_deal) statusTag = `<span class="mini-badge deal">✅ 已成交</span>`;
    else if (v.is_match_pending) statusTag = `<span class="mini-badge quote">拍板待确认</span>`;
    if (v.batch_quotes && v.batch_quotes.length >= 2) {
      statusTag += `<span class="mini-badge quote">批量 ${v.batch_quotes.length} 条</span>`;
    }
  } else {
    const repoDeals = (turn.engine_result && Array.isArray(turn.engine_result.deal_results)) ? turn.engine_result.deal_results : [];
    if (repoDeals.length) statusTag = `<span class="mini-badge deal">✅ 成交 ${escapeHtml(repoDeals[0].deal_id || '')}</span>`;
    else if (v.inquiry_status === 'confirmed') statusTag = `<span class="mini-badge deal">要素齐备</span>`;
    else if (v.inquiry_status === 'cancelled') statusTag = `<span class="mini-badge cancel">已撤单</span>`;
    else if (v.inquiry_status === 'needs_clarification') statusTag = `<span class="mini-badge quote">待澄清</span>`;
  }

  const fastFlag = isTurnFastPath(turn);
  const pathBadge = fastFlag
    ? `<span class="mini-badge fast-path" title="无需大模型，纯规则确定性直出">⚡规则直出</span>`
    : `<span class="mini-badge llm-path" title="触发大模型辅助节点与八道门控仲裁">🤖模型辅助</span>`;
  const riskFlags = getTurnRiskFlags(turn);
  const riskBadge = riskFlags.length
    ? `<span class="mini-badge risk" title="大模型输出与规则存在冲突或复核告警">⚠️ 风险标记(${riskFlags.length})</span>`
    : '';

  const summaryText = turn.domain === 'spot_bond' ? (v.bond_name || '') : (v.summary_badge || '');
  row.innerHTML = `
    <div class="msg-header">
      <span class="role-badge">${isSent ? '我方发送' : '对手接收'}</span>
      <span>#${escapeHtml(turn.turn_no)} ${escapeHtml(v.sender_name || '')}</span>
      <span class="mono">${escapeHtml(v.elapsed_ms)}ms</span>
    </div>
    <div class="msg-bubble">${escapeHtml(v.raw_text)}</div>
    <div class="msg-foot">
      <span class="mini-badge">${escapeHtml(v.primary_intent_cn || v.intent_cn)}</span>
      ${v.inquiry_id ? `<span class="mini-badge mono">${escapeHtml(String(v.inquiry_id).split(' ')[0].slice(0, 16))}</span>` : ''}
      ${summaryText ? `<span class="mini-badge">${escapeHtml(summaryText.slice(0, 22))}</span>` : ''}
      ${statusTag}
      ${pathBadge}
      ${riskBadge}
    </div>
  `;
  return row;
}

function settleLatestTurnBubble(turn, idx) {
  const box = document.getElementById('chat-list');
  box.querySelectorAll('.msg-row').forEach((el) => el.classList.remove('selected'));
  const pRow = document.getElementById('pending-msg-row');
  const finalRow = buildTurnRowElement(turn, idx, { animateIn: !pRow });
  if (pRow) {
    pRow.replaceWith(finalRow);
  } else {
    box.querySelector('.empty-state')?.remove();
    box.appendChild(finalRow);
  }
  box.scrollTop = box.scrollHeight;
}

function renderChatList(opts = {}) {
  const scrollToBottom = Boolean(opts.scrollToBottom);
  const box = document.getElementById('chat-list');
  const prevScrollTop = box.scrollTop;
  if (!sessionTurns.length) {
    box.innerHTML = `
      <div class="empty-state">
        <div class="empty-icon">💬</div>
        <p>当前会话暂无消息 · 先以【我方】或【对手方】发送语料</p>
        <span>前后端分离架构：前端直连纯后端 <code>/v1/*</code> 接口并将会话状态持久化至关系型数据库</span>
      </div>`;
    return;
  }
  box.innerHTML = '';
  sessionTurns.forEach((turn, idx) => {
    box.appendChild(buildTurnRowElement(turn, idx, { animateIn: false }));
  });
  box.scrollTop = scrollToBottom ? box.scrollHeight : prevScrollTop;
}

function clearResultPane() {
  document.getElementById('spot-turn-indicator').textContent = '';
  document.getElementById('res-inquiry-id').textContent = '—';
  document.getElementById('res-intent-cn').textContent = '等待输入';
  document.getElementById('res-bond-name').textContent = '—';
  document.getElementById('res-our-dir').innerHTML = '—';
  document.getElementById('res-bid-price').textContent = '—';
  document.getElementById('res-bid-vol').textContent = '量 (Bid Vol)：—';
  document.getElementById('res-ofr-price').textContent = '—';
  document.getElementById('res-ofr-vol').textContent = '量 (Ofr Vol)：—';
  document.getElementById('box-bid').classList.remove('highlighted');
  document.getElementById('box-ofr').classList.remove('highlighted');
  document.getElementById('flag-bid').innerHTML = '';
  document.getElementById('flag-ofr').innerHTML = '';
  document.getElementById('res-hl-banner').style.display = 'none';
  document.getElementById('res-attr-reason').textContent = '';
  const spotBadge = document.getElementById('deal-status-badge');
  spotBadge.className = 'status-badge';
  spotBadge.textContent = '未成交 / 等待输入';
  document.getElementById('deal-detail-card').style.display = 'none';
  if (document.getElementById('spot-risk-card')) document.getElementById('spot-risk-card').style.display = 'none';
  if (document.getElementById('spot-biz-card')) document.getElementById('spot-biz-card').style.display = 'none';
  document.getElementById('shorthand-amend-card').style.display = 'none';
  document.getElementById('batch-quotes-card').style.display = 'none';
  document.getElementById('spot-es-entities-card').style.display = 'none';
  document.getElementById('cnt-current').textContent = '0';
  document.getElementById('delivery-summary').textContent = '暂无 Outbox 推送记录';
  document.getElementById('delivery-json').innerHTML = syntaxHighlight({});

  document.getElementById('mm-turn-indicator').textContent = '';
  const mmBadge = document.getElementById('mm-status-badge');
  mmBadge.className = 'status-badge';
  mmBadge.textContent = '等待输入';
  document.getElementById('mm-inquiry-id').textContent = '—';
  document.getElementById('mm-intent-cn').textContent = '等待输入';
  document.getElementById('mm-repo-dir').textContent = '—';
  document.getElementById('mm-accounts').textContent = '—';
  document.getElementById('mm-tenor').textContent = '—';
  document.getElementById('mm-tenor-sub').textContent = '标准期限归一';
  document.getElementById('mm-rate').textContent = '—';
  document.getElementById('mm-rate-sub').textContent = '协商/匹配利率';
  document.getElementById('mm-amount').textContent = '—';
  document.getElementById('mm-amount-sub').textContent = '折算标准万元';
  document.getElementById('mm-collateral-req').textContent = '—';
  document.getElementById('mm-missing-hint').textContent = '—';
  document.getElementById('mm-inquiries-wrap').style.display = 'none';
  if (document.getElementById('mm-risk-card')) document.getElementById('mm-risk-card').style.display = 'none';
  if (document.getElementById('mm-deal-card')) document.getElementById('mm-deal-card').style.display = 'none';
  if (document.getElementById('mm-biz-card')) document.getElementById('mm-biz-card').style.display = 'none';
  document.getElementById('mm-amend-card').style.display = 'none';
  document.getElementById('mm-collateral-card').style.display = 'none';
  document.getElementById('mm-es-entities-card').style.display = 'none';
  document.getElementById('mm-quotes-card').style.display = 'none';
  document.getElementById('mm-raw-json').innerHTML = syntaxHighlight({});
}

function renderCorpusEsEntitiesCard(esObj, cardId, metaId, tbodyId) {
  const card = document.getElementById(cardId);
  if (!card) return;
  const items = (esObj && esObj.items) || [];
  if (!items.length) {
    card.style.display = 'none';
    return;
  }
  card.style.display = 'flex';
  document.getElementById(metaId).textContent = `${esObj.driver || 'es'} · 识别 ${items.length} 项 (${esObj.elapsed_ms || 0}ms)`;
  document.getElementById(tbodyId).innerHTML = items.map((it) => {
    const isNameHit = it.matched_on === 'name';
    const isAliasHit = it.matched_on === 'alias';
    const isCodeHit = it.matched_on === 'code';
    const stageShort = String(it.match_stage_label || '').replace(/匹配|容错|代码/g, '').trim() || it.match_stage || '';
    return `
      <tr>
        <td><span style="color:#E2E8F0;font-weight:600;">${escapeHtml(it.role_label || '实体')}</span><br><span class="mono" style="font-size:10.5px;color:var(--text-muted);">原文: ${escapeHtml(it.raw_mention || '')}</span></td>
        <td style="white-space:nowrap;"><span class="ent-badge ${escapeHtml(it.entity_type)}">${escapeHtml(it.entity_type_label)}</span></td>
        <td style="white-space:nowrap;"><span class="mini-badge">${escapeHtml(it.matched_field_label)}${stageShort ? ' · ' + escapeHtml(stageShort) : ''}</span></td>
        <td><span class="${isNameHit ? 'matched-val-hl' : ''}">${escapeHtml(it.full_name || '—')}</span></td>
        <td><span class="${isAliasHit ? 'matched-val-hl' : ''}">${escapeHtml(it.short_name || '—')}</span></td>
        <td class="mono" style="white-space:nowrap;"><span class="${isCodeHit ? 'matched-val-hl' : ''}">${escapeHtml(it.code || '—')}</span></td>
      </tr>
    `;
  }).join('');
}

function renderTurnResult(turn) {
  if (!turn) return;
  if (turn.domain === 'money_market') {
    renderMoneyTurnResult(turn);
  } else {
    renderSpotTurnResult(turn);
  }
}

function renderSpotTurnResult(turn) {
  const v = turn.ui_view;
  document.getElementById('spot-turn-indicator').textContent = `#${turn.turn_no} · ${v.role_label} · ${turn.execution_engine}`;
  document.getElementById('spot-engine-tag').textContent = `${turn.execution_engine} · ${v.elapsed_ms}ms`;

  let idText = v.inquiry_id || '—';
  if (v.parent_fuzzy_inquiry_id && !idText.includes(v.parent_fuzzy_inquiry_id)) {
    idText += ` (源自模糊询盘 ${v.parent_fuzzy_inquiry_id})`;
  }
  document.getElementById('res-inquiry-id').textContent = idText;
  document.getElementById('res-intent-cn').textContent = v.intent_cn || '日常沟通';

  const codePrefix = v.bond_code ? `${v.bond_code}${v.market ? '.' + v.market : ''} ` : '';
  const rawBondDisp = (codePrefix + (v.bond_name || '')).trim();
  if (v.focus_bond_entity && v.focus_bond_entity.code) {
    const fb = v.focus_bond_entity;
    const tip = `ES匹配[${fb.entity_type_label}·${fb.matched_field_label}] 全称: ${fb.full_name} | 简称: ${fb.short_name || '—'} | 代码: ${fb.code}`;
    document.getElementById('res-bond-name').innerHTML = `${escapeHtml(rawBondDisp || fb.short_name || fb.code)} <span class="ent-badge bond" title="${escapeHtml(tip)}">ES债券 · ${escapeHtml(fb.code)}</span>`;
  } else {
    document.getElementById('res-bond-name').textContent = rawBondDisp || '—';
  }

  if (v.our_direction === 'bid') {
    document.getElementById('res-our-dir').innerHTML = `<span class="dir-pill-bid">${escapeHtml(v.our_direction_cn || '我方买入 (收券 / Bid)')}</span>`;
  } else if (v.our_direction === 'ofr') {
    document.getElementById('res-our-dir').innerHTML = `<span class="dir-pill-ofr">${escapeHtml(v.our_direction_cn || '我方卖出 (出券 / Ofr)')}</span>`;
  } else {
    document.getElementById('res-our-dir').textContent = v.our_direction_cn || '—';
  }

  document.getElementById('res-bid-price').textContent = v.bid_yield_pct != null ? `${v.bid_yield_pct}%` : '—';
  document.getElementById('res-bid-vol').textContent = `量 (Bid Vol)：${v.bid_volume_wan != null ? v.bid_volume_wan + ' 万' : '—'}`;
  document.getElementById('res-ofr-price').textContent = v.ofr_yield_pct != null ? `${v.ofr_yield_pct}%` : '—';
  document.getElementById('res-ofr-vol').textContent = `量 (Ofr Vol)：${v.ofr_volume_wan != null ? v.ofr_volume_wan + ' 万' : '—'}`;

  const hlBid = v.highlighted_target_side === 'bid';
  const hlOfr = v.highlighted_target_side === 'ofr';
  document.getElementById('box-bid').classList.toggle('highlighted', hlBid);
  document.getElementById('box-ofr').classList.toggle('highlighted', hlOfr);
  document.getElementById('flag-bid').innerHTML = hlBid
    ? `<span class="target-flag">🎯 询盘目标 Bid${v.bid_yield_pct != null ? ': ' + escapeHtml(v.bid_yield_pct) + '%' : ''}</span>`
    : (v.our_direction === 'bid' && v.bid_yield_pct != null ? `<span class="our-price-flag">我方实际 Bid</span>` : '');
  document.getElementById('flag-ofr').innerHTML = hlOfr
    ? `<span class="target-flag">🎯 询盘目标 Ofr${v.ofr_yield_pct != null ? ': ' + escapeHtml(v.ofr_yield_pct) + '%' : ''}</span>`
    : (v.our_direction === 'ofr' && v.ofr_yield_pct != null ? `<span class="our-price-flag">我方实际 Ofr</span>` : '');

  const banner = document.getElementById('res-hl-banner');
  if (v.highlighted_note_cn) {
    banner.style.display = 'block';
    banner.textContent = '🎯 ' + v.highlighted_note_cn;
  } else {
    banner.style.display = 'none';
  }

  const extraNotes = [];
  if (v.attribution_reason) extraNotes.push(`上下文归属：[${v.attribution_level}] ${v.attribution_reason}`);
  if (v.exercise_flag) extraNotes.push(`行权/到期：${v.exercise_flag}`);
  if (v.our_account_raw) extraNotes.push(`本方产品户：${v.our_account_raw}`);
  if (v.delivery_date_cn) {
    const dtDetail = [v.delivery_date, v.settlement_raw].filter(Boolean).join(' / ');
    extraNotes.push(`交割日期：${v.delivery_date_cn}${dtDetail ? ' (' + dtDetail + ')' : ''}`);
  } else if (v.settlement_raw) {
    extraNotes.push(`清算交割：${v.settlement_raw}`);
  }
  document.getElementById('res-attr-reason').textContent = extraNotes.join(' ｜ ');

  const badge = document.getElementById('deal-status-badge');
  const dealCard = document.getElementById('deal-detail-card');
  if (v.is_deal && v.deal_info) {
    badge.className = 'status-badge done';
    badge.textContent = '✅ 已识别成交 DONE';
    dealCard.style.display = 'flex';
    const d = v.deal_info;
    document.getElementById('deal-stage-label').textContent = `${d.deal_id} · ${d.confirmation_stage_cn}`;
    document.getElementById('deal-headline').textContent =
      `${d.bond_code ? d.bond_code + (d.market ? '.' + d.market : '') + ' ' : ''}${d.bond_name || ''} ｜ 成交利率: ${fmtNum(d.yield_pct, '%')} ｜ 成交量: ${fmtNum(d.volume_wan, ' 万元')}`;
    document.getElementById('deal-tenor').textContent = d.remaining_tenor || '未注明';
    document.getElementById('deal-exercise').textContent = d.exercise_flag || '未注明';
    document.getElementById('deal-dir').textContent = d.our_direction_cn || '—';
    document.getElementById('deal-cp').textContent = d.counterparty || '—';
    document.getElementById('deal-clearing').textContent = d.delivery_date_cn
      ? `${d.delivery_date_cn} (${[d.delivery_date, d.clearing_time].filter(Boolean).join(' / ')})`
      : (d.clearing_time || '—');
  } else if (v.is_match_pending) {
    badge.className = 'status-badge pending';
    badge.textContent = '⏳ 意向拍板（待 Done/成交单）';
    dealCard.style.display = 'none';
  } else {
    badge.className = 'status-badge';
    badge.textContent = '未成交';
    dealCard.style.display = 'none';
  }

  const saCard = document.getElementById('shorthand-amend-card');
  const saLines = [];
  (v.shorthands || []).forEach((s) => {
    saLines.push(`<div class="amend-item">🎯 <strong>[非标数字还原]</strong> <code class="mono">${escapeHtml(s.raw_token)}</code> → <strong style="color:#FCD34D;">${escapeHtml(s.resolved_value)}${escapeHtml(s.unit || '')}</strong>（${escapeHtml(s.explanation || '')}）</div>`);
  });
  (v.amendments || []).forEach((am) => {
    (am.operations || []).forEach((op) => {
      const fldCn = FIELD_LABELS_CN[op.field] || op.field;
      saLines.push(`<div class="amend-item">🔄 <strong>[要素修改 v${escapeHtml(am.version)}]</strong> ${escapeHtml(fldCn)}：${escapeHtml(fmtNum(op.old_value))} → <strong style="color:#6EE7B7;">${escapeHtml(fmtNum(op.new_value))}${escapeHtml(op.unit || '')}</strong>${op.delta != null ? ' (变动 ' + (op.delta > 0 ? '+' : '') + escapeHtml(op.delta) + escapeHtml(op.delta_unit || '') + ')' : ''}</div>`);
    });
  });
  if (saLines.length) {
    saCard.style.display = 'flex';
    document.getElementById('shorthand-amend-body').innerHTML = saLines.join('');
  } else {
    saCard.style.display = 'none';
  }

  const bqCard = document.getElementById('batch-quotes-card');
  const bqs = v.batch_quotes || [];
  if (bqs.length) {
    bqCard.style.display = 'flex';
    document.getElementById('batch-quotes-count').textContent = `共识别 ${bqs.length} 条结构化报价`;
    document.getElementById('batch-quotes-tbody').innerHTML = bqs.map((q) => `
      <tr>
        <td class="mono">${escapeHtml(q.item_no)}</td>
        <td class="mono">${escapeHtml(q.quote_id)}${q.parent_fuzzy_inquiry_id ? '<br><span style="color:#FCD34D;font-size:10px;">关联 ' + escapeHtml(q.parent_fuzzy_inquiry_id) + '</span>' : ''}</td>
        <td class="mono">${escapeHtml(q.bond_code)}${q.market ? '.' + escapeHtml(q.market) : ''}</td>
        <td><strong>${escapeHtml(q.bond_name)}</strong></td>
        <td class="mono">${escapeHtml(q.tenor_raw)}</td>
        <td class="mono" style="color:#6EE7B7;">${q.bid_yield_pct != null ? escapeHtml(q.bid_yield_pct) + '%' : '--'} / ${q.bid_volume_wan != null ? escapeHtml(q.bid_volume_wan) : '--'}</td>
        <td class="mono" style="color:#FDA4AF;">${q.ofr_yield_pct != null ? escapeHtml(q.ofr_yield_pct) + '%' : (q.discount_pct != null ? escapeHtml(q.discount_pct) + '%折' : '--')} / ${q.ofr_volume_wan != null ? escapeHtml(q.ofr_volume_wan) : '--'}</td>
        <td class="mono">${q.valuation_cnbd != null ? escapeHtml(q.valuation_cnbd) : '—'}</td>
        <td>${escapeHtml(q.rating_raw || q.eligibility || '—')}</td>
      </tr>
    `).join('');
  } else {
    bqCard.style.display = 'none';
  }

  renderRiskFlagsCard(turn, 'spot-risk-card', 'spot-risk-count', 'spot-risk-body');
  renderSpotBusinessCard(turn);
  renderCorpusEsEntitiesCard(v.es_entities, 'spot-es-entities-card', 'spot-es-entities-meta', 'spot-es-entities-tbody');

  const dlvs = turn.downstream_deliveries || [];
  document.getElementById('cnt-current').textContent = dlvs.length;
  if (deliveryTab !== 'current') {
    deliveryTab = 'current';
    ['current', 'inquiry', 'deal', 'batch_quote'].forEach((t) => {
      document.getElementById('rp-' + t).classList.toggle('active', t === 'current');
    });
  }
  renderCurrentDeliveries(dlvs);
}

function renderMoneyTurnResult(turn) {
  const v = turn.ui_view;
  document.getElementById('mm-turn-indicator').textContent = `#${turn.turn_no} · ${v.role_label} · ${turn.execution_engine}`;
  document.getElementById('mm-engine-tag').textContent = `${turn.execution_engine} · ${v.elapsed_ms}ms`;

  const stBadge = document.getElementById('mm-status-badge');
  stBadge.textContent = v.inquiry_status_cn || '已解析';
  if (v.inquiry_status === 'confirmed') stBadge.className = 'status-badge done';
  else if (v.inquiry_status === 'cancelled') stBadge.className = 'status-badge cancel';
  else if (v.inquiry_status === 'needs_clarification') stBadge.className = 'status-badge pending';
  else stBadge.className = 'status-badge';

  document.getElementById('mm-inquiry-id').textContent = v.inquiry_id || '—';
  document.getElementById('mm-intent-cn').textContent = v.intent_cn || '日常沟通';

  if (v.huaxia_repo_direction === '正回购' || v.funding_direction === '借') {
    document.getElementById('mm-repo-dir').innerHTML = `<span class="dir-pill-bid">${escapeHtml(v.repo_direction_cn || '正回购（本方融入资金 / 借）')}</span>`;
  } else if (v.huaxia_repo_direction === '逆回购' || v.funding_direction === '出') {
    document.getElementById('mm-repo-dir').innerHTML = `<span class="dir-pill-ofr">${escapeHtml(v.repo_direction_cn || '逆回购（本方融出资金 / 出）')}</span>`;
  } else {
    document.getElementById('mm-repo-dir').textContent = v.repo_direction_cn || '—';
  }

  const acctLines = [];
  if (v.our_account_raw) {
    const oe = v.our_account_entity;
    const badgeHtml = oe
      ? `<span class="ent-badge ${escapeHtml(oe.entity_type)}" title="${escapeHtml('全称: ' + oe.full_name + ' | 简称: ' + (oe.short_name || '—') + ' | 代码: ' + oe.code)}">${escapeHtml(oe.entity_type_label)} · ${escapeHtml(oe.code)}</span>`
      : '';
    const subHtml = oe ? `<span class="acct-ent-sub">${escapeHtml(oe.full_name)}</span>` : '';
    acctLines.push(`<div class="acct-ent-line"><span>本方: <strong>${escapeHtml(v.our_account_raw)}</strong></span>${badgeHtml}${subHtml}</div>`);
  }
  if (v.counterparty_account_raw) {
    const ce = v.counterparty_account_entity;
    const badgeHtml = ce
      ? `<span class="ent-badge ${escapeHtml(ce.entity_type)}" title="${escapeHtml('全称: ' + ce.full_name + ' | 简称: ' + (ce.short_name || '—') + ' | 代码: ' + ce.code)}">${escapeHtml(ce.entity_type_label)} · ${escapeHtml(ce.code)}</span>`
      : '';
    const subHtml = ce ? `<span class="acct-ent-sub">${escapeHtml(ce.full_name)}</span>` : '';
    acctLines.push(`<div class="acct-ent-line"><span>对手: <strong>${escapeHtml(v.counterparty_account_raw)}</strong></span>${badgeHtml}${subHtml}</div>`);
  }
  if (v.counterparty_institution_raw) {
    const ie = v.counterparty_institution_entity;
    const badgeHtml = ie
      ? `<span class="ent-badge ${escapeHtml(ie.entity_type)}" title="${escapeHtml('全称: ' + ie.full_name + ' | 代码: ' + ie.code)}">${escapeHtml(ie.entity_type_label)} · ${escapeHtml(ie.code)}</span>`
      : '';
    acctLines.push(`<div class="acct-ent-line"><span>机构: <strong>${escapeHtml(v.counterparty_institution_raw)}</strong></span>${badgeHtml}</div>`);
  }
  document.getElementById('mm-accounts').innerHTML = acctLines.length ? `<div class="acct-ent-stack">${acctLines.join('')}</div>` : '—';

  document.getElementById('mm-tenor').textContent = v.tenor || ((v.tenor_options && v.tenor_options.length) ? v.tenor_options.join('/') : '—');
  document.getElementById('mm-tenor-sub').textContent = (v.tenor_options && v.tenor_options.length > 1) ? `可选期限: ${v.tenor_options.join(', ')}` : '标准期限归一';
  document.getElementById('mm-rate').textContent = v.rate_pct != null ? `${v.rate_pct}%` : '—';
  document.getElementById('mm-rate-sub').textContent = (v.pricing_conditions && v.pricing_conditions.length)
    ? `含 ${v.pricing_conditions.length} 档分级定价条件`
    : '协商 / 行情利率';

  if (v.amount_wan != null) {
    const yiNote = v.amount_wan >= 10000 ? `（约 ${(v.amount_wan / 10000).toFixed(4).replace(/\.?0+$/, '')} 亿）` : '';
    document.getElementById('mm-amount').textContent = `${v.amount_wan} 万`;
    document.getElementById('mm-amount-sub').textContent = yiNote || (v.min_ticket_wan ? `单笔起点 ${v.min_ticket_wan} 万` : '折算标准万元');
  } else {
    document.getElementById('mm-amount').textContent = '—';
    document.getElementById('mm-amount-sub').textContent = v.min_ticket_wan ? `单笔起点 ${v.min_ticket_wan} 万` : '待补或未限定总量';
  }

  const colReqParts = [];
  if (v.collateral_types && v.collateral_types.length) colReqParts.push(v.collateral_types.join(' / '));
  if (v.rating_requirement_raw) colReqParts.push(`评级: ${v.rating_requirement_raw}`);
  if (v.other_requirements_raw) colReqParts.push(v.other_requirements_raw);
  document.getElementById('mm-collateral-req').textContent = colReqParts.length ? colReqParts.join(' ｜ ') : '未附额外押券限制';

  const hintParts = [];
  if (v.missing_fields && v.missing_fields.length) hintParts.push(`待补要素: ${v.missing_fields.join('、')}`);
  if (v.pending_question && v.pending_question.question_field) {
    const qf = FIELD_LABELS_CN[v.pending_question.question_field] || v.pending_question.question_field;
    hintParts.push(`等待回复追问: ${qf}`);
  }
  if (v.issues && v.issues.length) hintParts.push(`核验标记: ${v.issues.join(', ')}`);
  document.getElementById('mm-missing-hint').textContent = hintParts.length ? hintParts.join(' ｜ ') : '六要素无缺失或无需补录';

  const inqWrap = document.getElementById('mm-inquiries-wrap');
  const mInqs = v.money_inquiries || [];
  if (mInqs.length >= 2) {
    inqWrap.style.display = 'block';
    document.getElementById('mm-inquiries-tbody').innerHTML = mInqs.map((item) => `
      <tr>
        <td class="mono">#${escapeHtml(item.seq_no)}</td>
        <td class="mono">${escapeHtml(String(item.inquiry_id || '').slice(0, 14))} (v${escapeHtml(item.version)})</td>
        <td>${escapeHtml(item.huaxia_repo_direction || item.funding_direction || '—')}</td>
        <td class="mono">${escapeHtml(item.tenor || '—')}</td>
        <td class="mono">${item.rate_pct != null ? escapeHtml(item.rate_pct) + '%' : '—'}</td>
        <td class="mono">${item.amount_wan != null ? escapeHtml(item.amount_wan) : '—'}</td>
        <td>${escapeHtml([item.our_account_raw, item.counterparty_account_raw].filter(Boolean).join(' → ') || '—')}</td>
        <td><span class="mini-badge ${item.status === 'confirmed' ? 'deal' : (item.status === 'cancelled' ? 'cancel' : 'quote')}">${escapeHtml(item.status_cn)}</span></td>
      </tr>
    `).join('');
  } else {
    inqWrap.style.display = 'none';
  }

  const amCard = document.getElementById('mm-amend-card');
  const amList = v.money_amendments || [];
  const amLines = [];
  amList.forEach((am) => {
    (am.operations || []).forEach((op) => {
      amLines.push(`<div class="amend-item">🔄 <strong>[版本 v${escapeHtml(am.version)}]</strong> ${escapeHtml(op.field_cn || op.field)}：<span class="mono">${escapeHtml(fmtNum(op.old_value))}</span> → <strong class="mono" style="color:#6EE7B7;">${escapeHtml(fmtNum(op.new_value))}</strong>${op.delta != null ? ` <span class="mono" style="color:#FCD34D;">(${op.delta > 0 ? '+' : ''}${escapeHtml(op.delta)})</span>` : ''}</div>`);
    });
  });
  if (amLines.length) {
    amCard.style.display = 'flex';
    document.getElementById('mm-amend-body').innerHTML = amLines.join('');
  } else {
    amCard.style.display = 'none';
  }

  const colCard = document.getElementById('mm-collateral-card');
  const cols = v.money_collaterals || [];
  if (cols.length) {
    colCard.style.display = 'flex';
    const rows = [];
    let bondTotal = 0;
    cols.forEach((c) => {
      if (c.bond_items && c.bond_items.length) {
        c.bond_items.forEach((b) => {
          bondTotal += 1;
          const elig = b.eligibility || '待核验';
          const eligCls = elig === '通过' ? 'deal' : (elig === '不通过' ? 'cancel' : '');
          const esb = b.es_entity;
          const codeDisp = (esb && esb.code) ? esb.code : `${b.bond_code || ''}${b.market ? '.' + b.market : ''}`;
          const shortDisp = b.bond_name_raw || (esb && esb.short_name) || '—';
          const esSub = esb
            ? `<div style="margin-top:2px;font-size:10.5px;color:#6EE7B7;" title="${escapeHtml(esb.full_name)}">ES标准全称: ${escapeHtml(esb.full_name)}</div>`
            : '';
          rows.push(`
            <tr>
              <td>${escapeHtml(c.kind_cn)}</td>
              <td class="mono">${escapeHtml(codeDisp)}${esb ? ' <span class="ent-badge bond" style="padding:1px 6px;font-size:10px;">ES已匹配</span>' : ''}</td>
              <td><strong>${escapeHtml(shortDisp)}</strong>${esSub}</td>
              <td><span class="mini-badge ${eligCls}">${escapeHtml(elig)}</span></td>
              <td class="mono" style="color:#FCD34D;">${escapeHtml(b.discount_raw || '—')}</td>
              <td style="color:var(--text-secondary);">${escapeHtml(b.reason_raw || c.evidence_text.slice(0, 36))}</td>
            </tr>
          `);
        });
      } else {
        rows.push(`
          <tr>
            <td>${escapeHtml(c.kind_cn)}</td>
            <td colspan="4" style="color:var(--text-secondary);">发起验券/对券请求（待提供具体券表或对手回复）</td>
            <td>${escapeHtml(c.evidence_text)}</td>
          </tr>
        `);
      }
    });
    document.getElementById('mm-collateral-count').textContent = bondTotal ? `累计识别 ${bondTotal} 只质押券条目` : `${cols.length} 条验券请求`;
    document.getElementById('mm-collateral-tbody').innerHTML = rows.join('');
  } else {
    colCard.style.display = 'none';
  }

  renderRiskFlagsCard(turn, 'mm-risk-card', 'mm-risk-count', 'mm-risk-body');
  renderRepoDealsAndBusinessCard(turn);
  renderCorpusEsEntitiesCard(v.es_entities, 'mm-es-entities-card', 'mm-es-entities-meta', 'mm-es-entities-tbody');

  const qCard = document.getElementById('mm-quotes-card');
  const mQuotes = v.money_quotes || [];
  if (mQuotes.length) {
    qCard.style.display = 'flex';
    document.getElementById('mm-quotes-count').textContent = `共 ${mQuotes.length} 条回购市场报价`;
    document.getElementById('mm-quotes-tbody').innerHTML = mQuotes.map((q) => `
      <tr>
        <td class="mono">${escapeHtml(q.item_no)}</td>
        <td class="mono">${escapeHtml(String(q.quote_id).slice(0, 14))}</td>
        <td>${escapeHtml(q.direction_cn)}</td>
        <td class="mono">${escapeHtml(q.tenor || '—')}</td>
        <td class="mono" style="color:#FCD34D;">${q.rate_pct != null ? escapeHtml(q.rate_pct) + '%' : '未明示'}</td>
        <td class="mono">${q.amount_wan != null ? escapeHtml(q.amount_wan) + '万' : '--'}${q.min_ticket_wan != null ? ' (单笔' + escapeHtml(q.min_ticket_wan) + '万起)' : ''}</td>
        <td>${escapeHtml([...(q.collateral_types || []), q.rating_requirement_raw, q.other_requirements_raw].filter(Boolean).join(' · ') || '—')}</td>
      </tr>
    `).join('');
  } else {
    qCard.style.display = 'none';
  }

  document.getElementById('mm-raw-json').innerHTML = syntaxHighlight(turn.engine_result || {});
}

/* ==================== 直连数据库 Outbox 流水查询 (替代旧 BFF MockDownstreamStore) ==================== */
function renderCurrentDeliveries(dlvs) {
  if (!dlvs.length) {
    document.getElementById('delivery-summary').textContent = '本条现券消息为沟通/无需外推事件，未生成下游 Outbox 记录';
    document.getElementById('delivery-json').innerHTML = syntaxHighlight([]);
    return;
  }
  document.getElementById('delivery-summary').textContent =
    '本条已写入 Outbox：' + dlvs.map((d) => `【${d.route_cn}】(${d.status}${d.http_status ? ' HTTP ' + d.http_status : ''})`).join(' 、 ');
  document.getElementById('delivery-json').innerHTML = syntaxHighlight(dlvs.map((d) => d.payload));
}

async function refreshDeliveries(updateView = true) {
  try {
    const { ok, data } = await api.listDeliveries({ limit: 120 });
    if (!ok) return;
    const all = data.deliveries || [];
    cachedOutboxByRoute = {
      inquiry: all.filter((x) => x.route === 'inquiry'),
      deal: all.filter((x) => x.route === 'deal'),
      batch_quote: all.filter((x) => x.route === 'batch_quote'),
      money_result: all.filter((x) => x.route === 'money_result'),
    };
    document.getElementById('cnt-inquiry').textContent = cachedOutboxByRoute.inquiry.length;
    document.getElementById('cnt-deal').textContent = cachedOutboxByRoute.deal.length;
    document.getElementById('cnt-batch_quote').textContent = cachedOutboxByRoute.batch_quote.length;
    if (updateView && currentDomain === 'spot_bond') {
      if (deliveryTab === 'current') {
        const turn = selectedTurnIdx >= 0 ? sessionTurns[selectedTurnIdx] : null;
        renderCurrentDeliveries(turn ? (turn.downstream_deliveries || []) : []);
      } else {
        const list = cachedOutboxByRoute[deliveryTab] || [];
        document.getElementById('delivery-summary').textContent =
          `数据库 Outbox【${deliveryTab}】路由共 ${list.length} 条记录（展示最近 10 条）：`;
        document.getElementById('delivery-json').innerHTML = syntaxHighlight(list.slice(0, 10));
      }
    }
  } catch (e) {
    console.error(e);
  }
}

function selectDeliveryTab(tab) {
  deliveryTab = tab;
  ['current', 'inquiry', 'deal', 'batch_quote'].forEach((t) => {
    document.getElementById('rp-' + t).classList.toggle('active', t === tab);
  });
  if (tab === 'current') {
    const turn = selectedTurnIdx >= 0 ? sessionTurns[selectedTurnIdx] : null;
    renderCurrentDeliveries(turn ? (turn.downstream_deliveries || []) : []);
  } else {
    refreshDeliveries(true);
  }
}

function copyPreJson(preId, btnId) {
  const txt = document.getElementById(preId).textContent || '';
  navigator.clipboard?.writeText(txt);
  const btn = document.getElementById(btnId);
  const old = btn.textContent;
  btn.textContent = '已复制 ✓';
  setTimeout(() => { btn.textContent = old; }, 1300);
}

/* ==================== 弹窗：批量导入 / Dify工作流配置 / 后端直连配置 ==================== */
function openImportModal() {
  syncDownloadLinks();
  document.getElementById('import-modal').classList.add('open');
}

function openConnectionModal() {
  document.getElementById('conn-base-url').value = api.baseUrl;
  document.getElementById('conn-api-key').value = api.apiKey;
  document.getElementById('conn-probe-msg').textContent = '';
  document.getElementById('conn-modal').classList.add('open');
}

async function saveConnectionConfig() {
  const urlVal = document.getElementById('conn-base-url').value.trim();
  const keyVal = document.getElementById('conn-api-key').value.trim();
  const msgEl = document.getElementById('conn-probe-msg');
  api.setConnection(urlVal, keyVal);
  syncDownloadLinks();
  msgEl.textContent = '正在探测后端连通性...';
  const health = await checkBackendHealth();
  if (health && health.status === 'ok') {
    msgEl.textContent = `✅ 连接成功！服务: ${health.service} | 数据库: ${(health.database && health.database.dialect) || 'memory'}`;
    await loadPresets();
    await loadSessionHistory();
    setTimeout(() => closeModal('conn-modal'), 600);
  } else {
    msgEl.textContent = '❌ 无法连接至该地址或 API Key 未授权';
  }
}

async function openConfigModal() {
  document.getElementById('cfg-probe-output').textContent = '';
  document.getElementById('config-modal').classList.add('open');
  try {
    const { ok, data } = await api.getWorkflowsConfig();
    if (!ok) {
      document.getElementById('cfg-probe-output').textContent = '读取失败: ' + (data.error || '');
      return;
    }
    const wfs = data.workflows || {};
    document.getElementById('cfg-global-mode').value = data.engine_mode || 'auto';
    document.getElementById('cfg-step-delay').value = playback.stepDelayMs;
    if (wfs.spot_bond) {
      const s = wfs.spot_bond;
      document.getElementById('cfg-spot-driver').textContent = s.active_driver;
      document.getElementById('cfg-spot-mode').value = s.mode || 'auto';
      document.getElementById('cfg-spot-url').value = s.base_url || '';
      document.getElementById('cfg-spot-key').value = '';
      document.getElementById('cfg-spot-key-hint').textContent = s.api_key_configured
        ? `当前已配置 API Key (${s.api_key_masked}) · 留空保持不变`
        : '当前未配置远端 Key（使用本地 DSL 实时节点引擎）';
      document.getElementById('cfg-spot-dsl').value = (s.dsl && s.dsl.dsl_path) || 'dify/huaxia-spot-bond-context.yml';
      if (s.dsl) {
        document.getElementById('cfg-spot-dsl-meta').textContent =
          `DSL v${s.dsl.dsl_version} · SHA ${s.dsl.sha256.slice(0, 8)} · 节点 [${s.dsl.compiled_nodes.join(', ')}]`;
      }
    }
    if (wfs.money_market) {
      const m = wfs.money_market;
      document.getElementById('cfg-money-driver').textContent = m.active_driver;
      document.getElementById('cfg-money-mode').value = m.mode || 'auto';
      document.getElementById('cfg-money-url').value = m.base_url || '';
      document.getElementById('cfg-money-key').value = '';
      document.getElementById('cfg-money-key-hint').textContent = m.api_key_configured
        ? `当前已配置 API Key (${m.api_key_masked}) · 留空保持不变`
        : '当前未配置远端 Key（使用本地 DSL 实时节点引擎）';
      document.getElementById('cfg-money-dsl').value = (m.dsl && m.dsl.dsl_path) || 'dify/huaxia-context.yml';
      if (m.dsl) {
        document.getElementById('cfg-money-dsl-meta').textContent =
          `DSL v${m.dsl.dsl_version} · SHA ${m.dsl.sha256.slice(0, 8)} · 节点 [${m.dsl.compiled_nodes.join(', ')}]`;
      }
    }
  } catch (err) {
    document.getElementById('cfg-probe-output').textContent = '读取工作流配置失败: ' + err;
  }
}

async function probeWorkflow(dom) {
  const outEl = document.getElementById('cfg-probe-output');
  outEl.textContent = `正在探测 ${dom === 'spot_bond' ? '现券' : '资金'} 工作流连通性...`;
  const isSpot = dom === 'spot_bond';
  const urlVal = document.getElementById(isSpot ? 'cfg-spot-url' : 'cfg-money-url').value.trim();
  const keyRaw = document.getElementById(isSpot ? 'cfg-spot-key' : 'cfg-money-key').value;
  try {
    const { ok, status, data: res } = await api.probeWorkflow({
      domain: dom,
      base_url: urlVal,
      api_key: keyRaw.trim() || undefined,
    });
    if (!ok) {
      outEl.textContent = `❌ 探测失败: ${res.error || status}`;
      return;
    }
    outEl.textContent = res.dify_http_configured
      ? `✅ 远端 Dify 1.18 连通成功！应用名称: ${res.actual_workflow_name || '(已响应 /info)'}`
      : `✅ ${res.message}`;
  } catch (err) {
    outEl.textContent = `❌ 探测异常: ${err}`;
  }
}

async function saveWorkflowsConfig() {
  const outEl = document.getElementById('cfg-probe-output');
  const spotKeyInput = document.getElementById('cfg-spot-key').value;
  const moneyKeyInput = document.getElementById('cfg-money-key').value;
  const stepDelay = Number(document.getElementById('cfg-step-delay').value);
  const effDelay = Number.isNaN(stepDelay) ? 2000 : stepDelay;

  const spotPatch = {
    mode: document.getElementById('cfg-spot-mode').value,
    base_url: document.getElementById('cfg-spot-url').value.trim(),
    dsl_path: document.getElementById('cfg-spot-dsl').value.trim(),
  };
  if (spotKeyInput === ' ') spotPatch.api_key = '';
  else if (spotKeyInput.trim()) spotPatch.api_key = spotKeyInput.trim();

  const moneyPatch = {
    mode: document.getElementById('cfg-money-mode').value,
    base_url: document.getElementById('cfg-money-url').value.trim(),
    dsl_path: document.getElementById('cfg-money-dsl').value.trim(),
  };
  if (moneyKeyInput === ' ') moneyPatch.api_key = '';
  else if (moneyKeyInput.trim()) moneyPatch.api_key = moneyKeyInput.trim();

  try {
    const { ok, status, data } = await api.updateWorkflowsConfig({
      engine_mode: document.getElementById('cfg-global-mode').value,
      persist_env: document.getElementById('cfg-persist-env').checked,
      workflows: { spot_bond: spotPatch, money_market: moneyPatch },
    });
    if (!ok) {
      outEl.textContent = `❌ 保存失败: ${data.error || status}`;
      return;
    }
    playback.stepDelayMs = effDelay;
    outEl.textContent = '✅ 工作流配置已热更新并同步至数据库！';
    checkBackendHealth();
    setTimeout(() => closeModal('config-modal'), 700);
  } catch (err) {
    outEl.textContent = `❌ 保存异常: ${err}`;
  }
}

function closeModal(id) {
  document.getElementById(id)?.classList.remove('open');
}

function onMaskClick(e, id) {
  if (e.target && e.target.id === id) closeModal(id);
}

async function uploadTemplateFile() {
  if (isBusy || playback.running) return;
  const fileInput = document.getElementById('import-file');
  if (!fileInput.files || !fileInput.files.length) {
    alert('请先选择 .xlsx 或 .csv 语料文件');
    return;
  }
  const f = fileInput.files[0];
  const buf = await f.arrayBuffer();
  const resetBefore = document.getElementById('import-reset-chk').checked;
  const { ok, status, data } = await api.parseImportFile(f.name, buf);
  if (!ok) {
    alert('文件读取失败: ' + (data.error || status));
    return;
  }
  fileInput.value = '';
  closeModal('import-modal');
  await playMessagesSequentially(data.messages, {
    domain: currentDomain === 'money_market' ? 'money_market' : 'spot_bond',
    resetBefore,
    label: `导入文件 ${f.name}`,
  });
}

async function submitPastedBatch() {
  if (isBusy || playback.running) return;
  const raw = document.getElementById('import-paste-text').value.trim();
  if (!raw) return;
  const resetBefore = document.getElementById('import-reset-chk').checked;
  const { ok, status, data } = await api.parseImportText(raw);
  if (!ok) {
    alert('语料格式错误: ' + (data.error || status));
    return;
  }
  closeModal('import-modal');
  await playMessagesSequentially(data.messages, {
    domain: currentDomain === 'money_market' ? 'money_market' : 'spot_bond',
    resetBefore,
    label: '粘贴批量语料',
  });
}

/* ==================== ES 四类主数据工作台 ==================== */
function toggleEsConfigPanel() {
  document.getElementById('es-cfg-panel').classList.toggle('open');
}

async function loadEsStatus() {
  try {
    const { ok, data } = await api.getEsStatus(20);
    if (!ok) return;
    esStatusCache = data;
    document.getElementById('es-driver-badge').textContent = data.driver || 'es-local-index';
    document.getElementById('es-index-label').textContent = `${data.es_index || 'huaxia_entity_master'} (${data.total_documents || 0}条)`;
    document.getElementById('es-cfg-url').value = data.es_base_url || '';
    document.getElementById('es-cfg-index').value = data.es_index || 'huaxia_entity_master';
    document.getElementById('es-cfg-dir').value = data.sync_dir || '';
    const sched = data.sync_scheduler || {};
    document.getElementById('es-cfg-schedule').value = sched.schedule_raw || '';
    document.getElementById('es-cfg-require-ok').checked = Boolean(sched.require_ok_file);
    const schedBadge = document.getElementById('es-schedule-badge');
    if (schedBadge) {
      schedBadge.textContent = sched.enabled ? `抓取: ${sched.schedule_label || sched.schedule_raw}` : '抓取: 手动';
    }
    const counts = data.counts_by_type || {};
    const hist = data.sync_history || {};
    ['bond', 'institution', 'plan', 'product'].forEach((t) => {
      const cntEl = document.getElementById('es-cnt-' + t);
      if (cntEl) cntEl.textContent = counts[t] ?? 0;
      const metaEl = document.getElementById('es-meta-' + t);
      if (metaEl) {
        const h = hist[t];
        metaEl.textContent = h ? `${h.sync_date || ''} (${h.indexed_count}条${h.ok_file_present ? ' · .ok✓' : ''})` : '未同步';
      }
    });
    renderEsCatalogPreviewTable(esPreviewType);
  } catch (err) {
    console.error('loadEsStatus failed:', err);
  }
}

async function saveEsConnectionConfig() {
  const msgEl = document.getElementById('es-cfg-msg');
  msgEl.textContent = '正在保存配置...';
  const payload = {
    es_base_url: document.getElementById('es-cfg-url').value.trim(),
    es_index: document.getElementById('es-cfg-index').value.trim(),
    sync_dir: document.getElementById('es-cfg-dir').value.trim(),
    sync_schedule: document.getElementById('es-cfg-schedule').value.trim(),
    require_ok_file: document.getElementById('es-cfg-require-ok').checked,
    persist_env: true,
  };
  const keyVal = document.getElementById('es-cfg-key').value.trim();
  if (keyVal) payload.es_api_key = keyVal;
  const { ok, status, data } = await api.updateEsConfig(payload);
  if (!ok) {
    msgEl.textContent = '❌ ' + (data.error || status);
    return;
  }
  msgEl.textContent = `✅ 已生效 (${data.driver})`;
  await loadEsStatus();
}

async function syncFromConfiguredDir() {
  const toast = document.getElementById('es-sync-toast');
  toast.textContent = '⏳ 正在从 ES_SYNC_DIR 抓取最新同步文件...';
  const { ok, status, data } = await api.syncEs({ mode: 'directory', replace_type: true });
  if (!ok) {
    toast.textContent = '❌ 目录抓取失败: ' + (data.error || status);
    return;
  }
  toast.textContent = `✅ 已同步 ${data.files_synced} 类文件，共入库 ${data.total_indexed} 条主数据 (${data.elapsed_ms}ms)`;
  await loadEsStatus();
  await runEsFuzzyQuery();
}

async function uploadEsSyncFiles() {
  const inp = document.getElementById('es-sync-files-input');
  const toast = document.getElementById('es-sync-toast');
  if (!inp.files || !inp.files.length) {
    alert('请选择 .txt 或 .zip 同步文件');
    return;
  }
  const files = Array.from(inp.files);
  const okStemSet = new Set(
    files.filter((f) => f.name.toLowerCase().endsWith('.ok')).map((f) => f.name.replace(/\.ok$/i, '').toLowerCase())
  );
  const nonOkFiles = files.filter((f) => !f.name.toLowerCase().endsWith('.ok'));
  if (!nonOkFiles.length) {
    toast.textContent = '⚠️ 请同时选择 .txt 数据文件或 .zip 压缩包';
    return;
  }
  let totalIndexed = 0;
  let syncedCount = 0;
  for (const f of nonOkFiles) {
    const buf = await f.arrayBuffer();
    const stem = f.name.replace(/\.txt$/i, '').toLowerCase();
    const okPresent = okStemSet.has(stem) ? '1' : '0';
    const { ok, status, data } = await api.uploadEsSyncFile(f.name, buf, { replaceType: '1', okPresent });
    if (!ok) {
      toast.textContent = `❌ ${f.name} 同步失败: ${data.error || status}`;
      return;
    }
    totalIndexed += data.total_indexed || 0;
    syncedCount += data.files_synced || 0;
  }
  inp.value = '';
  toast.textContent = `✅ 上传完成：同步 ${syncedCount} 类文件，共索引 ${totalIndexed} 条主数据`;
  await loadEsStatus();
  await runEsFuzzyQuery();
}

function previewEsCatalogType(etype) {
  esPreviewType = etype;
  ['bond', 'institution', 'plan', 'product'].forEach((t) => {
    document.getElementById('es-card-' + t)?.classList.toggle('selected', t === etype);
  });
  renderEsCatalogPreviewTable(etype);
  switchEsBottomTab('catalog');
}

function renderEsCatalogPreviewTable(etype) {
  document.getElementById('es-preview-type-lbl').textContent = ES_TYPE_NAMES_CN[etype] || etype;
  const rows = (esStatusCache && esStatusCache.previews && esStatusCache.previews[etype]) || [];
  const tbody = document.getElementById('es-catalog-preview-tbody');
  if (!rows.length) {
    tbody.innerHTML = `<tr><td colspan="5" style="text-align:center;color:var(--text-muted);padding:16px;">当前类别暂无已同步数据</td></tr>`;
    return;
  }
  tbody.innerHTML = rows.map((r) => `
    <tr>
      <td><span class="ent-badge ${escapeHtml(r.entity_type)}">${escapeHtml(r.entity_type_label)}</span></td>
      <td>${escapeHtml(r.full_name)}</td>
      <td>${r.short_name ? escapeHtml(r.short_name) : '<span style="color:var(--text-muted);">(简称留空)</span>'}</td>
      <td class="mono" style="color:#6EE7B7;">${escapeHtml(r.code)}</td>
      <td class="mono" style="font-size:11px;color:var(--text-secondary);">${escapeHtml(r.sync_date || '')} · ${escapeHtml(r.source_file || '')}</td>
    </tr>
  `).join('');
}

function switchEsBottomTab(tab) {
  esBottomTab = tab;
  document.getElementById('es-tab-json').classList.toggle('active', tab === 'json');
  document.getElementById('es-tab-catalog').classList.toggle('active', tab === 'catalog');
  document.getElementById('es-raw-json').style.display = tab === 'json' ? 'block' : 'none';
  document.getElementById('es-catalog-preview-wrap').style.display = tab === 'catalog' ? 'block' : 'none';
}

function toggleEsTypeFilter(etype) {
  if (etype === 'ALL') {
    esSelectedTypes = [];
  } else {
    const idx = esSelectedTypes.indexOf(etype);
    if (idx >= 0) esSelectedTypes.splice(idx, 1);
    else esSelectedTypes.push(etype);
  }
  document.querySelectorAll('#es-type-filter-bar .es-filter-chip').forEach((btn) => {
    const k = btn.getAttribute('data-etype');
    btn.classList.toggle('active', k === 'ALL' ? esSelectedTypes.length === 0 : esSelectedTypes.includes(k));
  });
  runEsFuzzyQuery();
}

function runEsPreset(idx) {
  const customPresets = window.HUAXIA_FRONTEND_CONFIG?.esQueryPresets;
  const list = Array.isArray(customPresets) && customPresets.length ? customPresets : ES_QUERY_PRESETS;
  document.getElementById('es-query-input').value = list[idx] || list[0];
  esSelectedTypes = [];
  document.querySelectorAll('#es-type-filter-bar .es-filter-chip').forEach((btn) => {
    btn.classList.toggle('active', btn.getAttribute('data-etype') === 'ALL');
  });
  runEsFuzzyQuery();
}

function buildHighlightedQueryHtml(text, matches) {
  if (!matches || !matches.length) return escapeHtml(text);
  const sorted = [...matches].sort((a, b) => (b.score - a.score) || ((b.end - b.start) - (a.end - a.start)) || (a.start - b.start));
  const chosen = [];
  for (const m of sorted) {
    const dupPos = chosen.find((c) => c.start === m.start && c.end === m.end);
    if (dupPos) {
      dupPos.extraTips.push(`[${m.entity_type_label}·${m.matched_field_label}] ${m.full_name} (${m.code})`);
      continue;
    }
    if (chosen.some((c) => m.start < c.end && c.start < m.end)) continue;
    chosen.push({ ...m, extraTips: [`[${m.entity_type_label}·${m.matched_field_label}] 全称:${m.full_name} | 简称:${m.short_name || '—'} | 代码:${m.code}`] });
  }
  chosen.sort((a, b) => a.start - b.start);
  let cursor = 0;
  let html = '';
  for (const seg of chosen) {
    if (seg.start > cursor) html += escapeHtml(text.slice(cursor, seg.start));
    html += `<mark class="es-mark ${escapeHtml(seg.entity_type)}" title="${escapeHtml(seg.extraTips.join(' ； '))}">${escapeHtml(text.slice(seg.start, seg.end))}</mark>`;
    cursor = seg.end;
  }
  if (cursor < text.length) html += escapeHtml(text.slice(cursor));
  return html;
}

async function runEsFuzzyQuery() {
  const text = (document.getElementById('es-query-input').value || '').trim();
  if (!text) return;
  const btn = document.getElementById('btn-es-run');
  if (btn && btn.disabled) return;
  if (btn) btn.disabled = true;
  const badgeEl = document.getElementById('es-latency-badge');
  badgeEl.textContent = '检索中...';
  try {
    const reqBody = { text, size: 10 };
    if (esSelectedTypes.length > 0) reqBody.entity_types = esSelectedTypes;
    const { ok, status, data } = await api.fuzzyMatch(reqBody);
    if (!ok) {
      badgeEl.textContent = `❌ 检索失败: ${(data && data.error) || status}`;
      return;
    }
    const matches = data.matches || [];
    badgeEl.textContent = `${data.driver || 'es'} · ${data.elapsed_ms ?? 0}ms · 候选词片 ${data.candidate_span_count ?? 0}`;
    document.getElementById('es-highlighted-text').innerHTML = buildHighlightedQueryHtml(text, matches);
    document.getElementById('es-matches-summary').textContent =
      `共识别 ${matches.length} 条命中（覆盖范围：${(data.searched_type_labels || []).join(' / ')}）`;

    const tbody = document.getElementById('es-matches-tbody');
    if (!matches.length) {
      tbody.innerHTML = `<tr><td colspan="7" style="text-align:center;color:var(--text-muted);padding:18px;">未命中任何主数据实体</td></tr>`;
    } else {
      tbody.innerHTML = matches.map((m) => {
        const hitName = m.matched_on === 'name';
        const hitAlias = m.matched_on === 'alias';
        const hitCode = m.matched_on === 'code';
        const stageCls = m.match_stage === 'exact' ? 'deal' : (m.match_stage === 'contains' ? 'quote' : '');
        const stageShort = String(m.match_stage_label || '').replace(/匹配|容错|代码/g, '').trim() || m.match_stage || '';
        return `
          <tr>
            <td style="white-space:nowrap;"><strong class="mono">${escapeHtml(m.text)}</strong><br><span class="mono" style="font-size:10.5px;color:var(--text-muted);">[${m.start}, ${m.end})</span></td>
            <td style="white-space:nowrap;"><span class="ent-badge ${escapeHtml(m.entity_type)}">${escapeHtml(m.entity_type_label)}</span></td>
            <td style="white-space:nowrap;"><span class="mini-badge ${stageCls}">${escapeHtml(m.matched_field_label)}${stageShort ? ' · ' + escapeHtml(stageShort) : ''}</span></td>
            <td><span class="${hitName ? 'matched-val-hl' : ''}">${escapeHtml(m.full_name || '—')}</span></td>
            <td><span class="${hitAlias ? 'matched-val-hl' : ''}">${m.short_name ? escapeHtml(m.short_name) : '—'}</span></td>
            <td class="mono" style="white-space:nowrap;"><span class="${hitCode ? 'matched-val-hl' : ''}">${escapeHtml(m.code || '—')}</span></td>
            <td class="mono" style="white-space:nowrap;">${Number(m.score || 0).toFixed(3)}</td>
          </tr>
        `;
      }).join('');
    }
    document.getElementById('es-raw-json').innerHTML = syntaxHighlight(data);
  } catch (err) {
    badgeEl.textContent = `❌ 请求异常: ${(err && err.message) || err}`;
  } finally {
    if (btn) btn.disabled = false;
  }
}

/* ==================== 数据库持久化台账 & 上下游接入监控工作区 (db_ops) ==================== */
async function refreshDbOpsWorkspace() {
  await Promise.all([
    loadDbStatsPanel(),
    loadPersistedInquiriesTable(),
    loadOutboxTable(),
    loadCollectorSourcesPanel(),
  ]);
}

async function loadDbStatsPanel() {
  const [{ ok: okDb, data: db }, { ok: okHlth, data: hlth }] = await Promise.all([
    api.getDbStats(),
    api.getHealth(),
  ]);
  if (okDb && db) {
    document.getElementById('db-driver-badge').textContent = db.enabled ? `${db.dialect.toUpperCase()} 在线` : '纯内存模式';
    document.getElementById('db-target-label').textContent = db.target || '';
    const t = db.tables || {};
    document.getElementById('kpi-sessions').textContent = t.hx_sessions ?? 0;
    document.getElementById('kpi-messages').textContent = t.hx_messages ?? 0;
    document.getElementById('kpi-inquiries').textContent = t.hx_inquiries ?? 0;
    document.getElementById('kpi-revisions').textContent = t.hx_inquiry_revisions ?? 0;
    document.getElementById('kpi-batches').textContent = t.hx_qidian_batches ?? 0;
    document.getElementById('kpi-outbox').textContent = t.hx_downstream_outbox ?? 0;
  }
  if (okHlth && hlth && hlth.downstream && hlth.downstream.endpoints) {
    const ep = hlth.downstream.endpoints;
    document.getElementById('ds-cfg-inquiry').value = ep.inquiry || '';
    document.getElementById('ds-cfg-deal').value = ep.deal || '';
    document.getElementById('ds-cfg-bq').value = ep.batch_quote || '';
    document.getElementById('ds-cfg-money').value = ep.money_result || '';
  }
}

async function loadPersistedInquiriesTable() {
  const dom = document.getElementById('db-filter-domain').value;
  const dealFlag = document.getElementById('db-filter-deal').value;
  const bondCode = document.getElementById('db-filter-bond').value.trim();
  const { ok, data } = await api.queryInquiries({ domain: dom, isDeal: dealFlag, bondCode, limit: 50 });
  const tbody = document.getElementById('db-inquiries-tbody');
  if (!ok || !data.items || !data.items.length) {
    tbody.innerHTML = `<tr><td colspan="7" style="text-align:center;color:var(--text-muted);padding:16px;">暂无匹配的结构化询价/成交记录</td></tr>`;
    return;
  }
  tbody.innerHTML = data.items.map((it) => `
    <tr style="cursor:pointer;" onclick="window.hxApp.inspectInquiryRevisions('${escapeHtml(it.domain)}','${escapeHtml(it.session_id)}','${escapeHtml(it.inquiry_id)}')">
      <td><span class="mini-badge">${it.domain === 'spot_bond' ? '现券' : '资金'}</span></td>
      <td class="mono">${escapeHtml(it.inquiry_id)} <span style="color:#93C5FD;">v${escapeHtml(it.version)}</span></td>
      <td>${escapeHtml(it.bond_name || it.bond_code || it.tenor || '—')}</td>
      <td>${escapeHtml(it.direction || '—')}</td>
      <td class="mono">${it.rate_or_yield != null ? escapeHtml(it.rate_or_yield) + '%' : '—'} / ${it.volume_or_amount_wan != null ? escapeHtml(it.volume_or_amount_wan) + '万' : '—'}</td>
      <td><span class="mini-badge ${it.is_deal ? 'deal' : 'quote'}">${escapeHtml(it.inquiry_status)}</span></td>
      <td class="mono" style="font-size:11px;color:var(--text-secondary);">${escapeHtml(it.session_id)}</td>
    </tr>
  `).join('');
}

async function inspectInquiryRevisions(domain, sessionId, inquiryId) {
  const { ok, data } = await api.getInquiryRevisions(domain, sessionId, inquiryId);
  const viewer = document.getElementById('db-detail-json');
  document.getElementById('db-detail-title').textContent = `询价单 [${inquiryId}] 数据库修订审计轨迹 (${(data.revisions || []).length} 次变更)`;
  viewer.innerHTML = syntaxHighlight(ok ? data : { error: 'LOAD_FAILED' });
}

async function loadOutboxTable() {
  const route = document.getElementById('outbox-filter-route').value;
  const status = document.getElementById('outbox-filter-status').value;
  const { ok, data } = await api.listDeliveries({ route, status, limit: 40 });
  const tbody = document.getElementById('db-outbox-tbody');
  if (!ok || !data.deliveries || !data.deliveries.length) {
    tbody.innerHTML = `<tr><td colspan="6" style="text-align:center;color:var(--text-muted);padding:16px;">暂无 Outbox 投递记录</td></tr>`;
    return;
  }
  tbody.innerHTML = data.deliveries.map((d) => {
    const stCls = d.status === 'delivered' ? 'deal' : (d.status === 'dead_letter' || d.status === 'failed' ? 'cancel' : 'quote');
    return `
      <tr>
        <td class="mono" title="${escapeHtml(d.delivery_id)}">${escapeHtml(d.delivery_id.slice(0, 12))}...</td>
        <td>${escapeHtml(d.route_cn)}</td>
        <td><span class="mini-badge ${stCls}">${escapeHtml(d.status)}</span></td>
        <td class="mono">${escapeHtml(d.attempts ?? 0)}/${escapeHtml(d.max_attempts ?? 8)} ${d.http_status ? `(HTTP ${escapeHtml(d.http_status)})` : ''}</td>
        <td class="mono" style="font-size:11px;">${escapeHtml(d.session_id)}</td>
        <td style="white-space:nowrap;">
          <button class="retry-btn" onclick="window.hxApp.inspectOutboxPayload('${escapeHtml(d.delivery_id)}')">报文</button>
          <button class="retry-btn" onclick="window.hxApp.manualRetryOutbox('${escapeHtml(d.delivery_id)}')">↻ 重推</button>
        </td>
      </tr>
    `;
  }).join('');
  window._latestOutboxList = data.deliveries;
}

function inspectOutboxPayload(deliveryId) {
  const item = (window._latestOutboxList || []).find((x) => x.delivery_id === deliveryId);
  if (!item) return;
  document.getElementById('db-detail-title').textContent = `Outbox 投递报文详情 [${deliveryId.slice(0, 16)}]`;
  document.getElementById('db-detail-json').innerHTML = syntaxHighlight(item);
}

async function manualRetryOutbox(deliveryId) {
  const { ok, status, data } = await api.retryDelivery(deliveryId);
  if (!ok) {
    alert('重推失败: ' + (data.error || status));
    return;
  }
  await loadOutboxTable();
  await loadDbStatsPanel();
  document.getElementById('db-detail-title').textContent = `Outbox 手工重推结果 [${deliveryId.slice(0, 16)}]`;
  document.getElementById('db-detail-json').innerHTML = syntaxHighlight(data.delivery || data);
}

async function saveDownstreamEndpoints() {
  const msgEl = document.getElementById('ds-save-msg');
  msgEl.textContent = '正在保存...';
  const { ok, status, data } = await api.updateDownstreamConfig({
    inquiry_url: document.getElementById('ds-cfg-inquiry').value.trim(),
    deal_url: document.getElementById('ds-cfg-deal').value.trim(),
    batch_quote_url: document.getElementById('ds-cfg-bq').value.trim(),
    money_result_url: document.getElementById('ds-cfg-money').value.trim(),
  });
  msgEl.textContent = ok ? '✅ 下游接口配置已更新并持久化入库' : `❌ ${data.error || status}`;
}

async function loadCollectorSourcesPanel() {
  const { ok, data } = await api.getQidianSources();
  if (!ok) return;
  document.getElementById('qidian-ingest-mode-sel').value = data.qidian_ingest_mode || 'sync';
  const rt = (data.routing && data.routing.source_domains) || {};
  document.getElementById('qidian-routing-json').value = JSON.stringify(rt);
  const sources = data.sources || [];
  const box = document.getElementById('qidian-sources-summary');
  box.textContent = sources.length
    ? `活跃采集席位 (${sources.length})：` + sources.map((s) => `${s.source_id}[${s.capture_status || 'ok'}·${s.default_domain || '默认域'}]`).join(' ， ')
    : '当前暂无企点/QTrade 采集端上报批次心跳';
}

async function saveCollectorRouting() {
  const msgEl = document.getElementById('qidian-save-msg');
  let parsedMap = {};
  try {
    const raw = document.getElementById('qidian-routing-json').value.trim();
    parsedMap = raw ? JSON.parse(raw) : {};
  } catch (_e) {
    msgEl.textContent = '❌ 席位映射必须为合法 JSON 对象，如 {"seat-01":"spot_bond"}';
    return;
  }
  const { ok, status, data } = await api.updateQidianRouting({
    qidian_ingest_mode: document.getElementById('qidian-ingest-mode-sel').value,
    source_domains: parsedMap,
  });
  msgEl.textContent = ok ? '✅ 上游接入模式与席位业务域路由已入库生效' : `❌ ${data.error || status}`;
  if (ok) await loadCollectorSourcesPanel();
}

/* ==================== 事件绑定与启动引导 ==================== */
function bindKeyboardAndGlobals() {
  document.getElementById('msg-input')?.addEventListener('keydown', (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
      e.preventDefault();
      sendChatMessage(composerRole);
    }
  });

  document.getElementById('es-query-input')?.addEventListener('keydown', (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
      e.preventDefault();
      runEsFuzzyQuery();
    }
  });

  document.getElementById('import-paste-text')?.addEventListener('keydown', (e) => {
    if (e.key === 'Tab') {
      e.preventDefault();
      const ta = e.target;
      const start = ta.selectionStart;
      const end = ta.selectionEnd;
      ta.value = ta.value.substring(0, start) + '\t' + ta.value.substring(end);
      ta.selectionStart = ta.selectionEnd = start + 1;
    }
  });

  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      closeModal('import-modal');
      closeModal('config-modal');
      closeModal('conn-modal');
    }
  });

  window.hxApp = {
    switchDomain,
    previewSessionId,
    commitPartyChange,
    onManualSessionIdChange,
    resetCurrentSession,
    selectComposerRole,
    sendChatMessage: () => sendChatMessage(composerRole),
    simulateQuickRound,
    onStepDelayChange,
    togglePlaybackPause,
    stopPlayback,
    runPresetSequential,
    refreshDeliveries,
    selectDeliveryTab,
    copyPreJson,
    openImportModal,
    openConfigModal,
    openConnectionModal,
    saveConnectionConfig,
    probeWorkflow,
    saveWorkflowsConfig,
    closeModal,
    onMaskClick,
    uploadTemplateFile,
    submitPastedBatch,
    toggleEsConfigPanel,
    saveEsConnectionConfig,
    syncFromConfiguredDir,
    uploadEsSyncFiles,
    previewEsCatalogType,
    switchEsBottomTab,
    toggleEsTypeFilter,
    runEsPreset,
    runEsFuzzyQuery,
    refreshDbOpsWorkspace,
    loadPersistedInquiriesTable,
    inspectInquiryRevisions,
    loadOutboxTable,
    inspectOutboxPayload,
    manualRetryOutbox,
    saveDownstreamEndpoints,
    saveCollectorRouting,
  };
}

async function bootstrapSeparatedApp() {
  bindKeyboardAndGlobals();
  syncDownloadLinks();
  const cfgDefault = window.HUAXIA_FRONTEND_CONFIG?.defaultDomain;
  if (cfgDefault === 'spot_bond' || cfgDefault === 'money_market') {
    currentDomain = cfgDefault;
  }
  applyDomainUI(currentDomain);
  await checkBackendHealth();
  await loadPresets();
  await loadSessionHistory();
  refreshDeliveries(false);
  loadEsStatus();
  setInterval(checkBackendHealth, 8000);
}

bootstrapSeparatedApp();
