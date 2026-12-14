# Windows 适配交接

- 日期：2026-12-14
- 读者：在 Windows 环境中接手适配工作的新会话。
- 状态：只有计划，适配工作尚未开始。Windows 适配验收后删除本文件。

上一个会话在 macOS 上的容器里工作，它的会话记忆不会带到新环境，因此本文件
同时记录了用户确认过的决定与工作流程。动手之前先读完本文件与 `AGENTS.md`。

## 1. 当前状态

- M1–M3 已合入 `main` 并推送（`2763d1f`）。`ADR-0001` 至 `ADR-0024` 都已在
  `main` 上，结论不能修改，只能用新的 ADR 取代。
- 分支 `windows/s0-requirements` 叠在 `main` 之上，只有文档改动：`REQ-NFR-01`
  写明 Windows 是目标平台；新增本文件；
  [发布前环境测试清单](../acceptance/pre-release.md)列出 Windows 上要测的内容
  与阅读代码发现的不兼容点。
- 代码与测试只在 Linux 上运行过：SQLite 与 PostgreSQL 各 383 个测试通过，
  Web 界面测试 69 个通过。没有任何一行在 Windows 上执行过，下面关于 Windows
  行为的判断都来自阅读代码，需要实测确认。
- M3 的遗留问题见 [M3 验收记录](../acceptance/m3.md)末尾的
  "已知问题与后续事项"，用户要求先记录、以后处理。

## 2. 用户已确认的决定

Windows 适配（2026-12-14）：

1. Windows 是目标平台，Server、Worker 与一体化部署都要完整支持，功能与 Linux
   一致，而不只是 Worker。
2. 遇到确实难以兼容的阻塞点，停下来与用户讨论评估，不要自行决定降级或放弃。
3. 提供 Windows 离线安装包；注册为系统服务是可选的。
4. 不二次发行 Python 与 Git 的安装包：安装时只检查它们是否已安装且版本符合
   要求，检查不通过则拒绝安装，并给出安装指引。
5. 服务包装程序（Windows Service Wrapper）可以随安装包提供，但只放在 Windows
   的发行包里，不进入 Linux 安装包与容器镜像。
6. 不支持 Windows ARM64，只支持 x86_64。
7. 不提供 Windows 容器镜像。
8. Windows 适配排在 P1 增强之前。
9. 第 6 节的其余取舍按其中的建议处理。

沿用的既有决定：

- 没有生产部署，任何改动都不需要向后兼容，也不需要迁移已有数据。
- Worker 协议保持 v1，只做兼容的增加。
- 不支持带口令的 SSH 私钥；经 SSH 传输 LFS 对象在 Linux 上也没有验证过。
- Linux 的离线安装包自带 Python 运行时与 git-lfs（`ADR-0024`）。Windows 的做法
  与此不同（上面第 4、5 条），需要新的 ADR 说明，而不是修改 `ADR-0024`。

## 3. 工作流程

用户对流程有明确要求，每个切片都照此执行：

1. **先文档后代码**：行为变更前先更新需求或设计，重要取舍记为 ADR。
2. **分支**：每个切片一个分支，命名 `windows/w<序号>-<名称>`，叠在上一个切片
   之上；合入 `main` 之前不改写 `main`。
3. **评审**：切片完成后运行 `/code-review`。修正以 `fixup!` 提交追加在分支
   末尾，下一轮只评审新增的范围；评审报告的问题先分清哪些已实际复现、哪些只是
   推测，再决定是否修改。
4. **压缩**：评审干净后 `git rebase --autosquash`，对比前后的树哈希，并检查
   每个中间提交都能通过测试（上次就在这一步发现过中间提交缺少导入）。
5. **测试**：SQLite 与 PostgreSQL 都要跑；测试名称或 PR 描述引用相关的
   `REQ-*` / `ADR-*`；所有 Markdown 通过 markdownlint。
6. **合入与推送**：合入 `main` 与推送都要先问用户。此前只批准过一次推送
   `main`，不代表以后的推送。
7. **环境改动**：对用户机器的持久改动（安装软件、修改系统设置）先征得同意。
   Node 命令行工具用固定版本的 `npx`，不做全局安装。
