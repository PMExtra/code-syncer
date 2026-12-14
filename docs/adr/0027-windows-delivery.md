# ADR-0027 Windows 交付：离线安装包、可选服务与文件保护

- 状态：提议（w6 实测后定稿）
- 日期：2026-12-14

## 背景

Windows 是目标平台，Server、Worker 与一体化都要支持，MUST 能完全离线安装
（`REQ-NFR-01`）。Linux 的离线安装包自带 Python 运行时与 git-lfs（`ADR-0024`），
以 systemd 运行，靠文件权限位保护配置与主密钥。用户对 Windows 的交付已确定：

- 提供离线安装包；注册为系统服务是可选的。
- 不二次发行 Python 与 Git：安装时只检查它们已安装且版本符合要求，否则拒绝
  安装并给出安装指引。
- 服务包装程序可以随安装包提供，但只进入 Windows 的发行包。
- 只支持 x86_64，不支持 ARM64；不提供 Windows 容器镜像。
- 支持 Windows 10 及以上、Windows Server 2019 及以上。

本 ADR 与 `ADR-0024` 并列，不改变 Linux 的交付。

## 决策

- **安装包**：`code-syncer-<版本>-windows-x86_64.zip`，附 `SHA256SUMS`。包含
  `code_syncer` 与全部依赖的 wheel（适用于 CPython 3.15 `win_amd64` 的 wheel，
  含 `abi3` 与纯 Python 的 wheel，按 `uv.lock` 导出、带哈希）、安装脚本 `install.ps1`、服务包装程序、示例配置与许可证。
  安装包在 Linux 的构建环境中与 Linux 安装包一同构建，不需要 Windows 构建机。
- **主机提供 Python 与 Git**：
  - Python 3.15 x86_64（CPython，标准构建），为所有用户安装在服务账户可读的
    位置。安装脚本拒绝用户目录下的安装（含 Microsoft Store 版本），因为服务
    账户无法读取。自 3.14 起 python.org 默认的 Python 安装管理器按用户安装；
    安装指引给出为所有用户安装的方式，具体途径在 w6 确认。
  - 运行 Worker（含一体化）时需要 Git for Windows ≥ 2.48 x86_64，含 git-lfs：
    `worker` 角色、`-Service worker` 与 `-Service all-in-one` 时检查不通过即拒绝；
    `server` 角色没有 Git 时只提示一体化需要它。
  - 检查不通过时拒绝安装，指出缺少什么、要求的版本与获取方式。
- **安装位置**：版本目录 `C:\Program Files\code-syncer\releases\<版本>`，其中
  用主机上的 Python 创建虚拟环境，并从包内的 wheel 离线安装（`--no-index`、
  校验哈希）；`current` 是指向当前版本的目录联接。配置、主密钥、数据与缓存在
  `C:\ProgramData\code-syncer` 下（`config.yaml`、`master_key`、`data\`、
  `cache\`）。控制台入口是版本目录下的 `bin\code-syncer.cmd`，服务由 Shawl
  直接启动虚拟环境中的 `python.exe`；两者都以隔离模式（`-I`）运行
  `code_syncer` 模块，不使用虚拟环境生成的 `code-syncer.exe`。w6 验证两点：
  `.cmd` 在 Ctrl+C 后是否询问"终止批处理"（会则换用其他启动方式）；虚拟环境的
  `python.exe` 会再启动真正的解释器，Shawl 的 Ctrl+C 与强制结束是否都能到达
  解释器及其 Git。
- **安装脚本 `install.ps1`**：以管理员身份运行，兼容系统自带的 Windows
  PowerShell 5.1，可重复执行。与 `install.sh` 对应：
  - 首次安装记录主机角色（`server` 或 `worker`），之后沿用；`worker` 角色不
    创建主密钥；
  - 当前版本较新时拒绝安装（不支持降级）；
  - 不存在时创建示例配置与主密钥，已存在的文件不覆盖；
  - 设置 `C:\ProgramData\code-syncer` 的访问控制列表（见下）；服务账户的
    授权在注册服务时加入（虚拟服务账户在服务注册之后才存在），之后再次运行
    时保持。
- **可选的服务**：`install.ps1 -Service <server|worker|all-in-one>` 注册一个
  名为 `code-syncer` 的服务，以虚拟服务账户 `NT SERVICE\code-syncer` 运行。
  注册后启动类型为手动、不启动，与 Linux"安装但不启用单元"相同。异常退出后
  重启。
- **服务包装程序选用 Shawl**：MIT 许可证，2026 年仍在发布新版本，单个原生
  可执行文件，不依赖 .NET。停止服务时它向服务进程发送 Ctrl+C，等待时限可配置；
  Worker 与一体化设为 90 秒，Server 30 秒，与 systemd 单元的 `TimeoutStopSec`
  相同；收到 Ctrl+C 后的行为见 `ADR-0026`。
  版本与 SHA-256 固定在仓库中，构建时校验，许可证随包附带。
- **文件保护**：`C:\ProgramData\code-syncer` 不继承上级目录的权限，
  `SYSTEM` 与 `Administrators` 完全控制；服务账户对配置只读，对 `data\` 与
  `cache\` 可写；`master_key` 只允许 `SYSTEM`、`Administrators` 与服务账户读取。
  不注册服务时，以管理员身份在控制台运行。
- **验证**：在 Windows Sandbox 中断网测试：缺少 Python 或 Git 时拒绝安装；
  安装后重复安装、降级保护、访问控制列表；注册服务、启动、`/healthz`、初始
  管理员登录、内置 Worker 上线、停止时被中断的运行正确上报。最低支持版本
  （Windows 10 / Server 2019）在验收时另行测试一次。

## 放弃的方案

- **携带 Python 运行时**（如 Windows 的嵌入式发行版）：用户决定不二次发行，
  Python 的安全更新应由主机管理。
- **携带 git-lfs**：Git for Windows 默认已包含 git-lfs。
- **WinSW**：同样是 MIT 许可证且在维护，停止时也发送 Ctrl+C；但自包含版本约
  18 MB（带 .NET 运行时），另一种版本依赖 .NET Framework 4.6.2，配置用 XML。
- **NSSM**：多年没有新版本。
- **用 pywin32 自己实现服务**：增加依赖，且服务控制与 Ctrl+C 两条停止路径
  需要分别实现。
- **MSI 安装程序**：需要额外的构建工具链，PowerShell 脚本与 `install.sh` 对应，
  便于对照维护。
- **以 `LocalSystem` 运行服务**：权限过大；虚拟服务账户无需管理口令，访问
  控制列表可以精确授权。

## 影响

- 主机上的 Python 被卸载或换成不兼容的版本时，虚拟环境失效，需要重新运行
  安装脚本。Python 的补丁版本升级不影响虚拟环境。
- 依赖没有适用于 CPython 3.15 `win_amd64` 的 wheel（含 `abi3`）时构建失败。
- 只能注册一个服务，按角色选择 Server、Worker 或一体化。
- 默认目录不含空白，满足 SSH 运行对临时目录路径的要求（`ADR-0025`）。
