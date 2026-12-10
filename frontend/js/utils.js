/**
 * 前端通用转义、格式化与字段字典模块 (XSS 安全)
 */
export const FIELD_LABELS_CN = {
  yield_pct: '我方报价收益率',
  counter_yield_pct: '对手对峙收益率',
  volume_wan: '我方数量',
  counter_volume_wan: '对手盘口数量',
  our_direction: '我方交易方向',
  settlement_raw: '清算交割方式',
  our_account_raw: '本方产品账户',
  counterparty_account_raw: '对手产品账户',
  bid_yield_pct: '买盘 Bid 收益率',
  ofr_yield_pct: '卖盘 Ofr 收益率',
  bid_volume_wan: '买盘 Bid 数量',
  ofr_volume_wan: '卖盘 Ofr 数量',
  rate_pct: '年化利率(%)',
  amount_wan: '交易金额(万元)',
  tenor: '回购期限',
};

export const SPOT_PASTE_SAMPLE = [
  '消息角色\t我方\t对方\t消息内容',
  '对手方\t我方交易员\t国利信用债\t3.50Y+N 242580034.IB 25成都银行永续债01 AAA --/2.60* --/3000 中债估值:2.5680 【国利】',
  '我方\t我方交易员\t国利信用债\t25成都银行永续债01 我要收券，实际bid 2.55，询ofr 2.60 2000万',
  '对方\t我方交易员\t国利信用债\t2.57最低了，2000可以给',
  '我方\t我方交易员\t国利信用债\t57给我吧',
  '对方\t我方交易员\t国利信用债\t【国利】1) 3.50Y+N 242580034.IB 25成都银行永续债01 2.57行权 2000 12.08+0 招银理财 出给 中国理财',
].join('\n');

export const MONEY_PASTE_SAMPLE = [
  '消息角色\t我方\t对方\t消息内容',
  '对方\t华夏资金交易员\t股份行资金台\t7d 1.58 单笔5k起，1.57 单笔1亿起 押AAA存单或利率',
  '我方\t华夏资金交易员\t股份行资金台\t青禾稳健19号借7D，6200万，1.57%，发海岳信托锦程8号。',
  '对方\t华夏资金交易员\t股份行资金台\t上面这笔利率改成1.543%，其他不动。',
  '我方\t华夏资金交易员\t股份行资金台\t这笔金额减到4800万。',
  '我方\t华夏资金交易员\t股份行资金台\t还是这笔，金额再增加650万。',
].join('\n');

export const ES_QUERY_PRESETS = [
  '请问中信证券的华泰鸿利3号用华夏纯债30天A买110066.IB能做2000万吗',
  '国泰海通的君德利A、',
  '刚招银谈得共建02优不给福临广盈了，出给海通证券的优得利短债',
  '国泰海通、海通证券、国泰证券、国君；中信-福临广盈7、福临7、广盈-7、福临广盈7',
  '汇盈2号借7天1.5亿发海岳信托锦程8号，押券1105001、1680102.IB、24首旅MTN011B',
];

export function formatSendTimeMs(epochMs) {
  const n = Number(epochMs);
  if (!Number.isFinite(n) || n <= 0) return '—';
  const d = new Date(n);
  const pad = (x, len = 2) => String(x).padStart(len, '0');
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}.${pad(d.getMilliseconds(), 3)}`;
}

export const ES_TYPE_NAMES_CN = {
  institution: '机构',
  bond: '债券',
  plan: '资管计划',
  product: '产品',
};

export function escapeHtml(s) {
  return String(s ?? '').replace(/[&<>"']/g, (c) => ({
    '&': '&amp;',
    '<': '&lt;',
    '>': '&gt;',
    '"': '&quot;',
    "'": '&#39;',
  }[c]));
}

export function syntaxHighlight(obj) {
  const json = typeof obj === 'string' ? obj : JSON.stringify(obj, null, 2);
  const safe = escapeHtml(json);
  return safe.replace(
    /(&quot;(?:\\u[a-zA-Z0-9]{4}|\\[^u]|[^\\&])*&quot;(?:\s*:)?|\b(?:true|false|null)\b|-?\d+(?:\.\d*)?(?:[eE][+\-]?\d+)?)/g,
    (match) => {
      let cls = 'json-num';
      if (match.startsWith('&quot;')) {
        cls = match.endsWith(':') ? 'json-key' : 'json-str';
      } else if (match === 'true' || match === 'false' || match === 'null') {
        cls = 'json-bool';
      }
      return `<span class="${cls}">${match}</span>`;
    }
  );
}

export function fmtNum(v, suffix = '') {
  if (v === null || v === undefined || v === '') return '—';
  return String(v) + suffix;
}
