# Windows 适配交接

- 日期：2026-12-14
- 读者：在 Windows 环境中接手适配工作的新会话。
- 状态：w0 至 w5 已完成；w6 已在宿主机上试装验证，服务与冒烟测试等待 Windows
  Sandbox（合入情况见第 1 节）。Windows 适配验收后删除本文件。

上一个会话在 macOS 上的容器里工作，它的会话记忆不会带到新环境，因此本文件
同时记录了用户确认过的决定与工作流程。动手之前先读完本文件与 `AGENTS.md`。

## 1. 当前状态

- M1–M3 已合入 `main` 并推送（`2763d1f`）。`ADR-0001` 至 `ADR-0024` 都已在
  `main` 上，结论不能修改，只能用新的 ADR 取代。
- w0 至 w3 作为一组合入 `main`（合入前在分支 `windows/w3-cancel-stop` 上），
  包括 `REQ-NFR-01`、设计第 8.10、18.4 节、`ADR-0025` 与 `ADR-0026`（已接受）以及 w2a、w2、w3 的代码。
  交付的 ADR（草稿编号 `ADR-0027`，状态"提议"）留在分支
  `windows/w6-delivery-adr` 上，w6 实测后定稿再合入，期间可以直接修改。
  评审已指出、留给 w6 修改的：默认的数据与缓存目录（而非安装目录）不含空白；
  `role` 文件及其访问控制；`install.ps1` 同样拒绝仍有主密钥的 `worker` 主机、
  与记录不符的角色参数和无效的角色记录。
- M3 结束时代码与测试只在 Linux 上运行过：SQLite 与 PostgreSQL 各 383 个测试
  通过，Web 界面测试 69 个通过。w0 在 Windows 上实测后，第 7 节中关于
  Windows 行为的判断已部分复现，未注明实测的仍只来自阅读代码。
- M3 的遗留问题见 [M3 验收记录](../acceptance/m3.md)末尾的
  "已知问题与后续事项"，用户要求先记录、以后处理。另记一项：
  `server/migrate.py` 以 `str(engine.url)` 把地址交给 Alembic，口令被显示为
  `***`；只影响 `migrations/env.py` 中没有传入连接时的分支，现有代码走不到。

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
10. TLS：首版不跟随宿主机的任何 Git 配置，由 code-syncer 自己管理；Windows 上
    固定 schannel 与 `schannelCheckRevoke=best-effort`（`ADR-0025`）。
11. 对宿主机的改动（安装软件、启用 Windows 功能、修改系统设置）由用户操作，
    会话只给出反馈与步骤；WSL 内部可以自行操作。安装与服务的测试用
    Windows Sandbox（用户已启用该功能）。
12. `docs/` 只放有长期价值的结论，阶段性的过程信息不入库。
13. w1 的 ADR 在 w2、w3 实测后再合入 `main`。
14. Windows 的缓存仓库用 reftable，Git for Windows 最低 2.48；Linux 不变
    （`ADR-0025`）。NTFS 上 files 格式的 ref 会因大小写冲突互相覆盖或使 Git
    崩溃，保留名与非法字符使整次拉取失败；不采用自动开启目录大小写敏感。
    Worker 启动检查在 Windows 上要求 ≥ 2.48（2.45 便携版实测：IP 地址访问
    配置了 CA 的服务器失败，见 `ADR-0025`；2.47.1 与 2.48.1 通过）。缓存检查与删除重建的规则见设计第 8.6、
    8.10 节；其中过渡期规则留给 w2 实测确定的细节：dubious ownership 在 Linux
    上删除失败怎么处理、属主问题在 `cache_root` 上时重建后是否仍然出现、启动时
    是否检查 git-lfs 组件。Linux 不加检测，设计中写明缓存目录要在
    原生 Linux 文件系统上。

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
| w2a 解除测试阻塞 | SQLite URL 交给 alembic 前转义 `%`；测试辅助以字节写 stdin | 用户决定先于 w1 做，使测试能在 Windows 上真正运行 |
| w1 设计与 ADR | 设计文档补 Windows 的内容，新建 ADR 记录第 6 节的取舍；把第 2 节的交付决定写入 `REQ-NFR-01` | 不写代码；实测推翻第 6 节的建议时与用户讨论 |
| w2 Git 执行层 | 凭据传给 Git 的方式、SSH 命令行与空设备、私钥文件保护、临时文件 | `src/code_syncer/worker/git.py` |
| w3 取消与停止 | 取消时结束 Git 的全部子进程；控制台与服务的停止；一体化的停止顺序 | `worker/git.py`、`worker/agent.py`、`cli.py` |
| w4 Server 侧文件 | 执行日志的改名与删除、主密钥与配置的访问保护、路径处理 | `server/run_logs.py`、`server/config.py` |
| w5 测试可移植 | 集成测试对本机 `sshd`、POSIX 信号与 shell 的依赖改为可在 Windows 上运行，或写明跳过的理由 | `tests/integration/` 下的 `ssh_server.py`、`processes.py`、`git_server.py` |
| w6 安装包与服务 | Windows 离线安装包、依赖检查与安装指引、可选的服务注册、升级与拒绝降级、构建脚本 | 对应 Linux 的 `packaging/` |
| w7 验收 | 按[发布前环境测试清单](../acceptance/pre-release.md)测试，写验收记录，删除本文件 | 删除前确认本文件中仍有价值的内容都已有归宿：产品决定在需求，方案与取舍在设计或 ADR，未解决的项与只来自阅读代码、未经实测的判断在验收记录的已知问题；清单中指向本文件的链接随之改写 |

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

