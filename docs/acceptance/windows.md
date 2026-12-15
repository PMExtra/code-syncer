# Windows 适配验收记录

- 日期：2026-12-15
- 标准：[产品需求](../requirements.md) `REQ-NFR-01` 中 Windows 的部分，以及
  [发布前环境测试清单](./pre-release.md)的 Windows 一节。
- 方案与取舍：`ADR-0025`（Git 运行环境）、`ADR-0026`（取消与停止）、
  `ADR-0027`（交付）、`ADR-0028`（运行方式切换时的访问权限）；技术设计第 8.10、
  14.3、16.1、18.4、18.5 节。
- 测试文件未注明目录的在 `tests/integration/`，`unit/` 指 `tests/unit/`。

## 1. 环境

| 用途 | 环境 |
| --- | --- |
| 开发与自动化测试 | Windows 11 x86_64（26300），Python 3.15.3，Git for Windows 2.56.1 |
| Git for Windows 的下限 | 便携版 2.45.2、2.47.1、2.48.1 运行全部测试 |
| 安装与服务 | 断网的 Windows Sandbox（Windows 11 26100），Python 3.15.3 与 Git for Windows 2.56.1.2 的离线安装程序 |
| 最低服务器版本 | VMware 虚拟机中的 Windows Server 2019（17763），联网；冒烟测试由 `packaging/smoke-vmware.sh` 执行：从只有系统的快照完整运行（安装 Python 3.15.3 与 Git for Windows 2.56.1.2），以及在已装好两者的快照上以 `-SkipDeps` 运行；全部自动化测试在同一虚拟机中运行，PostgreSQL 18.6 为本机服务，SSH 测试的服务端是虚拟机中 WSL1 的 Debian 13 |
| PostgreSQL | WSL（Debian）中 Docker 的 `postgres:18-alpine` |
| SSH 测试的服务端 | WSL 中的 `sshd`（技术设计第 16.1 节） |
| Linux 回归 | WSL（Debian），SQLite 与 PostgreSQL |

## 2. 自动化测试

验收时的结果（SQLite 与 PostgreSQL 各一次，两者相同）：

| 平台 | 通过 | 跳过 |
| --- | --- | --- |
| Windows 11 | 426 | 2（只在 POSIX 上运行的属主与权限测试） |
| Windows Server 2019 | 426 | 2（同上） |
| Linux | 422 | 6（只在 Windows 上运行的测试） |

沙盒冒烟测试 24 项全部通过。

Git for Windows 2.45.2 上 66 个测试失败（schannel 对配置了 CA、以 IP 地址访问的
服务器校验失败），2.47.1 与 2.48.1 与 2.56 的结果相同，因此 Worker 的启动检查
要求 ≥ 2.48（`ADR-0025`）。

## 3. 清单逐项

| 清单项 | 证据 |
| --- | --- |
| 自动化测试 | 第 2 节 |
| Server 与一体化：启动、迁移、初始管理员、Web 界面 | 自动化测试；沙盒冒烟测试（`packaging/smoke-windows.ps1`）以服务启动、`/healthz`、初始管理员登录与改密码、内置 Worker 上线；宿主机上试装后打开 Web 界面 |
| 原生 TLS | `test_split_deployment.py::test_split_deployment_over_tls_with_many_refs`、`test_worker_verifies_native_tls_req_net_04` |
| 执行日志的写入、截断与清理 | `unit/test_run_logs.py`（读写互斥、Windows 上的改名与删除重试）、`test_retention.py` |
| 数据目录、配置与主密钥的访问权限 | 冒烟测试：数据根目录不含 `Users`，服务账户只读根目录、可写数据与日志目录；重复安装后不变 |
| HTTPS 同步、凭据传递 | 自动化测试经 Git for Windows 与 schannel 同步（askpass 传递凭据） |
| SSH 同步、主机密钥、私钥权限 | `test_ssh.py` 全部（WSL 的 `sshd`，Git 自带的 ssh）；`unit/test_git_session.py`（私钥以 LF 写入并只授权运行账户） |
| LFS 同步 | `test_lfs.py` 全部 |
| 推送的命令行长度 | `test_git_batching.py::test_long_ref_names_stay_under_the_command_line_limit_req_nfr_01`：300 个约 200 字符的 ref，推送分批，每条 Git 命令行都短于 32767 个字符；`for-each-ref --contains` 同样分批（技术设计第 8.5 节） |
| 取消与停止 | `test_cancel_stops_git_helpers_req_exe_05`、`test_ctrl_break_reaches_the_worker_not_its_git_adr_0026`、`test_shutdown.py`、`test_stopping_the_worker_*`；冒烟测试中服务停止时内置 Worker 先于 Server 停止 |
| 作为服务运行 | 冒烟测试：虚拟服务账户、手动启动、经 `current` 运行；停止；进程被结束后由 Shawl 重新启动；服务运行时安装下一版本，重启后运行新版本。开机启动：改为自动启动后在沙盒内重启系统，服务随系统启动，`/healthz` 正常（一次性实测） |
| 离线安装 | 断网沙盒中完成 Python、Git 与安装包的安装 |

