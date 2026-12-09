# 华夏企点消息采集器 · Windows x64

此包是获准读取兼容消息源的 Windows 桥接；独立纯企点工作台的职责是显示和操作客户端。交易员使用自己的 Windows 账号登录原生企点。运维配好这台电脑的来源和接收地址后，交易员解压整个 ZIP，双击 `Start.cmd` 即可在当前会话后台运行。双击 `Status.cmd` 查看最近一次检查。包内自带 Python，无需在交易员电脑安装 Python 或配置开发环境。

## 运维首次配置

1. 核对 ZIP 的 SHA-256 与随包校验文件。解压到交易员有权访问的专用本地目录，例如 `C:\Huaxia\QidianCollector`，保留完整目录结构。将 `collector.env.example` 复制为 `collector.env`，放在 `Start.cmd` 同级。采用 UTF-8，每行一个 `KEY=value`。进程环境变量优先。用 `HUAXIA_ENV_FILE` 可以指定另一份配置文件。
2. 配置接收端完整地址、来源和密钥。公网入口使用行方登记的 HTTPS 域名及精确路径 `/v1/qidian/batches`，填写该来源专属的客户端证书链和私钥路径。系统已信任服务器签发机构时可省略 `HTTP_CA_FILE`。先前的内网单向 TLS 或本机 HTTP 联调可将客户端证书、私钥两项都留空。
3. 用交易员自己的 Windows 会话启动企点，再双击 `Start.cmd`。默认每 5 秒轮询，每 30 秒生成一次心跳。首次读取新来源时会从支持会话表的开头采集已有记录；接入前应确认历史范围已获批准，授权范围较小时由运维提供限定范围的来源。只在批准的账号及数据目录上启用。
4. 双击 `Status.cmd` 两次，间隔至少一个轮询周期，核对 `checked_at` 是否向前更新，以及 `capture_status` 与 `transport`。实时采集时核对 `account_id`，快照导入时核对 `source_account_id`。行内接收人员用相同来源标识和观测时间核对心跳。

| 设置 | 填写内容 |
|---|---|
| `QIDIAN_SOURCE_ID` | 接收端登记的本机唯一来源标识，重启和升级沿用原值 |
| `QIDIAN_API_KEY` | 接收端为该来源分配的传输密钥，由运维单独配置 |
| `RECEIVER_URL` | 完整批次 POST 地址，例如 `https://receiver.bank.example/v1/qidian/batches` |
| `RECEIVER_CLIENT_CERT` / `RECEIVER_CLIENT_KEY` | 公网网关校验的 PEM 客户端证书链及配套私钥的绝对 Windows 路径。私钥只授予采集进程所属账号读取权限，并支持非交互加载。证书只用于收件地址，续发后重启本程序以加载新文件 |
| `HTTP_CA_FILE` | 可选，本机可读的 CA 证书文件绝对路径 |
| `QIDIAN_SOURCE_MODE` | 默认 `live`，采集本会话企点进程关联的库。导入运维提供的一致性副本时使用 `snapshot` |
| `QIDIAN_ACCOUNT_ID` | 指定获准的数字企点账号，建议现场显式绑定，尤其是多人或多账号电脑 |
| `QIDIAN_DATA_ROOT` | 非标准目录使用。填写包含数字账号子目录的绝对路径，或数字账号目录本身 |
| `QIDIAN_DB` | 指定该账号的消息库绝对路径；目录层级须含匹配的数字账号目录 |
| `QIDIAN_DB_KEY_FILE` | 仅在提供受支持的加密副本时填写，由运维提供的对应数据密钥文件绝对路径。文件为 16 字节原始数据 |
| `QIDIAN_STATE_DIR` | 队列、采集进度及状态的本机绝对目录，默认 `%LOCALAPPDATA%\HuaxiaQidian` |
| `POLL_INTERVAL_SECONDS` / `HEARTBEAT_SECONDS` | 采集轮询、状态心跳的间隔秒数，默认分别为 5、30 |
| `QIDIAN_UI_STATUS_PATH` | 选填。由运维在该版本客户端核验的本人状态控件 AutomationId 路径，按父子层级用 `/` 分隔 |
| `QIDIAN_PRESENCE_URL` / `QIDIAN_PRESENCE_API_KEY` / `QIDIAN_PRESENCE_CA_FILE` | 选填。行内已有授权的账号状态服务时填 HTTPS 地址、独立 Bearer 密钥和可选 CA 文件绝对路径 |

旧部署使用明文 HTTP 时，发送端在写请求前核对已连接的目标 IP，仅允许回环地址、RFC 1918 私有 IPv4 或 IPv6 ULA。行内 DNS 名可正常使用，使用其他地址范围需配置 HTTPS。

## 客户端、登录与在线

程序在启动它的 Windows 会话中识别 `QiDian.exe`，按进程路径、注册表及当前用户文档位置定位原生数据目录；也检查本机固定磁盘上的标准企点安装位置，例如 D 盘的 Program Files 目录。默认检查的地点包括当前文档目录的 `Tencent Files\<数字账号>\QiDian`、企点安装目录下的 `Files`，以及用户 AppData 中的 `Tencent\QiDian`。检查目标文件名为 `Msg3.0.db`。自定义安装或数据目录可按上表指定。

