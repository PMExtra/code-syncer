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

需求的目标平台是 Linux（[产品需求](../requirements.md)的非功能需求），Windows
不在其中；代码中有两处为 Windows 准备的分支，都没有在 Windows 上运行过。
测试前先确认 Windows 的支持范围（例如只支持 Worker）。

- **推送的命令行长度**：Windows 上整条 `git push` 命令行按 30000 个字符分批
  （技术设计第 16.3 节）；用大量、长名称的 ref 验证不超过系统上限。
- **取消与停止**：Windows 没有进程组信号，取消时只结束 Git 进程本身；验证
  git-lfs、`git-remote-https`、ssh 等子进程是否残留并占住输出管道，使取消或
  Worker 停止卡住。
- **自动化测试**：在 Windows 上运行确定范围内的测试，记录不适用或失败的项。
