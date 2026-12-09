# 华夏理财资金报价识别与内网交付仓库

本仓库包含华夏理财资金回购与验券/兑券聊天消息的结构化识别核心（`huaxia/`）、生产 Dify 上下文工作流（`dify/`）、内网接收/同步/检索/采集与上线前验收组件（`deploy/intranet/`），以及独立的 Windows 交易员端（`deploy/standalone/`）。

## 目录结构

- [`huaxia/`](huaxia/)：纯标准库核心识别引擎、防提示词注入门禁（`prompt_injection.py`）、字段与原文溯源守卫（`guard.py`、`source_evidence.py`）、实体消歧（`entity_resolution.py`、`master_data.py`）、上下文状态机与修改候选值（`context_engine.py`、`context_amendments.py`、`quote_conditions.py`、`context_collateral.py`），以及统一双引擎关系型持久化仓储（`persistence.py`：MySQL 8 InnoDB / SQLite 3 WAL）、上下游接入编排（`integrations.py`）与纯后端 REST 服务（`msg_receiver_service.py`）。
- [`frontend/`](frontend/)：前后端彻底分离的纯静态模块化前端工程（零 Python BFF 状态耦合，支持 Nginx 静态托管与跨域直连 `/v1/*`，含现券解析、资金解析、ES 主数据检索及数据库台账/Outbox 重推监控工作区；配套 Nginx 配置见 [`deploy/nginx/huaxia-separated.conf`](deploy/nginx/huaxia-separated.conf)）。
- [`schemas/`](schemas/) 与 [`prompts/`](prompts/)：字段契约 Schema 与提示词模板。
- [`dify/`](dify/)：生产上下文工作流 `huaxia-context.yml` 及其源码哈希清单 `context-manifest.json`。
- [`deploy/intranet/`](deploy/intranet/)：
  - `runtime/`：内网接收服务（`feed.py`、`service.py`）、MySQL/Outbox 事务存储、只读源库同步（`entity_sync.py`）与 ES 7.17 实体模糊匹配（`es_search.py`）。
  - `windows_reader/` 与 `redroid_reader/`：企点只读消息采集与可靠投递客户端。
  - `packaging/`：离线部署包构建、systemd 最小权限单元与 DMZ mTLS Nginx 网关配置。
  - `acceptance/`：DMZ mTLS 端到端集成验证与行内上线前准确率验收套件（`preflight_suite/`）。
- [`deploy/standalone/`](deploy/standalone/)：Windows 独立纯企点交易员端（WSL2 私有隔离壳层、桌面管理工作台、PID 级 ADB 画面中继与 Inno Setup 安装脚本）。
- [`datasets/`](datasets/)：单条与多轮上下文基线测试集。
- [`docs/`](docs/)：现行技术架构、内网网络边界拓扑与报价引用/修改契约说明。
- [`tests/`](tests/)：离线自动化测试套件（安全防注入、数据一致性、状态机、实体匹配、DSL 契约与接收端回归）。

## 常用命令

```bash
# 运行全部离线单元测试与契约门禁
python3 -m unittest discover -s tests

# 重新构建生产 Dify 上下文工作流与源码清单（资金业务）
python3 scripts/build_context_workflow.py

# 构建现券（Spot Bond）结构化测试集、Dify 上下文工作流、多报价单券回复专项验证与全量会话并行跑批报告
python3 scripts/build_spot_bond_dataset.py
python3 scripts/build_spot_bond_workflow.py
python3 scripts/build_and_test_multi_quote_single_reply.py
python3 scripts/run_spot_bond_batch.py

# 构建内网离线部署包（Linux 接收端 / Windows 采集端）
python3 deploy/intranet/packaging/build.py

# 构建 Redroid 离线采集包
python3 deploy/intranet/packaging/build_redroid.py
```

## 安全与边界红线

- **防提示词注入与零污染**：`huaxia/prompt_injection.py` 对输入/历史/引用/元数据/OCR 做确定性拦截，命中即阻断且不污染业务状态。
- **不自动成交/不自动写业务库**：`huaxia/release_policy.py::assess_release` 强制关闭自动写库与自动交易；模糊匹配不自动回写主数据 ID。
- **内网与网关隔离**：公网入口经 DMZ mTLS（`ingress/huaxia-receiver.conf`）与接收端 `X-Huaxia-Verified-Source` + Bearer 双向绑定；主数据同步源库只读。
