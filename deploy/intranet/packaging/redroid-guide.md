# 华夏企点消息桥接程序 · WSL / redroid

使用本次随附的 WSL/redroid 消息桥接 ZIP。独立纯企点工作台提供交互画面；消息 POST 由本桥接在数据源就绪后发出。本程序适用于已经运行 QTrade、redroid 企点和已绑定账号槽位的 Windows x64 采集机。运维配置一次，交易员解压整个 ZIP 后双击 `Start.cmd`；`Status.cmd` 查看本程序状态，`Stop.cmd` 停止本程序。

数据流为 **redroid 中的企点 → 既有 QTrade 采集服务 → QTrade 业务库及媒体缓存 → 本桥接程序 → 华夏行内接收服务**。Windows 入口调用指定 WSL 发行版里的 Linux 程序。桥接只读 QTrade 已经采集并标准化的业务记录，独立保存上送队列与进度。它依赖上游持续入库。已经启动 Android 或已经登录企点，均不足以证明某条消息已进入该业务库。

## 运维配置

1. 核对 ZIP 摘要并完整解压，保留顶层命令、配置模板以及 `huaxia-redroid-app.tar.gz`。目标为 x86-64 的 WSL2 Linux。包内自带 Python 3.12；Windows 入口调用 `wsl.exe`，在 WSL 中使用 `sh`、`wslpath`、`sha256sum`、`flock` 和 `tar`。首次启动会在当前 WSL 用户的 `${XDG_DATA_HOME:-$HOME/.local/share}/huaxia-redroid-reader` 下解包。桥接服务账号需要读源库和媒体的权限、写安装及自身状态目录的权限，以及直连收件网关的网络和证书。
2. 在此 Windows 用户的终端执行 `wsl.exe -l -v`。如果运行 QTrade 的 WSL2 发行版不是默认项，在启动命令的同一 Windows 用户环境设置 `HX_WSL_DISTRO` 为该发行版的登记名。发行版名和文件路径应以现场安装为准。
3. 在 ZIP 解压顶层将 `redroid.env.example` 复制为 `redroid.env`。由行内运维填写下表中的路径、来源身份和接收配置。妥善限制配置文件读取权限。Linux 路径均按桥接进程所在发行版或挂载命名空间填写。
4. 从现役 QTrade 服务的部署配置核对实际数据库及媒体目录。示例中的 `/var/lib/qtrade/agent.db` 和 `/var/lib/qtrade/media` 是上游标准安装路径，自定义部署可位于其他目录。确认选择的是正在产生新记录的实例和已授权的企点账号槽位。

| 环境变量 | 现场填写内容 |
|---|---|
| `QTRADE_AGENT_DB` | QTrade 标准化业务 SQLite 文件的绝对路径。指定既有 `agent.db`，保留同目录下活动的 `agent.db-wal` 和 `agent.db-shm` |
| `QTRADE_ACCOUNT_SLOT` | 行内授权的企点槽位编号，格式如 `qdNN`。从现役 QTrade 管理配置取得；模板留空 |
| `QTRADE_PRIVATE_PEER` | 可选，仅获准读取指定私聊时，填写该对端的数字 UIN，1 至 20 位，首位不可为 0。精确匹配 QTrade 私聊会话的 `native_id`。留空会覆盖整个槽位的可采集会话，包括群聊；仅在整个槽位均已获准时留空 |
| `QTRADE_MEDIA_DIR` | 需要上送原图时，填写同一实例媒体缓存根目录。其下按 `YYYYMM/<sha256>` 保存，不带扩展名 |
| `QTRADE_STATUS_BASE_URL` / `QTRADE_STATUS_API_KEY_FILE` | 可选，两个都留空或成对填写。地址指向现役 QTrade 服务并包含 `/api/v1`，如 `https://qtrade.bank.example/api/v1`。第二项为 WSL 服务账号可读的凭据文件绝对路径，内含一行 ASCII 访问令牌，可有结尾换行。此凭据需有读取目标槽位状态的权限，与接收端传输密钥分开 |
| `QIDIAN_SOURCE_ID` / `QIDIAN_API_KEY` | 华夏接收端登记的唯一来源标识与该来源的传输密钥。不同部署使用独立来源标识 |
| `RECEIVER_URL` / `HTTP_CA_FILE` | 填写完整批次地址，例如 `https://receiver.bank.example/v1/qidian/batches`。使用行内私有 CA 时，填写 WSL 账号可读的 CA 文件绝对路径 |
| `RECEIVER_CLIENT_CERT` / `RECEIVER_CLIENT_KEY` | 公网入口要求双向 TLS。填写该来源专用的 PEM 客户端证书链与配套私钥的绝对 Linux 路径，由 WSL 服务账号读取；私钥应仅该账号可读且支持非交互加载。证书仅供消息 POST 的 TLS 握手使用 |
| `QIDIAN_STATE_DIR` | 此桥接实例专用的可写绝对目录，建议在 WSL 本地 Linux 文件系统上，与源目录分开。模板采用 `/var/lib/huaxia-redroid`，运维须预建并赋予服务账号写权限，或改为该账号自己的专用目录 |
| `QTRADE_START_MODE` | 新状态目录默认 `latest`，从首次建立采集进度时开始接收新增记录。`history` 回补当前账号代际内保留的历史记录。`latest_inbound` 用于定向联调，首次选取当前代际最新的一条符合条件的已收、未撤回消息，再接续增量 |
| `QTRADE_AFTER_EVENT_SEQ` | 新状态目录选择 `QTRADE_START_MODE=after_seq` 时填写：从已确认的 QTrade WS 事件序号之后读取本槽位消息。正值须在同一源库中仍可找到，0 表示从最早保留的事件开始。其他起点模式留空 |
| `QTRADE_BATCH_SIZE` / `POLL_INTERVAL_SECONDS` / `HEARTBEAT_SECONDS` | 每批上限、轮询间隔与心跳间隔。默认分别为 20 条、5 秒、30 秒 |

