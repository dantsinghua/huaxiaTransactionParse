# 华夏理财交易语料解析系统 · 独立前端工程 (`frontend/`)

本目录为**彻底前后端分离**后的纯静态模块化前端工程，零构建期 npm 依赖、零 Python BFF 状态耦合，可直接由 Nginx 或任意静态文件服务托管，并通过标准 REST 接口（`/v1/*`）直连纯后端服务 `huaxia/msg_receiver_service.py`。

## 目录结构

- `index.html`：应用入口（涵盖现券解析、资金解析、ES 主数据检索、数据库台账与上下游接入监控四大工作区）。
- `config.js`：运行时环境配置（`apiBaseUrl`、`apiKey`、`defaultDomain`、`demoStepDelayMs`）。Nginx 同源反代部署时可将 `apiBaseUrl` 设为 `""`。
- `css/aurora.css`：独立拆分的 Aurora Glass 样式表。
- `js/api.js`：纯后端 `/v1/*` REST API 客户端（支持 `Bearer` Token、跨域连接热切换、模板与示例下载 URL 构建）。
- `js/utils.js`：XSS 安全转义、JSON 语法高亮与业务字段中文映射。
- `js/app.js`：ES Module 主控制器（会话管理、逐条实时解析回放、数据库结构化询价/修订轨迹检索、事务级 Outbox 死信一键重推、上游采集席位业务域路由配置）。
- `serve_static.py`：本地开发用纯静态文件托管脚本（无任何业务逻辑）。

## 启动方式

### 1. 启动纯后端 API 服务（自动启用 SQLite WAL 或 MySQL 8 持久化）
```bash
python3 huaxia/msg_receiver_service.py --host 127.0.0.1 --port 18181
```

### 2. 托管独立前端
- **生产部署（Nginx）**：使用 `deploy/nginx/huaxia-separated.conf` 托管 `frontend/` 并反代 `/v1/`。
- **本地开发（纯静态服务）**：
  ```bash
  python3 frontend/serve_static.py --host 127.0.0.1 --port 18180
  ```
  浏览器访问 `http://127.0.0.1:18180`，即可跨域直连 `http://127.0.0.1:18181/v1/*`。
