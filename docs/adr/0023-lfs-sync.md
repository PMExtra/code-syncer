# ADR-0023 LFS 对象同步

- 状态：已接受
- 日期：2026-12-14

## 背景

需求要求推送 ref 前，先把该 ref 新引入历史中的全部 LFS 对象上传到目标端，
上传失败只影响该 ref（`REQ-EXE-05`）。Worker 的缓存仓库是 bare 仓库，源 ref
保存在私有命名空间中，钩子被禁用（第 8.7 节），因此 `git push` 不会触发
`git lfs pre-push`，需要由 Worker 显式完成 LFS 对象的下载与上传。
`git-lfs` 的下载命令只接受 ref 或提交，不接受对象 ID；上传命令可以按对象 ID
上传。

## 决策

- **Worker 自行找出需要的对象**：每个目标仓库一次历史遍历
  （`git rev-list --objects --filter=combine:object:type=blob+blob:limit=1024`，
  范围为全部新 sha 减去目标端已有且在缓存中的对象），只列出可能是指针的小 blob，
  按 git-lfs 的规则解析。没有指针时完全不调用 `git-lfs`，不使用 LFS 的仓库只多
  一次这样的遍历。
- **下载沿用 git-lfs 的做法**：缓存中缺少对象时，先用 `git lfs fetch` 获取这些
  提交本身引用的对象，仍有缺少时再用 `--all` 获取它们全部历史中的对象。后者会
  扫描并可能下载目标端已有的对象，但只在前者不够时发生，下载的对象之后从缓存复用。
- **上传按对象 ID**：每个目标仓库用一次
  `git lfs push --object-id <目标地址> --stdin` 上传其需要的全部对象，批量接口
  跳过目标端已有的对象。
- **失败只归属到引入对象的 ref**：只在失败时确定哪些 ref 引入了失败的对象，
  用一次 `git log --raw` 找出新增这些 blob 的提交，再用一次
  `git for-each-ref --contains` 找出到达它们的 ref，不对每个 ref 遍历历史。
  git-lfs 按对象报告错误时只有引入这些对象的 ref 失败；整个目标失败（未启用 LFS、
  认证、网络）时，引入任何 LFS 对象的 ref 失败。失败项记为 `LFS_ERROR` 且不推送。
- **不读取仓库内的 LFS 配置**：git-lfs 会读取工作区或 `HEAD` 中的 `.lfsconfig`，
  其中的 `lfs.url` 可以把对象与凭据引向别处。缓存仓库没有工作区，`HEAD` 指向
  从不创建的分支，因此源仓库中的 `.lfsconfig` 不起作用。
- **测试范围**：HTTPS 上的 LFS 由测试内的最小 LFS 服务（批量接口与基本传输）
  覆盖；SSH 上的 LFS（`git-lfs-transfer` / `git-lfs-authenticate`）使用相同的
  SSH 命令，但没有自动测试，标记为未验证。
- **取消**：Git 进程在独立的进程组中运行，取消时结束整个进程组，长时间的 LFS
  传输也能及时停止。

## 放弃的方案

- **`git lfs push <目标地址> <ref>`**：以地址而非远程名推送时，git-lfs 无法排除
  目标端已有的历史，每次都要扫描并在批量接口中询问全部历史的对象；也无法区分
  哪个 ref 的对象上传失败。
- **对每个 ref 单独遍历历史**：ref 很多时（数千个 tag）耗时随 ref 数成倍增长，
  运行会超时且每次重试都重复。
- **按对象 ID 自行调用 LFS 批量接口下载**：需要自行实现认证（包括 SSH 上的
  `git-lfs-authenticate`）、重定向与传输适配，重复 git-lfs 的工作。
- **启用 `pre-push` 钩子**：与禁用钩子的加固要求冲突，且失败无法归属到 ref。

## 影响

- 使用 LFS 的仓库要求 Worker 主机安装 `git-lfs`；目标端未启用 LFS 时，引入
  LFS 对象的 ref 记为 `LFS_ERROR`，不引入的 ref 不受影响。
- 缓存仓库的 `lfs/objects` 会随同步增长，随缓存一起可删除重建。
- 排除集假定目标端已有其历史中的 LFS 对象，原本缺失的对象不会补传；源端永久缺少
  的对象会让引入它们的 ref 每次都失败。
- Worker 需要 `git` ≥ 2.32（`rev-list --filter=object:type`），启动时检查，
  不满足时拒绝启动。
- LFS 服务器在批量接口中返回的地址要求认证时，git-lfs 会提供该远程仓库的凭据；
  只有已持有凭据的 LFS 服务器能利用这一点，作为已知限制接受。
