# ADR-0025 Windows 上的 Git 运行环境

- 状态：已接受
- 日期：2026-12-14

## 背景

Windows 是目标平台（`REQ-NFR-01`）。Worker 调用 Git 的方式（技术设计第 8.7、
8.9 节）按 Linux 设计：只透传少量环境变量，`GIT_CONFIG_NOSYSTEM` 隔离宿主配置，
askpass 是 `#!/bin/sh` 脚本，SSH 命令行使用 `/dev/null` 并按 POSIX 规则转义，
私钥以 `0600` 写入系统临时目录。在 Windows 11 与 Git for Windows 2.56 上实测：

- 环境变量中没有 `SYSTEMROOT` 时，Git 无法建立任何网络连接。
- 设置 `GIT_CONFIG_NOSYSTEM` 后，Git for Windows 安装时选择的 TLS 后端失效；
  不指定后端时，对自定义 CA 的吊销检查是严格的，自签 CA 报 "revocation status
  is unknown"。显式指定 `http.sslBackend=schannel` 时，`http.sslCAInfo` 默认被
  忽略，需要 `http.schannelUseSSLCAInfo=true`。
- askpass 的 sh 脚本可以使用（Git for Windows 自带 `sh`，`PATH` 中只有
  `Git\cmd` 时也可以），口令含 `% $ ' "` 时无误。
- 文本模式写出的私钥换行为 `\r\n`，ssh 报 "invalid format"。
- `0600` 创建的私钥，Git 自带的 ssh 可以使用；Windows 自带的 OpenSSH 按访问
  控制列表判断，报 "Bad permissions"。
- 系统临时目录含 `\`，常含空格，ssh 的路径展开与切分规则使 SSH 运行一律失败。
- 缓存仓库的 ref 按文件保存（files 后端），而 NTFS 默认不区分大小写：本地写入
  `refs/heads/Main` 会不报错地覆盖 `refs/heads/main`；拉取同时含这两个 ref 的
  源仓库时 Git 崩溃。ref 名含 Windows 保留名（`con`、`aux`）或 NTFS 不允许的
  字符（`"`、`|`、`<`）时整次拉取失败，一个 ref 都拿不到。这些在 Linux 上都是
  合法的 ref 名。

## 决策

- **TLS 由 code-syncer 自己管理**：不读取宿主机的任何 Git 配置（保持
  `GIT_CONFIG_NOSYSTEM` 与空的全局配置）。Windows 上每次调用都设置
  `http.sslBackend=schannel` 与 `http.schannelCheckRevoke=best-effort`；Git
  服务器配置了 CA 时再设置 `http.schannelUseSSLCAInfo=true` 与 `http.sslCAInfo`。
  Linux 不变（OpenSSL，系统 CA 或服务器配置的 CA）。
- **环境变量白名单**：Windows 上在现有白名单之外透传 `SYSTEMROOT`、`WINDIR`、
  `COMSPEC` 与 `PATHEXT`；`TEMP`、`TMP` 与 `TMPDIR` 指向本次运行的临时目录，
  `HOME` 与 `USERPROFILE` 指向运行内的隔离主目录，不透传 `APPDATA`、
  `LOCALAPPDATA` 等用户目录（全部测试在这样的环境中通过，含 LFS）。
- **askpass 沿用 sh 脚本**：不改用凭据助手。脚本与 Linux 相同，由 Git for
  Windows 自带的 `sh` 执行。
- **只用 Git for Windows 自带的 ssh**：`GIT_SSH_COMMAND` 使用 Git 安装目录下
  `usr\bin\ssh.exe` 的绝对路径（安装目录由 `git --exec-path` 推出，路径通常
  含空格，与其他参数一样按 shell 规则转义），不使用 Windows 自带的 OpenSSH，也不依赖
  `PATH` 中先找到哪一个。`-F /dev/null` 与 `GlobalKnownHostsFile=/dev/null`
  保持不变（Git 自带的 ssh 理解 `/dev/null`）。
- **写给 Git 与 ssh 的文件一律以 LF 写出**：私钥、`known_hosts`、CA 文件与
  askpass 脚本都以字节写出，不经文本模式的换行转换。
- **运行临时目录由 Worker 管理**：Windows 上不使用系统临时目录，而在 Worker
  自己的目录下创建（独立 Worker 在缓存目录下，一体化在数据目录下），路径以
  `/` 分隔传给 ssh。路径仍不能含空白、`%`、`$` 与引号，否则 SSH 运行以
  `INTERNAL_ERROR` 失败并说明原因；安装程序的默认目录满足这一要求。
- **私钥文件的访问控制**：Windows 上写出私钥时，把访问控制列表设为只允许
  Worker 的运行账户读写，不继承上级目录的权限，作为保护手段；Git 自带的 ssh
  不依赖它判断能否使用私钥。
- **错误分类**：schannel 的报错（`SEC_E_*`、`CRYPT_E_*` 及其说明文字）按
  实际出现的报错补入 `TLS_ERROR` 等模式（`ADR-0018`）。报错可能是系统语言的
  文字，只按错误码匹配。