旧部署使用明文 HTTP 时，发送端在写请求前核对已连接的目标 IP，仅允许回环地址、RFC 1918 私有 IPv4 或 IPv6 ULA。行内 DNS 名可正常使用，使用其他地址范围需配置 HTTPS。

公网地址使用行方登记的 HTTPS 域名和精确路径 `/v1/qidian/batches`。网关验证客户端证书，接收端按来源校验 Bearer。系统已信任服务器签发机构时可省略 `HTTP_CA_FILE`。证书和私钥必须成对配置；已有内网单向 TLS 或本机 HTTP 联调可将两项留空。证书续发后重启本桥接进程以加载新文件，原状态目录继续使用。

如果使用只读绑定挂载，由主机运维把实际业务库及其匹配的 WAL、SHM 作为同一目录提供，媒体目录可另行只读挂载。桥接读取的是本地 Linux 文件系统中可一致读取的 SQLite 数据。请勿将活动数据库单文件复制到 Windows 盘或网络盘作为实时来源。状态目录需要独立写权限。桥接账号无需接触 Android 私有目录、ADB、Docker 管理套接字、登录凭据或交易权限。

## 启动、核对和停止

Windows 用户双击 `Start.cmd` 后，用 `Status.cmd` 检查运行状态。使用新实例时默认只采启动之后的记录。如果早于启动的消息必须补入，部署前按获准范围选择回补模式。既有状态目录重启会沿用原进度；直接更改启动模式不能重置原游标。现场停启应保留状态目录中的待投递批次。

只做单个测试对端或白名单私聊联调时，运维在启动前填好 `QTRADE_PRIVATE_PEER`，并使用新的专用状态目录。启用筛选后，读取其余对端和群聊的事件序号只推进游标，其消息不进入上送队列。新增、更换或移除对端限制均应使用新状态目录，保留旧目录供原范围内未确认批次恢复。

| 观察结果 | 含义与处理 |
|---|---|
| `daemon_running` | 此状态目录对应的桥接后台是否运行。使用 `Status.cmd` 再查看 `phase`、`queued_messages`、`queued_batches` 和 `source_error` |
| `queued_messages` 连续增加 | 本地存在等待接收回执的消息。核对行内接收服务、路由、证书及来源登记；网络恢复后继续投递原批次 |
| `SLOT_NOT_ELIGIBLE` / `SLOT_IDENTITY_UNKNOWN` | 核对指定槽位属于当前 WSL 实例、已启用的 redroid 企点账号，上游已记录该账号身份 |
| `SLOT_IDENTITY_CHANGED` / `EVENT_RETENTION_GAP` | 账号已换代或源事件超过保留期，此时停止推进并回报 `source_unavailable`。保留原状态目录和待发批次，核对新身份或缺失范围；经运维确认后，为新授权身份使用独立状态目录，或在新目录用 `history` 补当前代际仍保留的记录 |
| `STATE_BINDING_CONFLICT` | 该状态目录已绑定其他来源、槽位、库路径或接收地址。核对配置与原部署记录 |

