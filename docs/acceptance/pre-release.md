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
- **独立 Worker 主机**：在另一台虚拟机上用 `install.sh --worker` 安装，经原生
  TLS 连接 Server 并完成同步（分机部署目前只在同一台机器的回环地址上测试过）。

## Windows

Windows 是目标平台，需要完整支持 Server、Worker 与一体化部署（`REQ-NFR-01`）。
目前的代码与测试只在 Linux 上运行过。

环境：Windows 虚拟机，安装 Git for Windows（含 git-lfs 与 OpenSSH）。

- **自动化测试**：在 Windows 上运行全部自动化测试（SQLite 与 PostgreSQL），
  记录失败与不适用的项。
- **Server 与一体化**：启动、数据库迁移、初始管理员、Web 界面、原生 TLS、
  执行日志的写入、截断与清理，数据目录、配置与主密钥的访问权限。
- **同步**：HTTPS、SSH 与 LFS 各完成一次真实同步，包括凭据的传递、主机密钥
  校验与私钥文件的权限。
- **推送的命令行长度**：整条 `git push` 命令行按 30000 个字符分批（技术设计
  第 16.3 节）；用大量、长名称的 ref 验证不超过系统上限。
- **取消与停止**：取消执行中的运行、停止 Worker 与一体化时，Git 及其子进程
  （git-lfs、`git-remote-https`、ssh）全部结束，被中断的运行按技术设计第 9.3
  节上报。
- **作为服务运行**：开机启动、停止与重启、异常退出后的恢复、升级。
- **离线安装**：在无互联网的主机上完成安装。

阅读代码发现的不兼容点（未在 Windows 上运行，需要在设计中逐项解决）：

- 凭据经 `#!/bin/sh` 的 askpass 脚本传给 Git，脚本靠 `chmod` 获得执行权限；
- SSH 命令行使用 `/dev/null` 并按 POSIX 规则转义，私钥文件靠 `0600` 保护，
  而 Windows 的 OpenSSH 检查的是访问控制列表；
- Git 在独立的进程组中运行、取消时结束整个进程组，Windows 上只结束 Git 本身；
- 服务以 SIGTERM 停止，Windows 服务没有对应的信号；
- 配置、主密钥与数据目录的保护依赖文件权限位；
- 离线安装包、`install.sh` 与 systemd 单元只适用于 Linux，Windows 的交付与
  服务形式尚未设计；
- 集成测试依赖本机 `sshd` 与 POSIX 信号。