- **缓存仓库使用 reftable**：Windows 上以 `--ref-format=reftable` 创建缓存
  仓库，ref 不再一个一个存为文件，大小写、保留名与非法字符都不经过文件系统
  （实测三类情况都能正确拉取）。打开缓存时的检查在 Windows 上同时读出格式，
  格式不是 `reftable` 时删除重建（缓存本来可以随时重建）；删除失败时间隔 1 秒
  再试，共尝试 5 次，仍失败则该次运行以 `INTERNAL_ERROR` 失败。检查在取消、
  停止或超时期间被结束或以非零退出时，按中断与 `TIMEOUT` 处理并保留缓存；其他非零退出暂按缓存
  损坏处理；其中 dubious ownership 与"不是仓库"如何区分，在 w6 以服务账户实测
  后决定（需要另一个账户，见"影响"）。
  Linux 不变，仍用 files 后端。
- **最低版本**：Git for Windows ≥ 2.48，并须包含 git-lfs（安装时的默认组件）。
  reftable 自 2.45 起可用，`best-effort` 自 2.27 起可用；但 2.45 实测时，配置了
  CA 的 Git 服务器以 IP 地址访问会失败（schannel 报 "CertGetNameString() failed
  to match connection hostname"，cURL 8.11 修复，Git for Windows 2.47.1 起
  携带）。2.47.1 与 2.48.1 的便携版实测通过，版本检查只比较主次版本，因此取
  2.48。Worker 启动时的版本检查在 Windows 上同样要求 ≥ 2.48，并确认
  `usr\bin\ssh.exe` 与运行 askpass 所需的 `sh` 存在（MinGit 等精简发行版没有
  它们）。Linux 的 git 仍为 ≥ 2.32。

## 放弃的方案

- **跟随宿主机 Git 的 TLS 设置**（安装时选择的后端，或系统与全局配置中与 TLS
  相关的一组键）：满足"宿主 git 能访问的，code-syncer 也能访问"，但要处理
  按地址区分的设置、服务账户的全局配置与交互账户不同、宿主关闭证书校验等
  边缘情况，与第 8.7 节"不读取宿主配置"的加固冲突。首版不做。
- **固定 OpenSSL**：与 Linux 实现相同、报错一致，w0 已验证可用；但只信任随
  Git 安装的 CA 包，不信任经组策略下发到 Windows 证书库的企业根证书与 TLS
  检查代理，企业内网中宿主 git 能访问的远程要逐个登记 CA，违背上面的原则。
  Worker 访问平台 API 用的 Python `ssl` 在 Windows 上读取系统证书库，固定
  OpenSSL 还会出现"API 检测通过、Git 同步证书错误"的分裂。
- **不指定后端**：行为随 Git for Windows 的版本与编译方式变化，且吊销检查严格，
  离线的内部区域无法访问吊销列表。
- **`schannelCheckRevoke=false`**：完全不检查吊销；`best-effort` 在吊销服务器
  可达时仍会检查。
- **凭据助手代替 askpass**：需要额外的程序或配置，askpass 已实测可用。
- **开启目录的大小写敏感**（NTFS 的按目录属性）：只解决大小写冲突，不解决
  保留名与非法字符；可能依赖 WSL 相关的系统组件，只对之后新建的子目录生效，
  且需要 Worker 自动修改文件系统属性。
- **Linux 也统一为 reftable**：原生 Linux 文件系统没有这些问题（Worker 不检测
  挂载的 NTFS、CIFS 等非原生文件系统，与之前相同），而 git ≥ 2.45
  超出了多数受支持发行版自带的版本（RHEL / Rocky 8 与 9 早期版本、Debian 12、
  Ubuntu 22.04 与 24.04），与 `ADR-0024`"git 由主机的软件源提供"的前提冲突。
- **Windows 自带的 OpenSSH**：要求私钥的访问控制列表精确无误，Worker 运行账户
  不同（交互账户、服务虚拟账户）时容易出错；Git 自带的 ssh 随 Git 安装，版本与
  Git 一起更新。

## 影响

- schannel 开启 `schannelUseSSLCAInfo` 后只信任 Git 服务器配置的 CA，不再
  使用 Windows 证书库；配置 CA 的服务器 MUST 提供完整的信任链。
- `best-effort` 在吊销服务器不可达时放行，比严格检查弱；与 Linux（OpenSSL
  后端不检查吊销）相比更严格。
- Windows Server 2019 与 Windows 10 的 schannel 不支持 TLS 1.3，只接受
  TLS 1.3 的服务器在这些系统上无法访问。
- 没有接入 Windows Update 的主机不会按需下载根证书，个别公共 CA 可能不被
  信任；为该服务器配置 CA 可以解决。
- 数据目录或缓存目录的路径含空白等字符时，SSH 运行失败；HTTPS 不受影响。
- 缓存目录的属主与 Worker 的运行账户不同时，Git 可能报 "dubious ownership"
  而使缓存检查失败；系统与全局配置已被隔离，能否经 `-c safe.directory` 处理
  在 w6 以服务账户实测。在此之前它按缓存损坏处理：缓存被删除后完整重新获取，或因无权
  删除而每次运行都以 `INTERNAL_ERROR` 失败。
- Windows 与 Linux 的缓存仓库格式不同；git-lfs 在 reftable 仓库中工作正常
  （LFS 集成测试在 Windows 上通过）。
- Worker 启动时在 Windows 上还检查 `git lfs version`：git-lfs 是 Git for
  Windows 安装程序中的可选组件。