8. **与既有决定冲突的评审意见**：问用户，不要直接改。

常用命令（Linux 上的写法，Windows 上需要相应调整）：

```sh
uv sync
uv run pytest
uv run ruff check src tests && uv run ruff format --check src tests && uv run mypy
npx --yes markdownlint-cli2@0.24.2 "**/*.md"
```

PostgreSQL 测试通过环境变量 `TEST_DATABASE_URL` 指定实例，例如
`postgresql+psycopg://test:test@127.0.0.1:55432/postgres`。

## 4. 开始前要向用户确认的环境问题

- Windows 机器上已有哪些工具：Python（项目要求 3.15 及以上）、uv、Node.js、
  Git for Windows（是否含 git-lfs 与 OpenSSH）。缺少的由谁安装。
- PostgreSQL 测试实例怎么提供（本机安装、Docker Desktop，或远程实例）。
- Linux 上的回归测试怎么跑：改动 Git 执行层后必须确认 Linux 不回退，需要
  WSL、容器或另一台机器。
- 是否有干净的 Windows 虚拟机用于测试离线安装与服务注册，还是就在开发机上测。

## 5. 计划

| 切片 | 内容 | 说明 |
| --- | --- | --- |
| w0 摸底 | 在 Windows 上安装依赖并运行全部测试，记录失败与无法运行的项 | 不改代码；结果决定后面各切片的实际工作量 |
| w1 设计与 ADR | 设计文档补 Windows 的内容，新建 ADR 记录第 6 节的取舍；把第 2 节的交付决定写入 `REQ-NFR-01` | 不写代码；实测推翻第 6 节的建议时与用户讨论 |
| w2 Git 执行层 | 凭据传给 Git 的方式、SSH 命令行与空设备、私钥文件保护、临时文件 | `src/code_syncer/worker/git.py` |
| w3 取消与停止 | 取消时结束 Git 的全部子进程；控制台与服务的停止；一体化的停止顺序 | `worker/git.py`、`worker/agent.py`、`cli.py` |
| w4 Server 侧文件 | 执行日志的改名与删除、主密钥与配置的访问保护、路径处理 | `server/run_logs.py`、`server/config.py` |
| w5 测试可移植 | 集成测试对本机 `sshd`、POSIX 信号与 shell 的依赖改为可在 Windows 上运行，或写明跳过的理由 | `tests/integration/` 下的 `ssh_server.py`、`processes.py`、`git_server.py` |
| w6 安装包与服务 | Windows 离线安装包、依赖检查与安装指引、可选的服务注册、升级与拒绝降级、构建脚本 | 对应 Linux 的 `packaging/` |
| w7 验收 | 按[发布前环境测试清单](../acceptance/pre-release.md)测试，写验收记录，删除本文件 | — |

w2、w3、w4 互相独立，可以按 w0 的结果调整顺序；w5 与它们穿插进行，每修好
一块就让对应的测试在 Windows 上运行。上一个会话没有 Windows 环境，所以原计划
没有 w0；现在可以直接实测，应当先做。

## 6. 已确定的方案

用户已同意按下面的建议处理（2026-12-14）。它们都没有在 Windows 上实测过：
w1 把它们写入设计与 ADR；实测发现某一项行不通时，停下来与用户讨论，
不要自行改用别的方案。

- **离线安装 Python 依赖**：安装包内带齐 Windows x86_64 的 wheel，在目标机上
  用已安装的 Python 创建虚拟环境并离线安装。目标机的 Python 版本与 wheel
  不匹配时拒绝安装。
- **服务注册**：随 Windows 安装包提供服务包装程序，由它把 `code-syncer`
  注册为系统服务；注册是可选的。具体选哪个包装程序（如 WinSW）在 w1 比较
  后写入 ADR，要考虑许可证、是否仍在维护、是否依赖 .NET 运行时，以及它怎样
  通知进程停止。包装程序只进入 Windows 的发行包。
- **结束子进程**：Linux 上 Git 在独立的进程组中运行，取消时结束整个进程组。
  Windows 上用 Job Object 把 Git 及其子进程绑在一起整体结束，经 `ctypes`
  调用，不增加依赖。
