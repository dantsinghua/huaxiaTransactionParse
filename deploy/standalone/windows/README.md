# 华夏企点交易员端 · Windows x64

安装华夏交易员端后，用交易员平时使用的 Windows 账号打开工作台。先执行环境检查，再准备环境，最后启动企点并在官方客户端内完成登录。每名 Windows 用户有独立的发行版注册、状态和 Android 数据。安装及首次启用 Windows 功能可能出现系统 UAC。日常运行使用普通用户权限。

## 首次准备

- 使用 Windows x64，开启硬件虚拟化，预留可写系统空间和用户数据盘空间。IT 策略须允许 WSL2、虚拟机平台及本产品安装。所需 WSL MSI、内核、Linux 文件系统、Android 镜像与企点 APK 均从本地安装目录读取。
- 安装程序将程序文件放在受保护的 `%ProgramFiles%\Huaxia\HuaxiaQidian`。系统配置步骤只从这个位置启动。系统管理员接受 UAC 后，启用 WSL、虚拟机平台，并按需安装已核验的 Microsoft WSL MSI。安装器遇到已有兼容版本会沿用该版本。
- 显示 `REBOOT_REQUIRED` 时，保存工作，按单位维护安排人工重启 Windows，再打开工作台继续“准备”。程序记录本次开机状态，在系统要求的重启完成前会继续提示。
- 发行版固定名为 `Huaxia-Qidian`，其数据在 `%LOCALAPPDATA%\HuaxiaQidian\wsl`。同名发行版若位于其他目录，会报告 `DISTRO_NAME_CONFLICT`。注册成功后只在本产品发行版内执行 guest 初始化、启动、停止和状态查询。
- 首次准备会将 Android 镜像和企点 APK 从安装盘的实际位置转换为本发行版可读的 Linux 路径。若报 `PAYLOAD_PATH_UNAVAILABLE`，检查该 Windows 盘在本发行版的 WSL 自动挂载配置和 Windows 账号读权限。

## 与已有 WSL 共存

WSL2 的 `.wslconfig` 内核设置对该 Windows 用户的所有 WSL2 发行版生效。已有发行版时，华夏先尝试使用当前内核。Binder 可用就继续；不可用时返回 `BINDER_KERNEL_CONFLICT`，由主机运维协调共享内核方案。已有自定义内核配置同样受保留。

当前用户没有其他注册发行版且未指定自定义内核时，可以配置随包 Binder 内核。内核存放在 `%LOCALAPPDATA%\HuaxiaQidian\kernel`，卸载程序后仍保留。已有 `.wslconfig` 的其他项目和编码会保留，修改前的副本留在同目录，文件名形如 `.wslconfig.huaxia-before-<编号>.bak`。显示 `WSL_KERNEL_RESTART_REQUIRED` 时，本次 WSL 仍在使用旧内核。由用户在共享任务都已结束后按维护安排释放旧 WSL 会话或人工重启 Windows，再执行“准备”。工作台不会代为停止其他发行版或 Docker。

## 状态与恢复

| 工作台状态 | 处理 |
|---|---|
| `PREPARE_REQUIRED` / `NOT_REGISTERED` | 用当前交易员身份开始或继续准备 |
| `PREPARED` | 发行版已注册，Android 镜像和 APK 已经 guest 初始化确认，可以启动 |
| `STARTED` / `STOPPED` | 本次动作已完成。通过状态页面分别查看 Android、企点安装和连接状态 |
| `ELEVATION_DECLINED` / `WINDOWS_INSTALLER_BUSY` | UAC 被取消，或另一项 Windows 安装正在进行。条件恢复后重新准备 |
| `VIRTUALIZATION_UNAVAILABLE` | 核查 BIOS/UEFI 虚拟化、Windows 虚拟机平台、Hyper-V 启动条件及单位策略 |
| `WSL_SERVICE_UNAVAILABLE` / `WSL_COMMAND_TIMEOUT` | WSL 服务未响应。确认本次任务已结束后重试。可安全重试的服务请求会进行有限次数重试 |
| `DISTRO_NAME_CONFLICT` / `DISTRO_DIRECTORY_CONFLICT` | 核对当前 Windows 用户、实际注册位置及本产品目录所有权 |
| `DISTRO_REGISTRATION_MISSING` / `IMPORT_RECOVERY_REQUIRED` / `DISTRO_CONTENTS_UNVERIFIED` | 保留现有数据目录，请运维核查本产品 VHD 和注册状态。准备中断时程序先尝试恢复自己发起的导入 |
| `GUEST_…` | 客户端保留 guest 返回的错误枚举，供运维核对对应的独立发行版和组件 |

“停止”仅停止本产品的 Android 服务。Windows 卸载只移除程序，保留本用户的数据目录、发行版注册和关联内核。同一账号重新安装产品后可以继续使用。运维彻底销毁环境前应先确认备份、用户授权、共享内核引用及其他发行版依赖。

## 运维入口

`bootstrap.ps1 -Action Check|Prepare|Start|Stop|Status` 向工作台返回一行 JSON；`ok` 表示该命令执行结果，`status` 是处理结果，`registered`、`features_ready`、`wsl_installed` 对应宿主环境。等待 Windows 或 WSL 重启时退出码为 10。成功退出码为 0。guest 状态分为服务、Android、应用安装和连接四项。已启动 Android、已安装企点、交易员已实际登录和真实业务消息可用，须分别核验。
