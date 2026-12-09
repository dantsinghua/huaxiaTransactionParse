# 当前发布基线说明

> 日常多轮协作交接由 Antigravity 原生对话记录与 Artifact 承接，本文件仅记录面向交付的当前唯一基线与待办。

## 现行交付基线（2026-12-07）

- **生产上下文工作流**：`dify/huaxia-context.yml`（源码哈希清单见 `dify/context-manifest.json`；内网正式模型由行方 OpenAI 兼容接口提供）。
- **行内接收与同步服务**：`deploy/intranet/runtime/` + `deploy/intranet/packaging/`（MySQL 8 + Outbox 幂等投递、ES 7.17 实体模糊匹配、达梦/GaussDB/MySQL 只读源库同步、DMZ mTLS Nginx 网关）。
- **上线前验收套件**：`deploy/intranet/acceptance/preflight_suite/`（34 条合成案例 / 162 项断言，`run-accuracy validate-data / prepare-es / check / run`）。
- **独立纯企点交易员端**：`deploy/standalone/`（WSL2 隔离容器 + 独立窗口 `Huaxia Qidian` + 本地回环管理工作台）。

## 行内待验收项

- 行方正式内网模型、真实主数据源库、跨网公网入口证书与下游接收系统的现场联调。
- 行内隔离环境执行 `preflight_suite` 全量 34 条准确率实测。
- 空白 Windows 机器（无预装 WSL）上的交易员端首次安装与重启续装实测。
