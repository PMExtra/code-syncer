# ADR-0026 Windows 上的取消与停止

- 状态：提议（w3 实测后定稿）
- 日期：2026-12-14

## 背景

Linux 上 Git 在独立的进程组中运行，取消、超时与停止时结束整个进程组，
git-lfs、`git-remote-https`、ssh 一并结束（技术设计第 8.5、9.3 节）。服务把
SIGTERM 当作 Ctrl+C 处理；被别处的信号终止的 Git（返回码为负）在停止或取消期间
按中断处理；systemd 的 `KillMode=mixed` 保证停止服务时只有服务进程收到信号，
Git 由 Worker 自己结束。

Windows 上没有进程组信号与 `killpg`，现在的退路只结束 Git 本身，子进程残留并
占住输出管道，w0 实测取消要等约 30 秒才返回。Windows 的返回码没有"被信号终止"
的含义；控制台的 Ctrl+C 会送达同一控制台中的所有进程，包括 Git；SIGTERM 在
Windows 上不会被送达，`Popen.send_signal(SIGTERM)` 等于直接终止进程。

## 决策

- **Job Object**：Windows 上每个 Git 进程放入一个独立的 Job Object（经
  `ctypes` 调用 Win32 API，不增加依赖），设置 `KILL_ON_JOB_CLOSE`。取消、超时与
  停止时结束整个 Job，Git 启动的子进程一并结束；Worker 异常退出、句柄关闭时
  系统同样结束它们。结束 Job 时使用非零退出码（待验证）。
- **先挂起再放入 Job**：Git 以 `CREATE_SUSPENDED` 启动，放入 Job 后再恢复运行，
  避免在放入之前就已派生的子进程逃出 Job。标准库关闭了主线程句柄，不能用
  `ResumeThread`，因此经 `ctypes` 调用 `NtResumeProcess`。备选方案是经 `ctypes`
  直接调用 `CreateProcess`，以 `PROC_THREAD_ATTRIBUTE_JOB_LIST`（Windows 10
  起）在创建时就放入 Job。w3 实测后选定；两者都不可行时与用户讨论。
- **Git 不接收控制台事件**：Git 以 `CREATE_NO_WINDOW` 启动，使用自己的隐藏
  控制台，Worker 所在控制台的 Ctrl+C 与 Ctrl+Break 都只送达 Worker，由 Worker
  按第 9.3 节结束 Git。（`CREATE_NEW_PROCESS_GROUP` 只屏蔽 Ctrl+C，不屏蔽从
  键盘按下的 Ctrl+Break。）这对应 Linux 上的 `KillMode=mixed`。
- **"被中断"的判定**：Windows 上，Worker 因取消或停止而结束的 Git 一律按中断
  处理，不看返回码；因超时而结束的记为 `TIMEOUT`；取消或停止与超时同时成立时
  按取消或停止处理（与 Linux 相同）；取消或停止期间以非零返回码自行退出的 Git
  同样按中断处理（Windows 不区分"被终止"与"自行失败"）；以零退出的 Git 保留
  其结果（例如推送已完成的 ref）。
- **停止的入口**：
  - 控制台：`server`、`worker` 与 `all-in-one` 都把 Ctrl+C 与 Ctrl+Break
    （`SIGBREAK`，与 SIGTERM 同样处理）按停止处理，行为与 Linux 的 Ctrl+C、
    SIGTERM 相同（Worker 中断执行中的运行并上报，一体化先停内置 Worker
    再停 Server）。
  - 服务：服务包装程序以 Ctrl+C 通知服务进程停止（`ADR-0027`），之后的行为与
    控制台相同。包装程序等待服务进程退出的时限与 systemd 单元的
    `TimeoutStopSec` 相同：Worker 与一体化 90 秒，Server 30 秒。
- **系统关机**：Windows 关机时给服务的时间可能少于一体化上报所需的约 15 秒；
  来不及上报的运行由租约过期回收，与崩溃相同（第 9.3 节）。

## 放弃的方案

- **只结束 Git 本身**：子进程残留，占住管道使取消卡住，并可能继续访问远程。
- **`taskkill /T` 按进程树结束**：进程树依据父进程号，父进程已退出的子进程会
  漏掉，且需要再启动一个进程，取消时还要等待它。
- **把 Worker 自身放入 Job，子进程自动继承**：所有 Git 共享一个 Job，无法只
  结束一次运行的 Git。
- **向 Git 发送 Ctrl+Break**：要求 Git 及其子进程都正确处理，且与 Worker 共享
  控制台时会互相影响。
- **在 Windows 上沿用 `returncode < 0` 的判定**：Windows 上恒不成立，停止期间
  被结束的 Git 会被记为普通的 Git 失败。

## 影响

- `worker/git.py` 的进程启动与结束按平台分支；Windows 部分经 `ctypes` 调用
  `CreateJobObject`、`SetInformationJobObject`、`AssignProcessToJobObject`、
  `TerminateJobObject` 与 `NtResumeProcess`（或备选方案中的 `CreateProcess`
  与 `PROC_THREAD_ATTRIBUTE_JOB_LIST`，w3 选定）。
- 取消或停止期间自行失败的 Git 在 Windows 上记为中断而不是失败，比 Linux 略宽。
- 集成测试在 Windows 上用 `CTRL_BREAK_EVENT` 停止服务进程（服务进程以
  `CREATE_NEW_PROCESS_GROUP` 启动），代替 SIGTERM；同时验证 Git 收不到该事件。
- `cli.main` 需要为 `server`、`worker` 与 `all-in-one` 像处理 SIGTERM 一样
  注册 `SIGBREAK` 的处理函数（目前只处理 SIGTERM 与 Ctrl+C）。否则独立 Worker
  直接被结束，不上报被中断的运行（由租约过期回收）；`server`（以及一体化在停止
  期间再次收到信号时）由 uvicorn 停止后恢复原处理函数并再次触发该信号，进程以
  非零状态退出。一体化"先停内置 Worker 再停 Server"的顺序同样适用。