## 4. 运行方式切换与访问权限

`REQ-NFR-01` 在适配期间新增的要求（`ADR-0028`，技术设计第 18.5 节）：

| 情形 | 证据 |
| --- | --- |
| 启动检查指出无法访问的文件并给出修复命令 | `unit/test_access.py`；WSL 中实测：root 直接运行时警告，之后服务账户启动时指出属于 root 的数据库、只有 root 可读的配置、属于 root 的日志目录 |
| 修复命令列出修改、确认后执行 | `unit/test_access.py`；WSL 中实测回答否、非交互、回答是与 `--yes` |
| Windows 服务账户无法写入数据库 | 冒烟测试：服务日志中指出数据库与修复命令，`repair-permissions` 修复后服务正常启动 |
| 缓存由其他账户创建（dubious ownership） | 沙盒中以虚拟服务账户实测管理员创建的仓库被 Git 拒绝；`unit/test_git_session.py::test_git_trusts_the_directory_it_runs_in_req_nfr_01_adr_0027` |
| 非独占的缓存目录 | `unit/test_access.py::test_a_cache_others_can_write_is_fine_req_nfr_01_adr_0028`；缓存目录中不属于 Worker 的目录（如 `lost+found`）不检查 |
| 数据根目录不可进入（未提升权限的控制台） | `unit/test_access.py::test_a_config_directory_out_of_reach_comes_with_guidance_req_nfr_01_adr_0028`（以拒绝访问模拟） |
| `migrate` 与 `admin reset-password` 只检查数据库 | `unit/test_access.py::test_admin_commands_check_only_the_database_req_nfr_01_adr_0028` |
| 修复不被引到别处 | WSL 中实测：数据目录中指向 `/etc/shadow` 的符号链接只改链接本身；`--data-dir /var/lib` 被拒绝；`unit/test_access.py` 覆盖多硬链接文件、Windows 上的目录联接与系统目录 |

## 5. 未验证的部分

- **Windows 10**：没有单独测试（用户决定）。Windows 10 1809 与 Windows Server 2019
  同为 17763 内核，Server 2019 上全部自动化测试（含其中 HTTPS、SSH 与 LFS 的同步）
  与冒烟测试都已通过，更新的 Windows 10 版本内核更新。安装脚本也接受 1809 之前的
  Windows 10（1507–1803），这些版本没有测试，微软已停止支持。
- **未提升权限的控制台**：读不到数据根目录时的指引只在单元测试中以拒绝访问模拟，
  没有在安装后的主机上以普通用户实测。
- **服务停止时上报被中断的运行**：控制台中 Ctrl+C 与 Ctrl+Break 的路径有自动化
  测试，服务停止由 Shawl 发送 Ctrl+C，冒烟测试只验证了停止顺序，没有在执行中的
  运行。

后两项留在[发布前环境测试清单](./pre-release.md)中。

## 6. 已知问题与后续事项

- **并行运行测试**（技术设计第 16.1 节）：验收之后引入的 pytest-xdist 并行与
  测试端口的选取只在 Linux 上验证过；下次在 Windows 上工作时用 `-n auto` 运行
  全部测试（见[发布前环境测试清单](./pre-release.md)）。
- **schannel 的错误分类**：只收录了实测见到的两种报错（不受信任的根证书、主机名
  不匹配），其他 `SEC_E_*` 错误按未知的 Git 错误处理。
- **执行日志的边界情况**（技术设计第 14.3 节）：运行结束后迟到的日志追加，恰逢
  上一次收尾留下的"已合并"标记仍被其他进程占用时，这段日志会被丢弃；往 gzip
  末尾追加时中途失败（如磁盘写满）会损坏日志（原有行为）。
- **停止时的名额计数**：Ctrl+C 恰好落在提交任务入队之后、返回之前，且收尾时再次
  按下 Ctrl+C，排队的任务不计入运行中的数量，临时目录可能在它结束前被删除。
- **SSH 服务端**：测试连接的是 WSL 中的 `sshd`，没有连接 Windows 自带的 OpenSSH
  服务端；客户端是 Git 自带的 ssh，与服务端的实现无关，不再单独验证。
- **经 SSH 传输 LFS 对象**：Linux 上也没有验证过，不是 Windows 特有的问题。
- **Windows 上修复与目录联接的竞争**（`ADR-0028`）：计划与执行之间新建的目录
  联接会被 `icacls /T` 跟随；执行前再次检查，窗口很短，风险已接受。
- **迁移时传给 Alembic 的 URL 隐去了口令**（`server/migrate.py`）：Alembic 使用
  传入的连接，不用这个 URL，目前不受影响；离线迁移时才会用到。
- **缓存仓库深处的属主问题**（`ADR-0028`）：启动检查只看到仓库目录的直接条目，
  更深处的问题在运行时以 Git 的权限错误出现，由修复命令处理。