接收端心跳包含上游记录的账号状态。未配置状态接口时，QTrade 业务库中账号为 `running` 且最近活动在 60 秒内，才上报 `client_running=true` 和 `logged_in=true`，其余情况为未知；此模式下 `online=null`。

配置状态接口后，桥接通过只读 `GET /api/v1/accounts/<槽位>/session-reset` 查询 `channel_status.native_state`，与 QTrade 控制台“企点原生界面”一栏使用同一字段。地址支持 HTTPS；仅本机回环 IP 或 `localhost` 允许 HTTP。检查现场跨机地址、证书和令牌权限；如为状态接口和批次接收接口指定 `HTTP_CA_FILE`，该文件应包含两者所需的 CA。确认返回槽位和实际账号身份均匹配、上游检查发生在过去 0 至 60 秒内，才按下表上报。状态服务不可达时，桥接仍可读取并上送业务库中的新消息。

| 已配置状态接口时的原生状态 | `client_running` | `logged_in` | `online` |
|---|---|---|---|
| `online` | `true` | `true` | `true` |
| `offline` | `null` | `null` | `false` |
| `unknown`、过期、身份不匹配、接口调用失败 | `null` | `null` | `null` |

运维可运行 `check-source` 查询一次当前证据。持续运行时最多每 5 秒异步查一次；`status` 展示本地最新检查，超过 60 秒的原生在线或离线结果会转为未知。有效结果带 `presence_evidence=qtrade_native_status` 和上游时间 `native_checked_at`（Unix 秒）。`qtrade_native_stale` 表示时间超限，`qtrade_native_identity_mismatch` 表示槽位或账号不符，`qtrade_native_unavailable` 可优先检查服务、令牌和证书。

在 WSL 内直接运行时，将内层 tar.gz 解压到 Linux 本地目录，进入包含 `redroid-collector` 的目录。`HUAXIA_ENV_FILE` 可指定已配好的配置文件绝对路径。以下命令先检查配置和数据源，再启动后台。

```sh
export HUAXIA_ENV_FILE=/etc/huaxia/redroid.env
./redroid-collector check-config
./redroid-collector check-source
./redroid-collector start
./redroid-collector status
```

`run` 适合由既有进程管理器前台托管。`once` 执行一次采集与上送，会使用配置的真实接收地址。受控联调可在已授权的测试槽位、独立状态目录和隔离接收服务上使用。`./redroid-collector stop` 停止本桥接的后台实例。

验收时先核对来源心跳，再观察目标槽位中新发生的一收一发。只有上游确认已发送的消息才应作为出向记录。用获准的消息标识核对接收端原始消息及批次回执。仅上游已将原图缓存标为 `ready`，且路径、大小和 SHA-256 校验通过时，采集端才传原字节；其余情况随消息标记 `missing_original`。账号轮换时核对所属代际和进度是否正确。后台存活、源数据库结构检查通过、接收端确认、Dify 解析和下游回执各有独立证据。测试和排障可只共享状态代码、计数与回执标识。

## 基础软件与交付范围

已有正常运行的 QTrade 时，日常启动只使用本桥接 ZIP 和现场配置。其上游 QTrade Windows x64 / WSL2 环境通常另含适配 Android Binder 的 Linux 内核、可运行 Docker 的 Linux 用户空间、已部署的 redroid Android 镜像、行内获准的企点客户端和账号槽位，以及把消息写入业务库的 QTrade Agent。

运维留存的上游组件包名为 `QTrade-WSL-Collector-2.2.32-x64-offline.zip`，位于 2026-12-01 的 `QTrade-Windows-IM-Offline-20261201` 交付目录。它含 28 个面向 Linux x86-64 / CPython 3.12 的离线 wheel，配套 `prepare-wsl.sh` 只能在已有 WSL Python 环境里准备新的 Agent 运行目录。桥接本身无需安装该 wheel 包。次日同名版本的 `capture-fix` 是微信采集修正候选。两者均未提供空机所需的 WSL 发行版、内核、Android 镜像或企点账号。

面向空机，须另行交付并验收获准的 Windows/WSL2 安装介质、适配内核与 Linux rootfs、Docker/redroid 镜像、匹配的 Android 企点安装包、QTrade Agent 及账号开通流程，再配置业务表、媒体、跨网接收和行内证书。基础资产的版本、分发授权、目标机安装、重启及真实账号登录由该基础环境的交付负责。华夏桥接 ZIP 只交付读取现有 QTrade 业务库并上送的一段。
