# 发布前环境测试清单

需要真实 systemd 或 Windows 环境才能验证的测试集中记录在这里，产品发布前在
虚拟机上统一执行。开发期间遇到这类需求时只在此登记，不为它单独搭建环境；
执行后把结果写入对应里程碑的验收记录，并从本清单中删除已完成的条目。

## systemd

环境：Rocky Linux 8 与 Debian 13 的虚拟机，x86_64 与 aarch64，用离线安装包
安装（不带 `--no-systemd`）。来源为 [M3 验收记录](./m3.md)第 6 节列出的
未验证部分与[技术设计](../design.md)第 9.3、18.1 节。

- **安装与启动**：`install.sh` 安装三个单元并 `daemon-reload`，不启用、不启动；
  一体化、Server、Worker 单元各自能启动，`StateDirectory` / `CacheDirectory`
  的属主与权限正确；一体化单元与另外两个单元互斥（`Conflicts`）。
- **加固选项下的同步**：在单元的加固选项（`ProtectSystem=strict`、
  `ProtectHome`、`PrivateTmp` 等）下完成一次真实同步，覆盖 HTTPS、SSH 与 LFS
  （git、ssh、git-lfs 的临时文件与缓存都能写入）。
- **停止执行中的运行**（`KillMode=mixed`）：运行执行期间 `systemctl stop` 与
  `systemctl restart`，Git 进程由 Worker 结束，运行以可重试的 `LEASE_EXPIRED`
  上报并按重试策略重新执行，已推送的 ref 保留结果；服务在 `TimeoutStopSec`
  之内退出，没有残留的 git、ssh、git-lfs 进程。
- **停止卡住的探测与凭据检查**：轮询探测或凭据检查卡在无响应的服务器上时
  停止服务，服务很快退出，不等到它们各自的时限。
- **一体化的停止顺序**：先停内置 Worker 并等它报告被中断的运行，再停 Server。
- **异常退出与升级**：进程异常退出后按 `Restart=on-failure` 重启；安装新版本
  后重启服务，数据库迁移在启动时执行；拒绝降级。
- **运行方式切换**（技术设计第 18.5 节）：以 root 直接运行 `migrate` 或一体化后
  启动服务，服务指出属于 root 的文件并给出修复命令，`repair-permissions` 修复后
  服务正常启动（适配期间只在 WSL 中不经 systemd 实测）。
- **独立 Worker 主机**：在另一台虚拟机上用 `install.sh --worker` 安装，经原生
  TLS 连接 Server 并完成同步（分机部署目前只在同一台机器的回环地址上测试过）。

## Windows

Windows 适配已验收，结果见 [Windows 适配验收记录](./windows.md)。

环境：适配期间在 Windows 开发主机上搭建的 VMware 虚拟机可以直接复用，不需要另行
搭建（验收记录第 1 节）。虚拟机为 Windows Server 2019（17763），快照 `clean`
（只有系统）、`deps`（另装有 Python 与 Git）、`deps-running`（同上，开机状态）、
`full-running`（另有 PostgreSQL 18.6 服务与 WSL1 中带 `sshd`、git 的 Debian 13，
可运行全部测试）；冒烟测试用 `packaging/smoke-vmware.sh` 运行。重建
`full-running` 时注意：内核版本 17763（Windows 10 1809 与 Windows Server 2019）
的 WSL1 没有 `wsl --import`，Debian 中 systemd 软件包的安装后脚本也因缺少文件锁
支持而失败。因此 Debian 经商店的启动器安装，跳过该安装后脚本，并手工创建 `sshd`
系统用户。

尚未验证的：

- **未提升权限的控制台**：在安装后的主机上以普通用户运行，得到以管理员身份运行
  的指引（技术设计第 18.5 节）。
- **并行运行测试**：用 `-n auto` 运行全部测试（SQLite 与 PostgreSQL），包括经
  WSL 中 sshd 的 SSH 测试；端口取自 20000–32767（技术设计第 16.1 节）。
- **服务停止时上报被中断的运行**：运行执行期间停止服务（Shawl 发送 Ctrl+C），
  运行以可重试的 `LEASE_EXPIRED` 上报，没有残留的 git、ssh、git-lfs 进程。