| 在 Status.cmd 看到的结果 | 如何处理 |
|---|---|
| `client_running=true` | 已找到当前 Windows 会话的客户端进程。进一步检查登录、在线和来源三个字段 |
| `client_not_running` / `login_window` / `account_signed_out` | 在运行采集器的同一桌面打开企点，并使用指定交易账号完成正常登录 |
| `message_database_not_found` | 核对企点实际数据位置、数字账号目录、库名及当前 Windows 用户的普通读取权限 |
| `account_attachment_unverified` / `multiple_attached_databases` | 未能把唯一文件关联到本会话企点进程。先核对客户端和目标账号，再按需指定账号与文件 |
| `logged_in=null` / `online=null` | 当前证据不足以确认相应状态。文件占用可确认账号的数据来源；登录、服务端在线情况分别核对 |
| `ready` | 本轮已成功读取指定来源。源库没有新行时也会显示此状态 |
| `read_blocked` | 查看同条状态的 `error_code`，核对源格式、账号、原文件及读取权限 |
| `transport=acknowledged` | 本地队列已经清空。有新消息时，在接收端按相同来源和消息 ID 核验入库 |
| `transport=retry_pending` | 上送暂未成功。核对地址、证书、来源密钥和接收端状态。服务恢复后自动重试 |
| `BACKGROUND_RUNNING` / `BACKGROUND_STOPPED` | 当前 Windows 会话中采集后台正在运行或已经停止。后台停止后仍可看到最后一次采样 |
| `NO_STATUS_YET` 或 `checked_at` 长时间未更新 | 检查 `Start.cmd` 启动结果，以及当前用户对状态目录的写权限。旧的状态文件会保留上次采样 |

客户端自身状态控件或授权状态接口可给出登录和在线的独立证据。界面只显示“已登录”时，`logged_in=true`，`online=null`。仅显示离线时，`online=false`，登录状态可为 `null`。状态依据可用时，随心跳返回 `presence_evidence`，其值包括 `client_self_status`（本人界面）、`bank_presence`（行内接口）及 `conflicting_sources`（双方结果冲突）。冲突时两个状态均为 `null`。取得唯一账号文件关联且可读时，即使在线状态未知也可继续采集。

可选行内状态接口接收 HTTPS GET，查询参数为 `source_id`、`account_id`，返回 JSON 中同名字段需与请求一致，`logged_in`、`online` 为布尔值，并提供带时区的 `observed_at`。超过 90 秒或领先本机超过 10 秒的报告会被忽略，请保持双方时钟同步。此接口由行内提供，通用 Windows 包可直接使用本机状态控件。

### 数据来源的前置条件

实时采集要求获准读取的 SQLite 具有受支持的原生消息表结构。采集器使用 SQLite 只读事务，活跃的 WAL 模式需要读取与主库匹配的 WAL 和 SHM 文件。正在写入的企点私有加密库无法通过此入口确认事务提交边界；即使提供数据密钥，实时模式仍会返回 `LIVE_ENCRYPTED_DB_REQUIRES_COMMITTED_EXPORT`。现场若使用这种库，连续采集须由行方提供持续更新且兼容的可读来源，或定期提供完成提交的一致性副本。普通企点已登录本身不能满足这个前置条件。

如现场提供已获授权的一致性副本，设置 `QIDIAN_SOURCE_MODE=snapshot`，同时填写 `QIDIAN_DB` 和 `QIDIAN_ACCOUNT_ID`。此模式将历史来源账号放在状态的 `source_account_id` 中；`account_id=null` 表示未验证桌面当前登录账号。副本应保留数字账号所在的目录结构。运维提供的 SQLite 副本应已完成检查点，或完整保留匹配的 WAL、SHM。对于受支持的旧格式加密副本，还须提供与此副本匹配的 `QIDIAN_DB_KEY_FILE`，副本在读取过程中须保持稳定且无写者。首个副本仅包含其中已有的记录。后续继续导入同一来源时，更新的一致性副本须保留此前的消息序号及身份。出现 `SOURCE_CHECKPOINT_IDENTITY_CHANGED` 或 `SOURCE_CHECKPOINT_ROW_MISSING` 时由运维核对库来源和备份范围。

图片与原消息同时采集。导入快照前一并准备同账号的 `Image` 目录，保留原始相对路径。图片尚未下载、文件缺失或校验失败时，对应图片项随原消息上传 `missing_original` 及原因。消息入队后采集位置会前移，原图晚到暂不自动补采。需完整交付原图时，应在采集前核实附件已经可读。

腾讯企点的账户中心和工作台提供有权限人员查看实时会话的入口。接入企业开放平台的应用需要按企业开通情况核对接口权限及覆盖的会话类型。本采集包使用上述本地文件来源。如现场仅开通后台查看权限，应先确认能提供该采集器支持的数据源。参见[腾讯企点客服管理员指南](https://cloud.tencent.com/document/product/1177/113707)和[腾讯企点开放平台](https://open.qidian.qq.com/)。

## 停启、排障和现场核对

程序随当前用户的 Windows 会话运行。首次启动成功会返回 `BACKGROUND_STARTED`；重复启动返回 `ALREADY_RUNNING`。需要检修时，双击 `Stop.cmd` 请求当前会话的采集器停止，等 `Status.cmd` 显示 `BACKGROUND_STOPPED` 后再替换程序或配置。登出后，下次登录重新双击 `Start.cmd`。升级或恢复时沿用原来源和状态目录。

状态目录中的 `collector.sqlite3` 包含持久采集位置与未确认批次，可能含待投递消息和原图。由获准用户管理配置及该目录，排障时优先提供 `status.json` 里的时间、状态和错误码。删除或替换数据库会影响历史重读和未确认批次。

现场联调使用获准的测试账号及会话。先检查心跳，再核对同一账号一条已发生的发送消息和一条接收消息，比较原生消息 ID、方向、时间与接收端记录。涉及原图和引用的场景分别核对原图字节校验、引用目标。暂缓接收再恢复，核对同一批次获得回执且业务消息只有一份。下游解析及投递各有独立回执，见 `protocol.md`。现场需另行验证当前 Windows 客户端版本、真实账号登录/在线状态、真实新增消息与行内跨网回执。