- **停止信号**：Linux 上服务把 SIGTERM 当作 Ctrl+C 处理，Worker 结束执行中的
  运行并上报（技术设计第 9.3 节）。Windows 上控制台是 Ctrl+C / Ctrl+Break，
  服务由包装程序通知停止，两条路径的行为要与 Linux 一致。
- **文件保护**：Linux 靠权限位保护配置、主密钥、数据目录与 SSH 私钥。
  Windows 上权限位无效，由安装程序设置目录的访问控制列表；私钥文件的访问
  控制列表不对时 Windows 的 OpenSSH 会拒绝使用，由 Worker 在写入时设置。
- **支持的 Windows 版本**：Windows Server 2019 及以上、Windows 10 及以上，
  仅 x86_64。

尚未讨论、由 w1 提出建议的：安装程序的形式（倾向 PowerShell 脚本，对应
Linux 的 `install.sh`）。

## 7. 已知的不兼容点

来自阅读代码，位置供查找用，行号可能已经变化：

- `worker/git.py`：凭据经 `#!/bin/sh` 的 askpass 脚本（`ASKPASS_SCRIPT`）传给
  Git，脚本靠 `chmod(0o700)` 获得执行权限。Git for Windows 自带 `sh`，可能
  可以直接使用，需要实测；备选是 Git 的凭据助手机制。
- `worker/git.py` 的 `_ssh_command`：使用 `/dev/null`
  （`-F /dev/null`、`GlobalKnownHostsFile=/dev/null`）并用 `shlex.join` 按
  POSIX 规则转义；私钥以 `0o600` 创建。
- `worker/git.py` 的 `_kill_group` 与 `start_new_session=True`：Windows 上没有
  `os.killpg`，现在的退路是只结束 Git 本身，git-lfs、`git-remote-https`、ssh
  可能残留并占住输出管道，使取消或停止卡住。
- `worker/git.py` 的 `GitSession.run`：Git 被信号终止且正在取消时按中断处理
  （`returncode < 0`）；Windows 上的返回码没有这个含义。
- `cli.py`：服务注册了 `signal.SIGTERM` 的处理函数，一体化通过重写 uvicorn
  的 `handle_exit` 实现"先停内置 Worker、再停 Server"。
- `worker/executor.py`：`PUSH_COMMAND_BUDGET` 在 Windows 上为 30000 个字符，
  从未验证。
- `server/run_logs.py`：用 `os.replace` 与 `unlink` 处理日志的尾部文件；
  Windows 上文件被打开时不能改名或删除。
- `packaging/`：`build.sh`、`install.sh`、`smoke.sh` 与 systemd 单元只适用于
  Linux。
- 测试：`tests/integration/ssh_server.py` 启动本机 `sshd`，
  `tests/integration/test_shutdown.py` 与 `processes.py` 发送 POSIX 信号，
  部分单元测试用 shell 别名模拟 Git 的子进程。

## 8. 可能需要与用户讨论的阻塞点

- askpass 脚本在 Git for Windows 下是否可用。
- 经 SSH 传输 LFS 对象：Linux 上也没有验证过，Windows 上风险更高。
- 一体化的停止顺序在 Windows 服务下能否保持（内置 Worker 需要约 15 秒上报
  被中断的运行，服务控制管理器对停止有时限）。
- 集成测试所需的 `sshd` 在 Windows 上是否可用（Windows 自带 OpenSSH 服务端
  是可选功能，可能需要管理员权限）。

## 9. 相关文档

- `AGENTS.md`：项目规则。
- [产品需求](../requirements.md)：`REQ-NFR-01` 是部署与目标平台。
- [技术设计](../design.md)：第 8.7 节 Git 运行环境加固、第 8.9 节 SSH 传输、
  第 9.3 节领取与租约（含停止行为）、第 18 节交付与安装。
- `ADR-0022`（SSH 传输）、`ADR-0023`（LFS）、`ADR-0024`（离线安装包）。
- [发布前环境测试清单](../acceptance/pre-release.md)：Windows 与 systemd 下要
  验证的内容。