w0 在 Windows 11（x86_64，Git for Windows 2.56.1）上实测，上面各项中涉及
取消、停止、信号与 `sshd` 的都已复现。另外发现了下面几项（均已复现）：

- `server/migrate.py`：SQLite 的 URL 含百分号编码的 Windows 路径
  （`C%3A%5C…`），交给 alembic 时触发 configparser 的插值错误，`migrate`
  直接失败。
- `worker/git.py` 的 `PASSTHROUGH_ENV` 不含 `SYSTEMROOT`：Git 无法建立任何
  网络连接，HTTP(S) 同步全部失败。
- `worker/git.py` 的 `_ssh_command` 拒绝含 `\` 的临时目录，Windows 上 SSH
  远程全部失败。
- TLS：`GIT_CONFIG_NOSYSTEM` 使 Git for Windows 安装时选择的后端失效，
  不指定后端时自定义 CA 报 "revocation status is unknown"。`sslBackend=openssl`
  可用；`sslBackend=schannel` 需加 `http.schannelUseSSLCAInfo=true` 才认
  `http.sslCAInfo`。不指定后端时，Git 对 schannel 的特殊处理（吊销检查默认
  `best-effort`、默认忽略 `sslCAInfo`）都不生效，所以吊销检查是严格的。
  用户决定首版不跟随宿主的任何 Git 配置，由 code-syncer 自己管理整套 TLS
  选项：Windows 上固定 `http.sslBackend=schannel` 与
  `http.schannelCheckRevoke=best-effort`，Git 服务器配置了 CA 时再加
  `http.schannelUseSSLCAInfo=true`；Linux 不变。w1 写入 ADR，并写明两项取舍：
  开启 `schannelUseSSLCAInfo` 后只信任给定的 CA，不再用 Windows 证书库；
  `best-effort` 在吊销服务器不可达时放行。schannel 的报错
  文本（`SEC_E_*` 等）要补进错误分类。
- 测试：`tests/integration/git_server.py` 以文本模式写 stdin，换行被转成
  `\r\n`，`update-ref --stdin` 失败。
- `worker/git.py` 以文本模式写 SSH 私钥，Windows 上换行变成 `\r\n`，Git
  自带的 `ssh-keygen -y` 报 "invalid format"。askpass、CA 与 known_hosts
  文件也是同样的写法，应统一写成 LF。
- 两个 ssh 的差异：`0o600` 创建的私钥，Git 自带的 ssh 能用；Windows 自带的
  OpenSSH 报 "Bad permissions"。w1 先确定用哪个 ssh，再定私钥的保护方式。
- `_ssh_command` 的检查也拒绝空格，Windows 用户名常含空格，临时目录随之
  不可用（读代码）。
- mypy 在 Windows 上报 `signal.SIGKILL`、`os.geteuid`、`resource.getrusage`
  不存在。

上面各项的处理状态（w2、w3 之后）：

- 已解决：askpass（实测可用，未改）；`_ssh_command` 的 `/dev/null`、转义、路径与
  私钥（w2）；`SYSTEMROOT`、TLS、缓存格式（w2）；结束 Git 的子进程（w3，Job
  Object，`worker/winjob.py`；POSIX 的函数改名为 `_kill_posix_group`）；
  Windows 上"被中断"的判定（w3）；`cli.py` 注册 `SIGBREAK`（w3）；Ctrl+C 与
  Ctrl+Break 不送达 Git（w3，`CREATE_NO_WINDOW`，实测确认）。
- w4、w5 已解决：`server/run_logs.py`（读写互斥、Windows 上的改名与删除重试）；
  测试中的 `sshd`（Windows 上改用 WSL 的 sshd，5 个 SSH 测试通过）。
- w6：Windows 安装包的构建（`build.sh`）、`install.ps1`（含访问控制列表）与沙盒
  冒烟测试（`smoke-windows.ps1`、`.wsb`）。在宿主机上以不提升权限的试装模式
  （`-InstallRoot`/`-DataRoot`，复制到 `E:\cs-test` 的 Python）实测：拒绝用户
  目录下的 Python、离线安装、启动器、配置与主密钥、重复安装、拒绝降级与角色
  冲突、访问控制列表、启动与 Ctrl+Break 停止。未实测：以管理员安装到默认目录、
  注册与停止服务、虚拟服务账户的访问（需要 Windows Sandbox，用户重启后可用，
  并需提供 Python 3.15 与 Git for Windows 的离线安装程序）。`build.sh` 已在 WSL
  中完整运行（装了 Node.js 20、npm 与 zstd，`ARCHS=x86_64`）：Linux 包中没有
  Windows 的文件，Windows zip 含 33 个 wheel（含 `tzdata`）与 Shawl，两次构建的
  zip 哈希相同；用这个 zip 在宿主机上试装、启动、打开 Web 界面并停止，均正常。
- 未处理：`PUSH_COMMAND_BUDGET`（相关测试在 Windows 上通过，w7 用长 ref 名
  再验证）。

Windows 上的测试基线（每个切片都与之对比）：

| 时点 | SQLite | PostgreSQL |
| --- | --- | --- |
| w0 | 110 通过、17 失败、256 错误 | 305 通过、73 失败、5 跳过 |
| w2a 之后 | 312 通过、67 失败、5 跳过 | 312 通过、67 失败、5 跳过 |
| w2 之后 | 385 通过、5 失败、5 跳过 | 385 通过、5 失败、5 跳过 |
| w3 之后 | 392 通过、5 跳过 | 392 通过、5 跳过 |
| w4 之后 | 400 通过、5 跳过 | 400 通过、5 跳过 |
| w5 之后 | 407 通过 | 407 通过 |

w0 的 SQLite 一行合计 383：SSH 测试在数据库夹具（alembic 的 `%` 问题）就已
报错，没有走到跳过。
w2a 新增一个回归测试，合计 384；w2 之后合计 395（Linux 上 393 通过，2 个只在
Windows 上运行的测试跳过）；w3 之后合计 397，Windows 上除 5 个 SSH 测试外全部
通过（Linux 上 4 个只在 Windows 上运行的测试跳过）。w2 之后的 5 个失败都属于 w3：取消时 Git 的子进程
（`test_cancel_stops_git_helpers`、`test_stopping_the_worker_ends_probes…`）、
SIGTERM（`test_shutdown` 两个）与测试中的 `kill -TERM $PPID` 别名。

w4 接受、未处理的边界情况：运行结束后迟到的日志追加，恰逢上一次收尾留下的
"已合并"标记仍被其他进程占用时，这段迟到的日志会被丢弃（原有代码中迟到的追加
同样不进入已收尾的日志）。往 gzip 末尾追加时中途失败（如磁盘写满）会损坏日志，
是原有行为。

w2 留下、需要另行实测的：

- Git for Windows 的下限：用户同意后已用 2.45.2、2.47.1、2.48.1 的便携版实测，
  定为 2.48（见第 2 节第 14 条）。
- dubious ownership：需要缓存目录属主与运行账户不同，在 w6 的沙盒中用服务
  账户实测。
- Windows 上的 SSH 只验证了命令行与私钥（两个 ssh-keygen 都能加载），没有端到端
  连接过 sshd（w5）。
- `WorkerAgent._run_forever` 中提交任务时按下 Ctrl+C，`_active` 可能被减两次
  （原有问题，评审发现）：w3 已改为每个名额只释放一次。仍接受的边界情况：
  Ctrl+C 恰好落在 `submit` 入队之后、返回之前，且收尾时再次按下 Ctrl+C，此时
  排队的任务不计数运行，可能在它结束前删除临时目录。

w0 用仓库外的临时补丁（向 Git 透传 `SYSTEMROOT`、加
`-c http.sslBackend=openssl`，以及上面两项测试侧的修正）诊断过：补丁之后只剩
9 个失败，都属于取消与停止、测试里的 POSIX shell 别名、非 UTF-8 文件名，以及
测试启动的子进程里仍在用的 schannel。跳过的 5 个是 SSH 测试（本机没有
`sshd`）。Linux 回归在 WSL（Debian）中运行，PostgreSQL 用 WSL 内 Docker 的
`postgres:18-alpine`，映射到 `127.0.0.1:55432`。

## 8. 可能需要与用户讨论的阻塞点

- askpass 脚本在 Git for Windows 下是否可用：w0 实测可用，PATH 中只有
  `Git\cmd` 时也可用，口令含 `% $ ' "` 无误。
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
