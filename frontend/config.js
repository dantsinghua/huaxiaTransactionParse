/**
 * 华夏理财交易语料解析前端独立部署运行时配置 (frontend/config.js)
 * - Nginx 同源反代部署时可将 apiBaseUrl 设为 ""（直接请求当前站点 /v1/*）
 * - 前后端独立端口跨域部署时设为后端 msg_receiver 地址（如 "http://127.0.0.1:18181"）
 * - 用户也可在前端右上角「🔌 后端连接」弹窗动态修改并保存在浏览器 localStorage
 */
window.HUAXIA_FRONTEND_CONFIG = Object.assign(
  {
    apiBaseUrl: 'http://127.0.0.1:18181',
    apiKey: '',
    defaultDomain: 'spot_bond',
    demoStepDelayMs: 2000,
  },
  window.HUAXIA_FRONTEND_CONFIG || {}
);
