# Code Syncer 技术设计

本文档描述 Code Syncer 如何实现 [产品需求](./requirements.md)。
文中 `REQ-*` 指向需求条目，`ADR-*` 指向 [架构决策记录](./adr/README.md)。

## 1. 设计原则

1. **Server 不连接任何 Git 服务器。** 所有对 Git 服务器的网络访问（fetch、push、
   ls-remote、平台 API）都由 Worker 执行。Server 只与浏览器、Worker、
   主动推送 Webhook 的 Git 服务器以及通知渠道通信。
2. **Worker 只发起出站连接。** Worker 主动向 Server 领取工作，不监听端口。
3. **正确性不依赖本地缓存。** Worker 的本地仓库只是加速用的缓存，可以随时删除。
4. **每个 ref 独立成败。** 计划、推送、审计都以 "目标仓库 + 目标 ref" 为最小单元。
5. **团队隔离在数据访问层强制执行**，而不是靠接口层逐个判断。
6. **策略在保存与执行时双重校验。** 访问级别与流向策略收紧后，已保存的配置
   不能绕过新策略。
7. **按规模设计。** 单仓库数千 ref、平台上千作业是常态（`REQ-NFR-03`）。
   对 ref 的处理要批量进行，避免每个 ref 一个 Git 子进程或一次数据库往返；
   列表接口一律分页。见第 16.3 节。

## 2. 部署拓扑

（`ADR-0002`）

### 2.1 标准拓扑

中继机部署在安全要求更高的内部区域，通过第二网卡或防火墙出站白名单访问外部区域
的 Git 服务。Server 与数据库同样位于内部区域。

```mermaid
flowchart LR
  subgraph INT["内部区域（高安全）"]
    direction TB
    user["研发人员 / 管理员<br/>浏览器"]
    igl["内部 GitLab"]
    igit["内部标准 Git 服务<br/>HTTPS / SSH"]
    subgraph CP["控制面主机"]
      srv["Code Syncer Server<br/>Web · API · 调度 · 通知"]
      db[("数据库<br/>SQLite / PostgreSQL")]
    end
    subgraph RELAY["中继机"]
      wk["Code Syncer Worker<br/>本地缓存仓库"]
    end
  end

  fw{{"防火墙 / 第二网卡<br/>仅放行中继机出站<br/>到指定 Git 主机 443 / 22"}}

  subgraph EXT["外部区域"]
    direction TB
    egl["外部 GitLab"]
    egit["外部标准 Git 服务"]
  end

  user -->|"HTTPS"| srv
  srv --- db
  wk -->|"领取工作 / 心跳 / 上报<br/>HTTPS 出站"| srv
  igl -.->|"Webhook（可选）"| srv
  wk -->|"fetch / push"| igl
  wk -->|"fetch / push"| igit
  wk -->|"fetch / push / API"| fw
  fw --> egl
  fw --> egit
```

### 2.2 一体化拓扑

小规模部署时，Server、数据库、Worker 都运行在中继机上（`REQ-NFR-01`）。
Worker 仍然通过同一套 Worker 协议访问本机 Server，部署形态不改变执行语义。

```mermaid
flowchart LR
  subgraph INT["内部区域（高安全）"]
    direction TB
    user["浏览器"]
    igl["内部 GitLab / Git 服务"]
    subgraph RELAY["中继机（一体化部署）"]
      srv["Server"]
      wk["Worker"]
      db[("SQLite")]
      wk -->|"localhost"| srv
      srv --- db
    end
  end
  fw{{"防火墙 / 第二网卡"}}
  subgraph EXT["外部区域"]
    egl["外部 GitLab / Git 服务"]
  end
  user -->|"HTTPS"| srv
  igl -.->|"Webhook（可选）"| srv
  wk -->|"fetch / push"| igl
  wk -->|"fetch / push"| fw
  fw --> egl
```

### 2.3 多个外部区域

当存在多个外部区域且分别由不同中继机打通时，用网络区域（Zone）表达可达性。
每个 Worker 声明自己能访问的区域，运行只会分配给覆盖其全部远程仓库所在区域的 Worker
（`REQ-EXE-04`）。代码能否在两个区域之间流动，由流向策略单独决定（第 5.3 节），
与 Worker 的可达性无关。

```mermaid
flowchart LR
  subgraph INT["内部区域 · zone: internal"]
    srv["Server"]
    igl["内部 GitLab"]
    w1["Worker A<br/>zones: internal, ext-a"]
    w2["Worker B<br/>zones: internal, ext-b"]
  end
  subgraph EA["外部区域 · zone: ext-a"]
    ga["公网 GitLab"]
  end
  subgraph EB["外部区域 · zone: ext-b"]
    gb["合作方 Git 服务"]
  end
  w1 --> srv
  w2 --> srv
  w1 --> igl
  w2 --> igl
  w1 --> ga
  w2 --> gb
```

### 2.4 网络连接矩阵

| 发起方 | 接收方 | 协议 | 是否必需 | 说明 |
| --- | --- | --- | --- | --- |
| 浏览器 | Server | HTTPS | 必需 | Web 界面与 API |
| Worker | Server | HTTPS | 必需 | 领取工作、心跳、上报结果 |
| Worker | 内部 Git 服务 | HTTPS / SSH（HTTP 见 `ADR-0013`） | 必需 | fetch / push / 平台 API |
| Worker | 外部 Git 服务 | HTTPS / SSH | 必需 | 经第二网卡或出站白名单 |
| 内部 GitLab | Server | HTTPS | 可选 | Webhook 触发 |
| 外部 GitLab | Server | HTTPS | 不支持（默认） | 外部区域不入站；外部源依赖轮询 |
| Server | 通知渠道（HTTP 类） | HTTPS | 可选 | 遵循 `HTTP_PROXY` / `HTTPS_PROXY` / `NO_PROXY` |
| Server | SMTP 服务器 | SMTP | 可选（P1） | 直连，不使用代理；建议指向内部邮件中继 |
| Server | 任何 Git 服务 | — | 禁止 | 由设计原则 1 保证 |

外部 Git 服务的变化由 Worker 轮询发现（`REQ-TRG-02`）。如果确需外部 Webhook，
需要在边界单独暴露 Webhook 路径的反向代理，这不属于默认部署范围。

## 3. 系统组成

```mermaid
flowchart TB
  subgraph Server
    api["REST API<br/>（含 Worker 协议、Webhook 接收）"]
    web["静态 Web 界面（Vue）"]
    sched["后台调度循环<br/>轮询到期 · 租约回收 · 重试 · 轮转 · 通知 · 清理"]
    svc["领域服务<br/>团队隔离 · 策略 · 作业 · 运行队列 · 审计"]
    vault["凭据加解密"]
    logs[("运行日志文件")]
  end
  subgraph Worker
    loop["领取循环"]
    exec["同步执行器<br/>git / git-lfs CLI"]
    probe["轮询探测器"]
    ctask["凭据任务执行器<br/>检测 · 轮转"]
    cache[("本地缓存仓库")]
  end
  core["core 包（无 IO）<br/>规则匹配 · 计划计算 · 策略求值 · Provider 抽象 · 协议模型"]
  db[("数据库")]
  api --> svc
  sched --> svc
  svc --> db
  svc --> vault
  svc --> logs
  loop --> api
  loop --> exec
  loop --> probe
  loop --> ctask
  exec --> cache
  svc -.-> core
  exec -.-> core
```

- `core`：纯逻辑，由 Server 与 Worker 共享，是单元测试的重点。
- 只有 Server 访问数据库；Worker 不持有数据库连接，也不持有主密钥
  （`ADR-0007`、`ADR-0008`）。

## 4. 领域模型

```mermaid
erDiagram
  TEAM ||--o{ TEAM_MEMBER : has
  USER ||--o{ TEAM_MEMBER : joins
  ZONE ||--o{ GIT_SERVER : contains
  ZONE ||--o{ ZONE_FLOW_POLICY : "source / target"
  GIT_SERVER ||--o{ GIT_SERVER_TEAM_ACCESS : "access for"
  TEAM ||--o{ GIT_SERVER_TEAM_ACCESS : ""
  TEAM ||--o{ CREDENTIAL : owns
  GIT_SERVER ||--o{ CREDENTIAL : "authenticates to"
  TEAM ||--o{ SYNC_JOB : owns
  SYNC_JOB ||--|{ JOB_REMOTE : has
  GIT_SERVER ||--o{ JOB_REMOTE : hosts
  CREDENTIAL ||--o{ JOB_REMOTE : uses
  SYNC_JOB ||--o{ SYNC_RULE : has
  SYNC_JOB ||--|{ JOB_CONFIG_REVISION : versions
  SYNC_JOB ||--o| WEBHOOK : has
  SYNC_JOB ||--o{ RUN : executes
  JOB_CONFIG_REVISION ||--o{ RUN : "used by"
  RUN ||--|{ RUN_TRIGGER : "merged from"
  RUN ||--o{ REF_RESULT : produces
  WORKER ||--o{ RUN : claims
  TEAM ||--o{ NOTIFY_CHANNEL : owns
  TEAM ||--o{ AUDIT_LOG : records
```

除关联表与审计类记录（`Run`、`RunTrigger`、`RefResult`、`JobConfigRevision`、
`AuditLog`）外，所有实体都带有 `deleted_at`，实现软删除（`REQ-AUD-06`）。

### 4.1 平台级实体

| 实体 | 关键字段 | 说明 |
| --- | --- | --- |
| `User` | `username`, `display_name`, `email`, `auth_source`, `password_hash`, `must_change_password`, `is_platform_admin`, `status` | 全局用户 |
| `Team` | `slug`, `name`, `status`, `max_jobs?`, `max_concurrent_runs?` | 隔离边界；配额为 P1，空值表示不限 |
| `TeamMember` | `team_id`, `user_id`, `role` | `role ∈ owner / maintainer / operator / viewer` |
| `Zone` | `name`, `description` | 网络区域 |
| `ZoneFlowPolicy` | `source_zone_id`, `target_zone_id`, `policy` | `policy ∈ allow / deny`（P1 增加 `approval`） |
| `GitServer` | `name`, `provider`, `http_url`, `ssh_url`, `zone_id`, `ca_bundle`, `ssh_known_hosts`, `default_access` | `provider ∈ gitlab / generic` |
| `GitServerTeamAccess` | `git_server_id`, `team_id`, `access` | 覆盖默认访问级别 |
| `Worker` | `name`, `zones[]`, `all_zones`, `builtin`, `max_concurrency`, `status`, `token_hash`, `tls_verify`, `last_seen_at`, `version`, `protocol_version` | `status ∈ active / paused / disabled` |

访问级别 `access ∈ hidden / visible / read / write`（`REQ-SRV-04`）。

### 4.2 团队级实体

| 实体 | 关键字段 | 说明 |
| --- | --- | --- |
| `Credential` | `team_id`, `git_server_id`, `name`, `kind`, `username`, `secret_ciphertext`, `key_version`, `secret_version`, `ssh_public_key?`, `api_enabled`, `status`, `last_checked_at`, `last_error`, `expires_at` | `kind ∈ token / basic / ssh_key`；`status ∈ valid / invalid / unknown`；`ssh_public_key` 只用于 `ssh_key`（第 8.9 节） |
| （续）到期与轮转 | `expires_at?`, `expiry_reminder_enabled`, `reminder_days`, `rotation_enabled`, `rotation_threshold_days`, `rotation_period_days`, `rotation_state`, `last_rotated_at`, `next_rotation_at?` | 见第 11 节 |
| `SyncJob` | `team_id`, `name`, `version`, `mode`, `mirror_namespaces[]`, `enabled`, `poll_interval`, `reconcile_interval`, `timeout`, `source_fingerprint`, `next_probe_at`, `probe_lease_*`, `probe_credential_version`, `last_probe_*`, `next_reconcile_at`, `health`, `retry_attempt`, `current_revision_id` | `mode ∈ mirror / mapping`；`health ∈ healthy / failing` |
| `JobRemote` | `job_id`, `role`, `name`, `git_server_id`, `repo_path`, `credential_id`, `enabled` | `role ∈ source / target` |
| `SyncRule` | `job_id`, `position`, `source_pattern`, `target_pattern`, `excludes[]`, `non_ff`, `prune`, `target_remote_ids[]` | 仅映射模式使用；`id` 在编辑中保持不变 |
| `JobConfigRevision` | `job_id`, `number`, `content_hash`, `snapshot`, `created_by`, `created_at` | 不可变；见第 14.1 节 |
| `Webhook` | `job_id`, `provider`, `public_id`, `secret_hash`, `enabled`, `last_delivery_at`, `last_delivery_result` | `public_id` 为随机不可猜测值；见第 9.6 节 |
| `Run` | `job_id`, `team_id`, `config_revision_id`, `dry_run`, `status`, `scope`, `worker_id`, `lease_token`, `lease_expires_at`, `not_before`, `preferred_worker_id`, `credential_versions`, `started_at`, `finished_at`, `error_code`, `error_message`, `has_changes`, `log_path`, `log_size`, `log_truncated` | 见第 9 节 |
| `RunTrigger` | `run_id`, `type`, `actor_user_id`, `refs[]`, `detail`, `created_at` | `type ∈ manual / poll / webhook / reconcile / retry / config` |
| `RefResult` | `run_id`, `target_remote_id`, `rule_key`, `source_ref`, `source_sha`, `target_ref`, `old_sha`, `new_sha`, `action`, `status`, `reason_code`, `message`, `scanned_at` | 历史记录，每次运行每个 ref 一行，含 `noop`；见第 8.4、14.3 节 |
| `RefState` | `job_id`, `target_remote_id`, `target_ref`, `rule_key`, `source_ref`, `source_sha`, `target_sha`, `action`, `status`, `reason_code`, `scanned_at`, `last_run_id`, `changed_at` | 每个目标 ref 的最新状态，`(target_remote_id, target_ref)` 唯一；`status` 比 Ref 结果多一个 `invalid`；见第 14.4 节 |
| `NotifyChannel` | `team_id?`, `name`, `kind`, `config_ciphertext`, `key_version`, `enabled`, `last_delivery_at`, `last_delivery_result`, `deleted_at` | `kind ∈ webhook / wecom / dingtalk / feishu`；`team_id` 为空为平台渠道（`ADR-0021`） |
| `NotifySubscription` | `channel_id`, `job_id?`, `events[]` | `job_id` 为空表示全团队 |
| `NotifyState` | `subject_type`, `subject_id`, `event`, `fingerprint`, `last_sent_at`, `suppressed_count` | 故障类事件的静默状态，见第 13.2 节 |
| `NotifyOutbox` | `channel_id`, `event`, `payload`, `status`, `attempts`, `next_attempt_at`, `created_at`, `sent_at`, `last_error` | `status ∈ pending / sent / dropped`；见第 13.4 节 |
| `PlatformSetting` | `key`, `value`, `updated_at` | 平台级设置，例如通知地址白名单（`ADR-0021`） |
| `AuditLog` | `team_id?`, `actor_user_id?`, `action`, `object_type`, `object_id`, `before`, `after`, `created_at` | `team_id` 为空表示平台级操作 |

### 4.3 关键约束

- 作业 MUST 有且仅有一个启用的源仓库（`source`），至少一个目标仓库（`target`）。
- 远程仓库的 `credential.team_id` MUST 等于作业的 `team_id`，
  `credential.git_server_id` MUST 等于远程仓库的 `git_server_id`。
- 远程仓库与凭据所用 Git 服务器的有效访问级别 MUST 满足第 5.3 节的要求。
- 凭据的传输由类型决定（第 8.9 节，`ADR-0022`）：`ssh_key` 要求服务器登记了
  SSH 地址，其他类型要求 HTTP(S) 地址；仍有未删除的凭据使用时，服务器不能
  去掉对应的地址（`422`）。
- 仓库路径由 `/` 分隔的非空段组成，不含 `.`、`..` 段，不含空白、控制字符与
  `%`、`?`、`#`、`\`：Git 会对 `ssh://` 地址做百分号解码，HTTP 服务器也可能
  解码，这些字符会让同一路径有多种写法或越出服务器地址的路径前缀。因此名称含
  空格、需百分号编码的仓库不能配置。以 `~` 开头的路径（如 Bitbucket 个人仓库）
  允许：仅在 SSH 路径前缀为空时由服务器解释，不会越出前缀。
- 同一作业中 `(git_server_id, repo_path)` MUST 唯一，从而保证源不会是目标
  （`REQ-JOB-02`）。
- 每个作业最多一个 `queued` 状态的普通运行、一个 `running` 状态的运行，
  由数据库部分唯一索引保证。试运行单独计数，最多一个排队中。
- 唯一性约束只作用于 `deleted_at IS NULL` 的记录，因此已删除实体的名称可以复用。
- 删除约束：被启用中作业引用的凭据、仍有凭据或远程仓库的 Git 服务器、
  仍有 Git 服务器或 Worker 的网络区域，都 MUST NOT 被删除（`422`）。
  这里只计未删除的引用方：已删除团队的凭据、已删除作业的远程仓库不阻止删除。
  删除作业时取消其排队中的运行，执行中的运行照常完成。
- 删除团队时停用其全部作业并取消排队中的运行，执行中的运行照常完成；
  成员关系保留，但已删除的团队不再出现在成员的团队列表中。作业保存与团队删除
  互斥；即使有运行在删除提交前已经入队，已删除团队的运行也不会被领取。
- 删除用户时同时删除其登录会话与团队成员关系。用户不能删除自己；
  删除、停用或取消平台管理员身份都 MUST NOT 让系统失去最后一名启用状态的
  平台管理员（`422`）。停用用户或重置其密码同样使其全部会话失效。
  删除用户可能让团队失去所有者，平台管理员可以随后为团队指定新的所有者。
- 删除 Worker 时吊销其 Token；它正在执行的运行在租约到期后按第 9.3 节回收。
  内置 Worker 不能删除（`422`）。
- 变更历史（`REQ-AUD-03`）是 `RefResult` 中
  `status = success 且 action ∈ create / update / force_update / delete`
  的记录视图，不单独建表。

## 5. 团队与权限

（`ADR-0003`、`ADR-0010`）

### 5.1 权限矩阵

| 操作 | 平台管理员 | 所有者 | 维护者 | 操作员 | 观察者 |
| --- | --- | --- | --- | --- | --- |
| 管理团队、用户、Zone、流向策略、Git 服务器与访问级别、Worker | ✅ | — | — | — | — |
| 管理团队成员 | ✅ | ✅ | — | — | — |
| 查看团队成员 | — | ✅ | ✅ | ✅ | ✅ |
| 管理凭据（只写） | — | ✅ | ✅ | — | — |
| 管理作业、规则、Webhook、通知 | — | ✅ | ✅ | — | — |
| 手动触发、取消运行 | — | ✅ | ✅ | ✅ | — |
| 查看作业、运行、变更历史、配置版本 | 状态元数据 | ✅ | ✅ | ✅ | ✅ |
| 查看操作审计 | 全部 | 本团队 | 本团队 | 本团队 | — |

平台管理员如需修改团队配置，需要以成员身份加入该团队（`REQ-TEAM-02`）。

- **成员管理**：所有者只能从已有的平台用户中添加成员（按用户名），不能创建用户；
  可以授予包括所有者在内的任何角色。所有者的操作不能让团队失去最后一名所有者
  （降级或移除最后一名所有者返回 `422`）；平台管理员不受此限制，以便修复无人
  管理的团队。
- **运行状态元数据**：平台管理员通过 `/admin/runs` 查看全部团队的运行，内容为
  团队、作业名、状态、错误码与错误摘要、起止时间与 Worker；不包含 Ref 结果、
  执行日志与作业配置。需要这些信息时，以成员身份加入团队后查看。

### 5.2 隔离实现

- 所有团队级仓储函数都 MUST 接收 `TeamContext`（团队 ID + 当前用户角色），
  查询时自动带上 `team_id` 过滤与 `deleted_at IS NULL` 过滤；
  不提供不带团队上下文的查询入口。
- 团队级 URL 统一为 `/api/v1/teams/{team}/...`。访问不属于自己的团队或其资源，
  统一返回 `404`。
- 跨团队引用（例如作业引用其他团队的凭据）在保存时校验，并返回 `422`。
- 每个团队级接口都 MUST 有越权访问的自动化测试。测试按团队路由表枚举
  `/api/v1/teams/{team}/...` 下的全部接口：没有登记越权与角色测试的新接口会让
  测试失败。

### 5.3 访问级别与流向策略

（`REQ-SRV-04`、`REQ-ZONE-01`、`ADR-0010`、`ADR-0019`）

有效访问级别：存在 `GitServerTeamAccess(server, team)` 时取其值，
否则取 `GitServer.default_access`。

| 访问级别 | 团队可见 | 可创建凭据 | 可作源端 | 可作目标端 |
| --- | --- | --- | --- | --- |
| `hidden` | — | — | — | — |
| `visible` | 可见但不可用 | — | — | — |
| `read` | ✅ | ✅ | ✅ | — |
| `write` | ✅ | ✅ | ✅ | ✅ |

流向判定：源区域与目标区域相同且未配置策略时为 `allow`；跨区域且未配置时为
`deny`；否则取 `ZoneFlowPolicy.policy`。

作业中每个启用的远程仓库与每一对"源仓库 → 目标仓库"必须满足：

```text
access(team, source.server) ∈ {read, write}
AND access(team, target.server) = write
AND flow(source.server.zone, target.server.zone) = allow
```

凭据所属服务器与远程仓库的服务器相同，因此上式同时约束了凭据所在的服务器。
停用的远程仓库不参与判定。

- 团队可见的服务器列表（`/teams/{team}/git-servers`）不含 `hidden` 的服务器，
  每项带本团队的有效访问级别。
- 创建凭据要求服务器访问级别至少为 `read`；对 `hidden` 的服务器返回与服务器
  不存在相同的 `422`。访问级别降到 `read` 以下后，已有凭据仍然列出，标记为
  不可用（`usable = false`），可以删除。
- 平台管理员通过 `/admin/git-servers/{id}/team-access` 为团队设置或移除覆盖值，
  通过 `/admin/zone-flow-policies` 设置或移除区域对的策略；M2 只接受
  `allow` / `deny`。区域被删除时，引用它的流向策略一并删除。

两个判定函数都放在 `core` 中，并在两个时点执行：

1. **保存作业时**：不满足则返回 `422`，指明是哪一对远程仓库、哪一条不满足。
2. **领取运行时**：Server 对运行所用的配置版本重新求值。不满足的运行直接结束为
   `failed`，错误码 `POLICY_DENIED`（不可重试），不会下发给 Worker。

流向审批（`REQ-ZONE-02`，P1）在此基础上增加 `approval` 取值：受约束的作业在
配置变更后生成待审批版本，`current_revision_id` 只在审批通过后前移。

## 6. Git Provider 抽象

（`ADR-0004`）

Provider 分为两层：

- **Git 传输层**：所有平台共用，负责构造远端地址、注入认证、TLS/SSH 校验参数。
  只依赖标准 Git 协议。
- **平台能力层**：可选能力，由具体平台实现；调用方先查询能力再使用。

```python
class Capability(StrEnum):
    WEBHOOK = "webhook"                # 解析与校验 Webhook
    TOKEN_INSPECT = "token_inspect"    # Token 有效性、到期时间、权限范围
    TOKEN_ROTATE = "token_rotate"      # Token 自助轮转
    REPO_DISCOVERY = "repo_discovery"  # 列出 Group 下的仓库
    REPO_CREATE = "repo_create"


class Provider(Protocol):
    kind: ClassVar[str]                      # "gitlab" / "generic" / ...
    capabilities: ClassVar[frozenset[Capability]]

    # Git 传输层：在 Worker 上调用
    def remote_spec(self, server: ServerSpec, repo_path: str,
                    credential: CredentialSpec) -> RemoteSpec: ...


class WebhookCapable(Protocol):
    # 在 Server 上调用，不需要访问外部网络
    def verify(self, headers: Mapping[str, str], body: bytes,
               secret_hash: str) -> bool: ...
    def parse(self, headers: Mapping[str, str],
              body: bytes) -> list[RefEvent]: ...


class PlatformApi(Protocol):
    # 在 Worker 上调用（需要访问 Git 服务器）
    def inspect_token(self, ctx: ApiContext) -> TokenInfo: ...
    def rotate_token(self, ctx: ApiContext,
                     expires_at: date) -> RotatedToken: ...
    def list_repositories(self, ctx: ApiContext,
                          group: str) -> list[RepoInfo]: ...
    def create_repository(self, ctx: ApiContext, path: str) -> RepoInfo: ...
```

| Provider | P0 能力 | 后续 |
| --- | --- | --- |
| `generic` | 仅 Git 传输；"测试连接"使用 `ls-remote` | — |
| `gitlab` | Git 传输、`WEBHOOK`、`TOKEN_INSPECT` | `TOKEN_ROTATE`、`REPO_DISCOVERY`、`REPO_CREATE`（P1） |
| `github` / `gitea` | — | P2，按同一接口实现 |

新增平台只需实现 Provider 并注册，不修改同步引擎。同步引擎本身只依赖 Git 传输层。

## 7. 同步规则语义

（`ADR-0005`）

### 7.1 模式匹配

- `source_pattern` 与 `target_pattern` 都是完整 ref 名（以 `refs/` 开头），
  最多包含一个 `*`。
- `*` 可以匹配任意字符，包括 `/`（与 Git refspec 一致）。
- 两侧必须同时包含或同时不包含 `*`。目标 ref 由源 ref 中 `*` 匹配到的部分
  代入目标模式得到。
- `excludes` 是源侧模式列表，命中任意一个即排除。
- 生成的目标 ref MUST 通过 `git check-ref-format` 校验。

### 7.2 规则求值

1. 按 `position` 依次求值规则；同一源 ref 可以被多条规则命中（例如同时映射到两个
   命名空间）。
2. 每条规则对其适用的每个目标仓库生成 `(target_remote, target_ref) → source_ref`
   映射，并记录产出它的规则 `rule_key`。
3. 同一 `(target_remote, target_ref)` 被多个不同源 ref 命中时，这些项全部
   标记为 `REF_COLLISION` 失败（`REQ-RULE-02`）。
4. 保存规则时对字面量规则做静态冲突检查；含通配符的冲突在执行时判定。

`rule_key` 在映射模式下为 `SyncRule.id`；在镜像模式下为 `mirror:<命名空间>`。

### 7.3 删除传播

对开启 `prune` 的规则 R 与其适用的目标仓库 E，目标端 ref `t` 被删除，当且仅当：

1. `t` 落在 R 的目标模式范围内；
2. 本次计划中，E 上没有任何规则（不限于 R）产出 `t`；
3. 把 `t` 反向代入 R 得到的源 ref 名，不被 R 的 `excludes` 命中。

删除项同样记录 `rule_key = R` 与反推出的源 ref 名，供审计与重试使用。

### 7.4 镜像模式

镜像模式等价于对 `mirror_namespaces` 中每个命名空间 `N` 生成一条隐式规则：

```text
source_pattern = N*   target_pattern = N*   non_ff = force   prune = true
```

默认 `mirror_namespaces = [refs/heads/, refs/tags/]`。每个命名空间 MUST 形如
`refs/<名称>/`（可以有多级，不含空段与 `*`；不能是 `refs/` 本身，否则会包含
下文所说的内部 ref）；命名空间不能重复，也不能互相包含
（例如同时配置 `refs/heads/` 与 `refs/heads/release/`），否则保存时返回 `422`。
镜像模式**不使用** `git push --mirror`。这样不会推送 GitLab 的
`refs/merge-requests/*`、`refs/keep-around/*` 等只读或内部 ref，并保留逐 ref 审计。

## 8. 同步执行

### 8.1 运行流程

```mermaid
sequenceDiagram
  autonumber
  participant W as Worker
  participant S as Server
  participant Src as 源仓库
  participant Tgt as 目标仓库
  W->>S: claim
  S->>S: 对配置版本重新求值策略
  S-->>W: 运行规格（配置版本、远程仓库、规则、范围、本次凭据、租约）
  W->>Src: ls-remote
  W->>Tgt: ls-remote（每个目标）
  W->>W: 计算同步计划
  W->>Src: fetch 计划所需的源 ref
  W->>W: 判定快进 / 非快进，应用策略
  W->>Src: 获取缺少的 LFS 对象
  W->>Tgt: 上传 LFS 对象，push（带租约校验）
  W->>S: 上报 Ref 结果与日志
  S->>S: 写审计、更新作业健康状态、产生通知事件
```

执行期间，Worker 定期续租（第 9.3 节）。

### 8.2 计划计算

1. 读取源端 ref 列表，并按运行范围（全量或指定 ref）过滤。
2. 按第 7.2 节生成期望映射：`(目标仓库, 目标 ref) → (源 sha, rule_key)`。
3. 按第 7.3 节生成删除项。在指定 ref 范围内运行时，只对反推源 ref 名
   落在范围内的目标 ref 生成删除项。
4. 将期望值与目标端当前值比较，相等的记为 `noop`。
5. 试运行（`dry_run`）在此结束，并以 `planned` 状态上报全部计划项。

### 8.3 快进判定

- 将需要的源 ref fetch 到本地缓存的私有命名空间 `refs/code-syncer/source/*`。
  缓存中已指向列表所示 sha 的 ref 不再 fetch，全部相同时跳过 fetch：没有变化的
  运行因此不随 ref 数量做无用的协商。
  fetch 之前先删除该命名空间中源端已不存在的 ref，避免缓存无限增长，
  也避免旧 ref 与新 ref 的目录/文件冲突（如 `release` 与 `release/1.0`）。
- 源 ref 在读取列表之后、fetch 之前被删除时，重新读取源端列表并继续，
  不让一个消失的 ref 使整个运行失败；连续多次仍如此时，以可重试的错误结束。
- 目标旧 sha 不在本地对象库中时，它一定不属于源端历史，直接判定为非快进，
  无需 fetch 目标端。全部旧 sha 用一次 `git cat-file --batch-check` 检查。
- 否则使用 `git merge-base --is-ancestor <old> <new>` 判定；同一对
  `(旧 sha, 新 sha)` 在多个目标仓库上只判定一次。
- 对于 `refs/tags/*`，已存在 tag 指向变化一律视为非快进。
- 非快进项按规则的 `non_ff` 处理：`reject` 判为失败，`skip` 判为跳过，
  `force` 记为 `force_update`。

### 8.4 推送

- 每个目标仓库执行一次 `git push --porcelain`（ref 过多时分批），
  **不使用** `--atomic`，以保证逐 ref 独立成败（`REQ-EXE-01`）。
- 每个更新或删除的 ref 都带 `--force-with-lease=<ref>:<计划时观察到的旧值>`，
  创建时期望值为空。目标端在计划后被改动时，推送被拒绝，
  记为可重试的 `TARGET_CHANGED`（`REQ-EXE-02`）。
- 解析 porcelain 输出，得到每个 ref 的结果。
- ref 名不是合法 UTF-8 时，以转义形式（`\xNN`）记录，不 fetch 也不推送，
  该 ref 单独记为 `INVALID_REF_NAME`，不影响其他 ref（`REQ-EXE-01`）。

`RefResult` 枚举：

| 字段 | 取值 |
| --- | --- |
| `action` | `create` / `update` / `force_update` / `delete` / `noop` / `skip` |
| `status` | `success` / `failed` / `skipped` / `planned`（仅试运行） |

运行结果：存在失败项为 `partial`（全部失败或运行级错误为 `failed`），否则为
`succeeded`；`skipped` 项不影响结果。`has_changes` 表示是否有成功的
`create` / `update` / `force_update` / `delete` 项，用于数据保留（第 14.3 节）。

### 8.5 LFS

（`REQ-EXE-05`、`ADR-0023`）

- 试运行不处理 LFS。其余运行在快进判定之后、推送之前处理 LFS。
- **找出需要的对象**：对每个目标仓库，取该目标端 ref 列表中已在缓存中的对象作为
  排除集，对该目标全部待推送的非删除项的新 sha 执行一次
  `git rev-list --objects --filter=combine:object:type=blob+blob:limit=1024`
  （经标准输入给出新 sha 与 `^排除集`），只列出可能是指针的小 blob，再分批用
  `git cat-file --batch` 读取，按 git-lfs 的规则（`lfs/pointer.go`）解析指针：
  `version`、`oid sha256:<64 位十六进制>`、`size` 依次出现，其间可有
  `ext-N-名称` 行，忽略首尾空白与空行。`size 0` 的指针不算需要的对象：git-lfs
  视空对象为总是存在，既不下载也不保存。不使用 LFS 的仓库因此每个目标只多一次
  只输出小 blob 的历史遍历，没有任何指针时不调用 `git-lfs`。
- 排除集假定目标端已有其历史中的 LFS 对象；目标端历史中原本缺失的对象不会补传。
- **下载**：缓存的 `lfs/objects` 中缺少对象时，先用
  `git lfs fetch <源地址> <新 sha…>` 获取这些提交本身引用的对象（通常已足够），
  仍有缺少时再加 `--all` 获取它们全部历史中的对象（按命令行长度分批）。下载失败
  只记日志；之后仍缺少的对象使引入它们的项记为 `LFS_ERROR`，消息给出缺少的对象数、
  示例对象 ID 与 git-lfs 的错误输出。源端永久缺少的对象会让这些 ref 每次都失败，
  直到源端补上对象。
- **上传**：每个目标仓库执行一次
  `git lfs push --object-id <目标地址> --stdin`，上传该目标需要的全部对象（不含
  源端缺少的对象），批量接口跳过目标端已有的对象。失败时：
  - git-lfs 按对象报告了错误（`[oid] 消息`，从完整的错误输出中读取）时，
    重新上传其余对象；成功则只有引入被拒对象的项记为 `LFS_ERROR`；
  - 否则（未启用 LFS、认证失败、网络错误等）视为整个目标失败，引入任何 LFS 对象
    的项记为 `LFS_ERROR`。
  失败项不推送，其余项照常推送。
- **找出引入对象的 ref**：只在失败时进行，不对每个 ref 遍历历史。一次
  `git log --raw -m --root`（同样以新 sha 与 `^排除集` 为范围，输出写入临时文件
  逐行读取）找出新增这些 blob 的提交，再用 `git for-each-ref --contains=<提交>…` 找出能到达它们的 ref
  （按第 16 节的命令行长度上限分批）；
  指向非提交对象的 tag 单独检查。
- **运行环境**：git-lfs 作为 `git lfs` 调用，使用与 Git 相同的隔离环境、`-c`
  选项与认证：HTTPS 凭据经 `git credential` 由 `GIT_ASKPASS` 提供，证书使用
  `http.sslCAInfo`；SSH 使用第 8.9 节的 `GIT_SSH_COMMAND`
  （`git-lfs-transfer` / `git-lfs-authenticate`，未经自动测试），并关闭
  `lfs.ssh.automultiplex`，不留下常驻的 ssh 主连接。批量接口返回的下载与上传地址
  （如对象存储）按 git-lfs 的默认行为访问；这些地址要求认证时，git-lfs 会经
  `GIT_ASKPASS` 取得该远程仓库的凭据，因此 LFS 服务器能把凭据引向它指定的地址。
  只有该服务器本身能这样做，而它已持有这些凭据，作为已知限制接受。
- **取消**：Git 进程在独立的进程组中运行（Windows 上为 Job Object，第 8.10 节），
  取消或超时时结束整个进程组，包括 git-lfs、`git-remote-https` 与 ssh 等子进程。
- **不读取仓库内配置**：缓存仓库没有工作区，`HEAD` 指向从不创建的
  `refs/heads/*` 分支，源仓库中的 `.lfsconfig` 不会被读取。
- LFS 对象保存在缓存仓库的 `lfs/objects` 中，随缓存一起可删除重建。

### 8.6 本地缓存

- 每个 Worker 在 `<cache_root>/<job_id>.git` 维护 bare 缓存仓库。Windows 上
  缓存仓库使用 reftable 格式（第 8.10 节），Linux 上使用默认的 files 格式。
- files 格式要求缓存目录在原生的 Linux 文件系统上：挂载的 NTFS、CIFS 或开启
  casefold 的目录不区分大小写，或不接受部分合法的 ref 名，会使 ref 互相覆盖或
  拉取失败。Worker 不检测这一点。
- 第 9 节的亲和调度会让作业优先回到上次执行的 Worker，以复用缓存。
- 打开缓存时检查它是否为 bare 仓库（`git rev-parse --is-bare-repository`），
  Windows 上同时检查格式（第 8.10 节）。检查正常退出而输出不符时按缓存损坏
  删除并重建。检查在取消、停止或超时期间被结束或以非零退出时，按第 9.3 节的
  中断与 `TIMEOUT` 规则处理，保留缓存。其他非零退出暂按缓存损坏处理（例如被
  别处的信号终止的检查，M3 遗留问题）。
- 缓存由其他账户创建时（如管理员先在控制台运行，之后改为服务账户运行），Git
  会以 dubious ownership 拒绝，退出码与"不是仓库"相同。Worker 在自己选定的目录
  中运行 Git 时，经 `-c safe.directory=<该目录>` 信任它：只有 Worker 写缓存目录，
  而命令行属于 Git 认可的受保护配置。否则两种运行方式交替时，缓存每次都被当作
  损坏而重建、重新拉取（Windows 上已以虚拟服务账户实测）。
  前提是缓存目录只有运行 Worker 的账户与管理员可写：安装包如此设置（Linux
  `0750`、Windows 的访问控制列表），自行指定 `cache_dir` 时 MUST 同样满足；
  否则其他用户预先放入的仓库配置会以 Worker 的身份执行命令。Worker 不检查这一点。

### 8.7 Git 运行环境加固

每次 Git 调用都使用隔离的环境：

- `HOME` 指向临时目录，设置 `GIT_CONFIG_NOSYSTEM=1`、`GIT_TERMINAL_PROMPT=0`，
  不读取宿主机上的凭据助手与全局配置。
- `protocol.allow=never`，只对 `https` 与 `ssh` 设为 `always`；
  访问以 `http://` 登记的远程仓库时额外允许 `http`（`ADR-0013`），
  并在执行日志中记录明文传输警告；
  禁止 `file`、`ext` 等协议。
- `core.hooksPath` 指向空目录；`fetch.fsckObjects=true`，防止畸形对象进入内部区域。
- HTTPS 认证通过 `GIT_ASKPASS` 提供，token 不出现在 URL、命令行参数或日志中。
- SSH 认证使用临时私钥文件（权限 `0600`），配合
  `StrictHostKeyChecking=yes` 与 Git 服务器配置的 `known_hosts`；
  运行结束后删除私钥文件（第 8.9 节）。
- HTTPS 使用 Git 服务器配置的 CA 证书，始终开启证书校验。
- 设置低速检测（`http.lowSpeedLimit` / `http.lowSpeedTime`）、
  SSH `ConnectTimeout` 与 `ServerAliveInterval`，并由 Worker 强制执行运行总超时。
- 代理相关环境变量保持进程默认行为，暂不做特殊处理（见第 16.2 节）。
  它们只用于访问 Git 服务器：Worker 连接本机上的 Server 时不使用代理。
- Windows 上的差异（TLS 后端、环境变量、临时目录、ssh）见第 8.10 节。

### 8.8 错误码

| 错误码 | 含义 | 可重试 |
| --- | --- | --- |
| `AUTH_FAILED` | 凭据无效（HTTP 401、认证失败、SSH 密钥被拒） | 否 |
| `ACCESS_DENIED` | 请求被拒绝（HTTP 403），凭据本身未必无效 | 否 |
| `REPO_NOT_FOUND` | 仓库不存在或不可见 | 否 |
| `HOST_KEY_MISMATCH` / `TLS_ERROR` | 主机身份校验失败 | 否 |
| `NETWORK_ERROR` | 连接失败、中断 | 是 |
| `TIMEOUT` | 超时或低速中断 | 是 |
| `NON_FAST_FORWARD` | 非快进且策略为 `reject` | 否 |
| `TARGET_CHANGED` | 租约校验失败，目标端被并发修改 | 是 |
| `PUSH_REJECTED` | 被目标端保护分支或 hook 拒绝 | 否 |
| `LFS_ERROR` | LFS 对象获取或上传失败 | 是 |
| `REF_COLLISION` / `INVALID_REF_NAME` | 规则映射错误，或 ref 名无法处理 | 否 |
| `POLICY_DENIED` | 访问级别或流向策略不允许 | 否 |
| `LEASE_EXPIRED` | Worker 失联导致租约过期 | 是 |
| `CANCELED` | 用户取消 | 否 |
| `INTERNAL_ERROR` | 平台内部错误 | 否 |
| `UNKNOWN_ERROR` | 未能识别的 Git 错误 | 一次，见下 |

Git 报错按错误信息归类，只识别少量确定的报错（每个模式有名称，`ADR-0018`）：

- 归类前去掉报错中回显的远程地址与引号内容，仓库名或主机名中的字样
  （如 `openssl`、`timeout`）不参与判断。
- Git 服务器明确给出的答复（认证失败、仓库不存在、主机密钥不符）优先于随后的
  连接中断。
- 其余一律记为 `UNKNOWN_ERROR`，不做猜测：猜错的代价是把有效凭据标记为失效，
  或对持久故障反复重试。未知错误在本轮故障尚未自动重试过时重试一次
  （与其他错误共用作业的重试计数），报错原文保留在运行记录中。
- 命中的模式名称写入执行日志。新的模式 SHOULD 依据实际出现过的报错添加。

`ACCESS_DENIED` 不改变凭据状态：权限不足、仓库已归档、来源地址被封禁等情况
都会返回 403，无法据此断定凭据无效。

运行出现 `AUTH_FAILED` 时，将对应凭据标记为 `invalid` 并产生凭据失效事件
（`REQ-SRV-03`）；凭据处于轮转流程中时除外（第 11.3 节）。

凭据的密钥或用户名每次修改，`Credential.secret_version` 加一。领取运行与探测时，
Server 记下下发的每个凭据的版本（`Run.credential_versions`、
`SyncJob.probe_credential_version`）；收到 `AUTH_FAILED` 时，只有凭据当前版本
仍等于下发时的版本才标记 `invalid`。否则用户在运行期间刚换上的新密钥，会被
用旧密钥执行的运行覆盖为失效。版本记录在 Server 上而不由 Worker 回传，
旧版 Worker 也不需要改动。

### 8.9 SSH 传输

（`REQ-SRV-01`、`REQ-SRV-03`、`ADR-0022`）

- **选择传输**：`ssh_key` 凭据经 SSH 访问，仓库地址为服务器的 SSH 地址加 `/`
  加仓库路径；其他凭据经 HTTP(S)。运行、轮询探测与测试连接都按此构造地址。
- **SSH 地址**：`ssh://[用户@]主机[:端口][/路径前缀]`，不含查询、片段、空白与
  `%`；保存时去掉末尾的 `/`，空字符串视为没有 SSH 地址。scp 风格地址返回 `422`
  并提示改写。登录用户名依次取凭据的用户名、地址中的用户名、`git`，只能含字母、
  数字与 `._-@+`，以字母、数字、`.` 或 `_` 开头（`422`），Worker 用 `ssh -l`
  作为单独参数指定。
- **主机密钥**：登记或修改 SSH 地址时必须同时具备 `ssh_known_hosts`（`422`）。
  每个非空、非注释行是以下之一：
  - `类型 base64 [注释]`：该服务器主机与端口的密钥，Worker 写出时补上
    `主机` 或 `[主机]:端口`；
  - 完整的 `known_hosts` 行：`主机列表 类型 base64 [注释]`，主机列表可以是
    散列形式，但必须匹配该服务器的 `主机` 或 `[主机]:端口`（例如端口不是 22 时，
    `ssh-keyscan 主机` 的输出不匹配），否则 ssh 不会使用它。

  不接受 `@cert-authority` 与 `@revoked` 标记行。保存时校验类型与 base64 能解析为
  该类型的公钥，返回每个密钥的 SHA-256 指纹（管理接口的 `ssh_host_keys`）。
  去掉 SSH 地址时一并清空主机密钥；没有 SSH 地址时不能单独设置主机密钥（`422`）。
- **私钥**：保存 `ssh_key` 凭据时先把换行统一为 `\n`（ssh 不接受 CRLF），再解析私钥：OpenSSH 或 PEM 格式的 Ed25519、
  ECDSA、RSA（至少 2048 位）。带口令的私钥返回 `422`（`SSH_KEY_ENCRYPTED`），
  其他无法解析的返回 `422`（`SSH_KEY_INVALID`）。Server 算出 OpenSSH 格式的公钥
  存入 `ssh_public_key`，凭据接口返回公钥与指纹；私钥与其他凭据一样加密保存、
  不再返回。
- **Worker 执行**：每次运行在临时目录写出私钥（`0600`，内容规范为以换行结尾）
  与 `known_hosts`，设置
  `GIT_SSH_COMMAND="ssh -F /dev/null -i 私钥 -l 用户 -o IdentitiesOnly=yes
  -o IdentityAgent=none -o BatchMode=yes -o PasswordAuthentication=no
  -o KbdInteractiveAuthentication=no -o StrictHostKeyChecking=yes
  -o UserKnownHostsFile=文件 -o GlobalKnownHostsFile=/dev/null
  -o ConnectTimeout=30 -o ServerAliveInterval=15 -o ServerAliveCountMax=4"`，
  路径按 shell 规则转义。ssh 会展开 `-i` 与 `UserKnownHostsFile` 中的 `%` 与 `$`，
  并对后者做空白切分与引号、反斜杠处理，因此临时目录路径含空白、`%`、`$`、
  引号或 `\` 时运行以
  `INTERNAL_ERROR` 失败并说明原因。私钥文本加入日志脱敏列表。运行结束删除
  临时目录。
- **错误分类**（第 8.8 节）：`Host key verification failed` 与主机密钥变更警告为
  `HOST_KEY_MISMATCH`；`Permission denied (publickey` 为 `AUTH_FAILED`；
  无法解析主机名、连接被拒、网络不可达为 `NETWORK_ERROR`；连接超时为 `TIMEOUT`。
- **平台 API**：`ssh_key` 凭据不能开启 API 集成（`422`），测试连接只执行
  `ls-remote`（第 11.1 节），因此测试时必须给出 `repo_path`。

### 8.10 Windows 上的 Git 运行

（`REQ-NFR-01`、`ADR-0025`、`ADR-0026`）

- **TLS**：不读取宿主机的 Git 配置（同第 8.7 节）。每次调用设置
  `http.sslBackend=schannel` 与 `http.schannelCheckRevoke=best-effort`，信任
  Windows 证书库；Git 服务器配置了 CA 时再设置 `http.schannelUseSSLCAInfo=true`
  与 `http.sslCAInfo`，此时只信任该 CA。
- **环境变量**：在第 8.7 节的白名单之外透传 `SYSTEMROOT`（没有它 Git 无法联网）、
  `WINDIR`、`COMSPEC`、`PATHEXT`；`TEMP`、`TMP`、`TMPDIR` 指向运行的临时目录，
  `HOME`、`USERPROFILE` 指向运行内的隔离主目录。
- **askpass**：与 Linux 相同的 sh 脚本，由 Git for Windows 自带的 `sh` 执行。
- **缓存仓库**：以 `--ref-format=reftable` 创建。打开缓存时的检查为
  `git rev-parse --is-bare-repository --show-ref-format`，期望输出 `true` 与
  `reftable`，格式为 `files` 时同样删除重建；Linux 的 git 下限（2.32）没有
  `--show-ref-format`，只检查前者（第 8.6 节）。删除失败时间隔 1 秒再试，共尝试
  5 次（杀毒软件等可能暂时占用文件），仍失败则该次运行以 `INTERNAL_ERROR` 失败
  并说明原因。NTFS 默认不区分大小写，files 格式下 `main` 与 `Main` 会互相覆盖
  或使 Git 崩溃，保留名（`con`）与 NTFS 不允许的字符（`"`、`|`）使整次拉取
  失败。系统与全局配置已被隔离，`safe.directory` 经 `-c` 设置（第 8.6 节）。
- **启动检查**：Worker 启动时要求 Git for Windows ≥ 2.48（reftable 需要 2.45；
  schannel 对配置了 CA、以 IP 地址访问的服务器校验证书需要 2.47.1 起携带的
  cURL 8.11，均已用便携版实测），并确认 Git 安装目录下有 `usr\bin\ssh.exe`
  与 `usr\bin\sh.exe`、`git lfs version` 可用（git-lfs 是安装程序的可选组件），
  否则拒绝启动并说明原因（MinGit 等精简发行版没有它们）。
- **ssh**：`GIT_SSH_COMMAND` 使用 Git 安装目录下 `usr\bin\ssh.exe` 的绝对路径
  （由 `git --exec-path` 推出安装目录），与其他参数一样按 shell 规则转义（路径
  通常含空格），不使用 Windows 自带的 OpenSSH；第 8.9 节的选项不变。
- **文件**：私钥、`known_hosts`、CA 与 askpass 脚本以字节写出，换行为 `\n`。
  私钥的访问控制列表只允许 Worker 的运行账户读写，不继承上级目录；设置失败时
  删除私钥，该次运行以 `INTERNAL_ERROR` 失败。
- **临时目录**：在 Worker 自己的目录下（独立 Worker 在缓存目录，一体化在数据
  目录）的 `tmp` 中，每个 Worker 进程一个子目录。同名的锁文件先于子目录创建，
  在进程运行期间保持打开。Worker 启动时删除锁文件已能删除（进程已不在）或
  没有锁文件的子目录，即崩溃或被结束后留下的、含私钥的运行目录，删除失败时
  记录警告，并删除没有子目录的过期锁文件。Worker 停止时（含 Ctrl+C）在所有
  运行结束后先删除子目录、再删除锁文件。路径以 `/` 分隔传给
  ssh；第 8.9 节对空白、`%`、`$`、引号的限制不变，`\` 不再出现。
- **结束 Git**：Git 以 `CREATE_SUSPENDED` 与 `CREATE_NO_WINDOW` 启动，放入设置了
  `KILL_ON_JOB_CLOSE` 的 Job Object 后经 `NtResumeProcess` 恢复运行；取消、超时
  与停止时以退出码 1 结束整个 Job，Git 启动的 git-lfs、`git-remote-https`、ssh
  一并结束。Git 有自己的隐藏控制台，Worker 所在控制台的 Ctrl+C 与 Ctrl+Break
  不送达 Git（均已实测）。
- **中断的判定**：Worker 因取消或停止而结束的 Git 一律按中断处理，不看返回码；
  因超时而结束的记为 `TIMEOUT`；取消或停止与超时同时成立时按取消或停止处理
  （与 Linux 相同）；取消或停止期间以非零返回码自行退出的 Git 同样按中断处理；
  以零退出的 Git 保留其结果（第 9.3 节）。
- **停止信号**：`server`、`worker` 与 `all-in-one` 都把 Ctrl+Break（`SIGBREAK`）
  按 SIGTERM 处理，即与 Ctrl+C 相同（第 18.4 节）：`cli.main` 为三者都注册
  `SIGBREAK` 的处理函数。否则独立 Worker 直接被结束，不上报被中断的运行
  （由租约过期回收）；`server`（以及一体化在停止期间再次收到信号时）由 uvicorn
  停止后恢复原处理函数并再次触发该信号，进程以非零状态退出。
- **错误分类**：schannel 的报错（`SEC_E_*`、`CRYPT_E_*`）按错误码补入
  `TLS_ERROR` 等模式，说明文字可能是系统语言，不参与匹配（第 8.8 节）。

## 9. 调度与队列

（`ADR-0006`）

### 9.1 运行状态机

```mermaid
stateDiagram-v2
  [*] --> queued: 触发
  queued --> queued: 新触发合并
  queued --> running: Worker 领取
  queued --> failed: 策略拦截
  queued --> canceled: 取消
  running --> succeeded
  running --> partial
  running --> failed: 含租约过期
  running --> canceled: 取消（含取消后租约过期）
  succeeded --> [*]
  partial --> [*]
  failed --> [*]
  canceled --> [*]
```

每个 `Run` 只代表一次执行。重试不会让旧运行回到排队状态，而是以 `retry`
触发来源新建或合并一个排队运行。

### 9.2 触发合并

收到触发时（手动、Webhook、轮询发现变化、校准、重试、配置变更）：

1. 作业已停用：手动触发返回 `409`；其他触发只记录日志并忽略。
2. 作业已有 `queued` 运行：合并到该运行。范围取并集，其中全量范围吸收任何
   ref 范围；追加一条 `RunTrigger`。手动触发与配置变更触发（第 9.5 节，`config`）都有人在
   等结果，`not_before` 尚未到达时改为当前时间，使等待退避的重试立即执行；其他
   触发保留原有的退避时间。
3. 否则新建 `queued` 运行。

正在执行的运行不参与合并。合并前先锁定排队运行，
使它不会在合并的同时被领取，并发的多个触发也不会互相覆盖范围。因此一个作业最多同时存在一个执行中和一个排队中的运行。
试运行不与普通运行合并，但同样遵守作业级串行。

### 9.3 领取与租约

- Worker 调用 `claim`，并在请求中声明可接受的数量。
- Server 选出满足以下条件的运行，逐个领取并提交（同一时刻只持有一个作业的行锁）：
  - `queued`、`not_before <= now`、同作业没有 `running` 运行；
  - Worker 的 `zones` 覆盖作业所有远程仓库所在的区域，Worker 剩余容量足够；
  - 作业使用的凭据都不处于轮转锁定中（第 11.3 节）；
  - （P1）团队执行中的运行数未达到 `max_concurrent_runs`；
  - 按 `created_at` 排序；队列前部当前 Worker 不能领取的运行（例如区域不匹配）
    不妨碍它领取后面的运行。候选按页读取，每页的作业、配置版本与 Git 服务器
    批量加载，不为每个候选单独查询。
- 处理某个候选时出现意外错误，该运行结束为 `failed`（`INTERNAL_ERROR`，不可重试），
  领取继续处理后面的候选，避免同一个运行每次都让领取失败、一直堵在队首。
  数据库错误（锁超时、死锁、连接中断）不归咎于运行：本次领取到此为止，
  运行保持排队，已领取的运行照常返回给 Worker。
- 领取过程中结束排队中的运行（策略拒绝、领取出错）时，先锁作业行再锁运行行，
  与保存、停用、删除作业（先更新作业，再取消其排队中的运行）的顺序一致，
  避免两者在 PostgreSQL 上相互等待而死锁。总的规则：同时写作业与其排队中的
  运行时先作业后运行；结果上报与租约回收针对执行中的运行，先运行后作业，
  作业一侧没有写入会等待执行中的运行。
- 运行在领取前重新读取作业的当前配置版本，候选读出之后才保存的配置
  同样从这次运行开始生效。
- 选中后对配置版本重新求值策略（第 5.3 节），不通过的运行结束为 `POLICY_DENIED`。
- **亲和**：新建运行时，`preferred_worker_id` 取该作业最近一次被领取的运行所在
  的 Worker；该运行因租约过期结束时不设置。亲和窗口从运行可领取时算起：取
  `not_before`（或创建时间）与同作业上一运行结束时间中较晚者。领取时只读计算，
  运行结束时不改写排队中的运行。指向其他在线且 `active` 的 Worker 的运行，只有在可领取后等待超过
  亲和窗口（30 秒）后，当前 Worker 才能领取。
- 领取后状态改为 `running`，绑定 `config_revision_id = current_revision_id`，
  并生成不可预测的 `lease_token` 和 `lease_expires_at`（默认 90 秒，可配置，见第 17.4 节）。
- Worker 每 30 秒续租；续租、上报日志、上报结果都 MUST 携带 `lease_token`。
  令牌不匹配时返回 `409`，Worker 应立即放弃该运行。
- 校验租约、回收过期租约、取消运行都先锁定该运行再读取并决定，
  使它们不会基于同一个旧状态各自写入（例如结果上报与租约回收同时发生）。
- 执行结束后，Worker 继续续租并重试上报结果，直到 Server 确认或租约失效，
  避免推送已经完成而结果丢失（`REQ-AUD-03`）；日志上报失败不阻止结果上报。
  重试有时间上限（5 分钟），被取消的运行同样重试到上限；之后 Worker 不再续租，
  由租约过期结束该运行，避免 Server 一直拒收结果时运行永远停在 `running`。
  续租连续失败超过一个租约时长时，Worker 视为租约已失效并放弃该运行。
- Worker 停止时（服务停止、Ctrl+C；Windows 上还有 Ctrl+Break，服务由包装程序
  以 Ctrl+C 通知，第 18.4 节）不等待执行中的运行：结束它们的 Git 进程组并
  上报结果（Git 进程在停止或取消期间被别处的信号终止时同样按中断处理，不按
  Git 失败归类；自行退出的 Git 保留其结果；取消或停止与运行超时同时成立时按
  取消或停止处理；Windows 上的判定见第 8.10 节），已推送的 ref 保留其结果，其余项与运行记为可重试的 `LEASE_EXPIRED`
  （"worker stopped during the run"），Server 按重试策略处理；已请求取消的运行
  则结束为 `canceled`，不重试。停止后结果上报（包括停止前已在重试的上报）最多
  再重试 10 秒，进行中的单次请求最长等到其超时（30 秒）；仍不成功时由租约过期
  回收，与崩溃相同。停止之后才开始的运行立即被中止。轮询探测与凭据检查的 Git
  进程同样被结束，它们的结果不上报，由各自的租约过期处理（探测在下一个周期
  重试）；进行中的平台 API 请求（Token 检测）不被中止，最长等到其时限，
  停止前已得出的结果照常上报。
- 后台循环发现租约过期后，将运行置为 `failed`（`LEASE_EXPIRED`），并进入重试流程。
- 取消执行中的运行时，Server 只记录取消请求，运行仍为 `running`，
  并在下一次续租响应中通知 Worker。最终状态取决于之后发生的事情：
  - Worker 终止 Git 进程后上报，运行为 `canceled`；
  - Worker 在得知取消之前已经执行完，按实际结果结束；
  - 租约过期（Worker 失联，或结果始终未能上报），运行为 `canceled`，不重试：
    重试会把用户取消的同步重新执行一遍。

### 9.4 重试与健康状态

（`REQ-EXE-03`）

作业上有两个相互独立的状态：

- `retry_attempt`：当前这轮故障已自动重试的次数，只用于控制重试；
- `health ∈ healthy / failing`：只用于恢复通知。

运行（非试运行）结束时：

| 结果 | `health` | `retry_attempt` 与重试 |
| --- | --- | --- |
| `succeeded` | 若为 `failing` 则置为 `healthy` 并产生恢复事件 | 清零 |
| `partial` / `failed`，含可重试失败，且未达上限（默认 3，可配置；`UNKNOWN_ERROR` 仅在尚未重试过时） | 置为 `failing` | 加 1，创建 `retry` 触发，`not_before = now + 基数 × 2^(n-1)`（基数默认 10 秒） |
| `partial` / `failed`，含可重试失败，但已达上限 | 置为 `failing` | 不变，不重试 |
| `partial` / `failed`，不含可重试失败（例如只有 `reject` 导致的失败） | 置为 `failing` | 清零，不重试 |
| `canceled` | 不变 | 不变 |

`retry_attempt` 统计的是连续的可重试故障。一次运行只剩不可重试的失败时，
这一轮可重试故障已经结束：若不清零，长期存在被拒绝 ref 的作业（每次都是部分成功）
之后遇到的临时错误将不再自动重试。

重试范围：运行级错误（例如无法连接源端、`LEASE_EXPIRED`）重试全量；否则只包含
可重试失败项的源 ref 名（删除项使用第 7.3 节反推出的源 ref 名）。
某个目标仓库无法列出 ref 时，失败不属于任何具体的 ref：Worker 为该目标额外上报
一条不带 ref 名的失败结果，重试按原运行的范围进行。

### 9.5 轮询探测

轮询不产生 `Run` 记录，以免历史被大量无变化记录淹没。

- 触发设置属于作业配置，进入配置快照：`poll_interval` 默认 300 秒，取值 60 秒到
  7 天；`reconcile_interval` 默认 86400 秒，取值 1 小时到 90 天。两者设为空表示
  关闭。

- 保存作业时，轮询从关闭变为开启或间隔改变，`next_probe_at` 设为当前时间；
  关闭时清空。新作业因此很快被探测；它的指纹为空，首次探测即触发一次同步。
- 保存作业改变了同步内容（模式、镜像命名空间、远程仓库的服务器、路径、角色与
  启用状态、规则）时，新配置（例如新增的目标仓库、改动的规则）还没有应用到源端
  现有的 ref 上，需要同步一次：清空指纹；轮询开启时把 `next_probe_at` 设为当前
  时间，下一次探测即触发同步；轮询关闭而作业启用时，直接以 `config` 触发一次
  全量运行。只改名称、凭据、超时或触发设置不属于这种情况。
- 没有轮询的作业不能指望探测来补做这次同步，因此指纹为空（当前配置还没有被
  完整同步过）而作业处于启用状态的保存都以 `config` 触发：新建作业、把停用的
  作业重新启用（包括停用期间改过同步内容的作业）、关闭轮询时指纹仍为空。
- 凭据的用户名或密钥被更新，或者检测把失效的凭据重新判为有效时，清空使用该凭据
  的作业的指纹：此前因鉴权失败而没有同步到的内容，由下一次探测重新触发，不必
  等到源端再有变化。没有轮询的作业不因此触发运行，由 Webhook、校准或手动触发
  补上。
- 领取接口在返回运行之外，还返回一批探测项（Worker 在请求中声明最多要几个，
  旧版 Worker 不声明即为 0）。候选是 `next_probe_at` 已到、所在团队未删除、
  当前没有排队或执行中运行、探测租约空闲的启用作业，按 `next_probe_at` 先后。
  源端服务器的区域 MUST 由该 Worker 覆盖。领取时用一条条件更新把
  `next_probe_at` 推后一个轮询间隔并发放 120 秒的探测租约，多个 Worker 不会
  探测同一个作业。凭据处于轮转锁定中的作业跳过（轮转为 P1）。
- 探测项带当前配置版本的源端仓库（含凭据明文）与生效规则。Worker 对源端执行
  `ls-remote`，计算受规则关注的 ref 列表的指纹，上报到
  `/worker/v1/probes/{job_id}/result`；租约无效或已过期返回 `409`。
- 访问级别或流向策略不允许（第 5.3 节）时不下发探测项，记为探测错误
  `POLICY_DENIED`，同样推后一个间隔。
- 指纹与 `SyncJob.source_fingerprint` 不同时，以 `poll` 触发创建运行；探测本身
  不更新指纹。全量运行结束时，用它实际读取到的源端状态更新指纹，前提是它已经
  处理完读到的全部变化：运行成功，或者没有运行级错误且各项失败都不是瞬时错误（例如被拒绝的非快进
  更新、无法归类的 `UNKNOWN_ERROR`，再跑一次多半结果相同）。以下运行不更新
  指纹，否则轮询会误以为这些变化已经处理过：
  - 试运行和只同步指定 ref 的运行：读到的变化没有全部同步到目标端；
  - 以运行级错误中止的运行：它没有处理完读到的内容，Worker 也不上报指纹；
  - 带有瞬时失败的运行（网络、超时、目标端被并发修改、LFS、租约过期，即第 8.8
    节中可重试的错误码，`UNKNOWN_ERROR` 除外）：自动重试用尽后，由之后的探测
    按轮询间隔继续触发同步。判定只看错误码，与配置的重试次数无关；
  - 按旧配置版本执行的运行（执行期间作业被保存为新版本）。

  瞬时失败被范围重试修复后，指纹仍是旧值，下一次探测会再触发一次全量运行；
  这次运行没有变更要做，结束时记录指纹。为此多出的一次运行是有意接受的代价，
  不为它在作业上另存"待确认的指纹"。
- 探测失败只记录在作业上（最近一次探测时间、错误码与错误信息），不产生运行；
  `AUTH_FAILED` 同时把源端凭据标记为失效。成功的探测清除作业上的探测错误。
- 定期校准（`REQ-TRG-04`）按 `reconcile_interval` 直接以 `reconcile`
  触发全量运行：后台循环挑选 `next_reconcile_at` 已到的启用作业，用条件更新把它
  推后一个间隔后触发。保存作业时，校准从关闭变为开启或间隔改变，
  `next_reconcile_at` 设为当前时间加一个间隔；关闭时清空。

### 9.6 Webhook

（`REQ-TRG-03`、`ADR-0004`）

- 维护者可以为作业启用 Webhook，前提是源端服务器的 Provider 具备 `WEBHOOK`
  能力（P0 只有 `gitlab`）。启用时生成不可猜测的 `public_id` 与密钥；密钥只在
  生成时返回一次，Server 只保存摘要。之后可以重新生成密钥（旧密钥立即失效）、
  停用或删除。删除作业时一并删除它的 Webhook。
- 地址为 `/hooks/{provider}/{public_id}`，`provider` 取启用时源端的 Provider
  （作业中已启用的源端仓库所在的、未删除的 Git 服务器）。
  配置了 `SERVER_URL` 时接口返回完整地址，否则只返回路径。
- 接收的处理顺序：
  1. 请求体超过 1 MiB：返回 `413`。
  2. 校验失败按 5 分钟内 30 次限流，超过后返回 `429`，不再校验。地址未对应
     任何 Webhook 的失败计入来源地址（经受信任代理还原，第 12.1 节）；
     对应某个 Webhook 的失败计入“来源地址 + 该 Webhook”。同一 GitLab
     的所有 Webhook 来自同一地址，一个密钥过期的 Webhook 不应阻断其他
     Webhook。来源地址被限流时，它的所有请求都返回 `429`。失败记录的数量有
     上限，记满时无法记录的来源同样返回 `429`，取舍与登录限流相同（第 12 节）。
  3. `public_id` 不存在或已删除、`provider` 不一致、所属作业或团队已删除，
     以及密钥错误：一律返回 `401`，响应不区分这些情况，并按上一步计入失败次数。
  4. 由 Provider 校验密钥：GitLab 为 `X-Gitlab-Token` 请求头，比较其摘要，
     使用常量时间比较。
  5. 请求体不是该 Provider 的事件格式，或其中的 ref 不是合法的完整 ref 名：
     返回 `400`。
  6. Webhook 已停用、作业已停用、源端已不是该 Provider、事件类型不支持、
     ref 未命中规则：返回 `200`，不产生运行。响应体与产生运行时相同，
     不说明原因，不暴露作业或规则细节。
  7. 否则以 `webhook` 触发，范围为事件中的 ref，合并规则同第 9.2 节。
     不使用事件中的 sha，同步以拉取到的状态为准。
- GitLab 支持 `Push Hook` 与 `Tag Push Hook`（`X-Gitlab-Event` 请求头），
  取请求体中的 `ref`。删除分支或 tag 的推送同样触发该 ref 的同步，
  是否删除目标 ref 由规则的 `prune` 决定。
- Webhook 记录最近一次被接受的时间与结果（已触发或已忽略），不写操作审计；
  启用、停用、重新生成密钥与删除写操作审计。
- 尚未在真实 GitLab 上验证：请求格式依据 GitLab 文档，测试使用按文档整理的
  示例载荷（`tests/fixtures/gitlab/`）。

## 10. Worker 协议

（`ADR-0007`）

### 10.1 注册与鉴权

- 平台管理员创建 Worker，系统生成一次性展示的 Worker Token
  （256 位随机数，只保存摘要）。
- Worker 使用 `Authorization: Bearer <token>` 调用所有 `/worker/v1/*` 接口。
  Token 可以轮换（签发新 Token 后旧 Token 立即失效），Worker 可以暂停
  （不再领取新运行）或停用（拒绝其全部请求）。
- 跨主机部署时 MUST 使用 HTTPS，证书校验模式见第 12.3 节。
- **内置 Worker**：`all-in-one` 启动时确保存在一个名为 `builtin` 的 Worker，
  它覆盖全部网络区域（`all_zones = true`），只能由 `all-in-one` 使用。
  每次启动都在内存中生成新的 Token，只把摘要写入数据库，不落盘；
  Server 与内置 Worker 仍通过本机地址上的 Worker 协议通信：监听通配地址时
  使用回环地址，监听某个具体地址时使用该地址。
  平台管理员可以暂停或停用内置 Worker，但不能为它签发 Token。

### 10.2 版本兼容

（`REQ-NFR-06`）

- 协议版本是一个整数，Worker 在每个请求的 `X-Code-Syncer-Protocol` 头中携带。
- Server 接受当前版本 N 与 N-1，按请求的版本序列化响应；更旧的版本返回 `426`，
  并产生"Worker 版本不兼容"平台事件。
- 协议变更只能以向后兼容的方式增加字段；需要破坏性变更时提升版本号，
  并保留上一个版本的处理路径至少一个发布周期。
- 升级顺序为先 Server、后 Worker。

### 10.3 接口

| 方法与路径 | 用途 |
| --- | --- |
| `POST /worker/v1/heartbeat` | 上报版本、负载、缓存占用；返回配置变更 |
| `POST /worker/v1/claim` | 领取运行、探测项与凭据任务 |
| `POST /worker/v1/runs/{id}/lease` | 续租；响应中可能带取消指令 |
| `POST /worker/v1/runs/{id}/log` | 追加脱敏后的日志片段 |
| `POST /worker/v1/runs/{id}/result` | 上报最终状态与全部 `RefResult` |
| `POST /worker/v1/probes/{id}/result` | 上报探测指纹或错误 |
| `POST /worker/v1/credential-tasks/{id}/result` | 上报凭据检测或轮转结果 |

### 10.4 运行规格

`claim` 返回的运行规格自包含，Worker 不需要再查询其他配置：

- 配置版本号；
- 远程仓库：URL、Provider 类型、CA 证书、`known_hosts`；
- **本次运行所需的凭据明文**；
- 生效规则（镜像模式已展开为隐式规则，每条带 `rule_key`）与运行范围；
- 是否试运行、超时与租约参数。

凭据只在 TLS 通道中下发，Worker 只在内存中持有，运行结束即丢弃。

### 10.5 Worker 运维

（`REQ-EXE-04`、`REQ-NTF-01`、`REQ-NFR-06`）

- 在线：已启用（`active` 或 `paused`）且最近 60 秒内访问过 Server（第 11.1 节）。
- 平台事件发给平台渠道（第 13.3 节），按第 13.2 节去重：
  - `worker_incompatible`：协议版本不受支持的请求先按 Token 认出 Worker，
    再返回 `426`；认出时产生该事件，故障特征为请求的协议版本。认不出的请求
    只返回 `426`。被拒绝的请求不算访问过 Server；该 Worker 之后以受支持的版本
    访问，或被停用、删除时，状态在下一次检查中清除，不通知。已有该状态的 Worker
    不再产生 `worker_offline`。
  - `worker_offline`：后台循环每分钟检查，已启用、访问过 Server 且超过
    5 分钟没有访问的 Worker 产生该事件（故障特征为"离线"）。内置 Worker 随
    Server 进程启停，不检查。Worker 再次访问 Server 时产生 `worker_recovered`
    并清除状态；被停用或删除的 Worker 清除状态，不通知。
  - `no_available_worker`：同一检查中，可领取（`not_before` 已过）且已等待超过
    10 分钟的排队运行，若没有在线且 `active` 的 Worker 覆盖其全部区域，汇总为
    一条平台事件（故障特征为这些运行所需的区域组合的摘要），按区域组合列出等待的
    运行数。
    情况消失时清除状态，不单独通知（Worker 恢复时已有 `worker_recovered`）。
  - 这些时限（5 分钟、10 分钟）在 M3 中不可配置。
- 排队原因：读取排队中的运行时计算 `queue_reason`，界面据此提示
  （`REQ-EXE-04`）：
  - `scheduled`：`not_before` 未到（重试退避或延迟触发）；
  - `job_busy`：同一作业有执行中的运行；
  - `no_worker`：没有在线且 `active` 的 Worker 覆盖作业的全部区域；
  - `waiting`：有可用的 Worker，等待其空出容量或亲和窗口结束。
  只按领取条件中可以低成本判断的几项给出，不保证与下一次领取的结果一致。

## 11. 凭据检测与轮转

（`ADR-0012`）

所有对 GitLab API 的调用都在 Worker 上执行（设计原则 1）。Server 生成凭据任务，
由覆盖该 Git 服务器区域的 Worker 领取执行。

### 11.1 Token 检测

（`REQ-SRV-05`）

```mermaid
sequenceDiagram
  autonumber
  participant B as 浏览器
  participant S as Server
  participant W as Worker
  participant G as GitLab
  B->>S: POST credential-inspections（服务器、Token）
  S->>S: 在内存中创建检测任务（TTL 60 秒）
  S-->>B: 检测任务 ID
  W->>S: claim
  S-->>W: 检测任务（含 Token 明文）
  W->>G: GET /api/v4/personal_access_tokens/self
  W->>S: 上报结果
  B->>S: 轮询检测结果
  S-->>B: 有效性、到期时间、是否有 api / self_rotate
```

- 检测任务只保存在 Server 内存中，不写数据库、不写日志；完成或超时后丢弃。
  这依赖 Server 单实例（第 16.2 节）。
- 该区域没有在线 Worker 时，接口直接返回"无可用 Worker"，不创建任务。
- 已保存凭据的"测试连接"复用同一机制，由 Server 解密后下发。

**启用 API 集成**（`ADR-0020`）：

- 凭据的 `api_enabled` 表示是否对它使用平台 API。只有 Token 类凭据、且服务器的
  Provider 具备 `TOKEN_INSPECT` 时才能开启；团队可见的服务器信息带有
  `api_capable` 供界面判断。
- 开启的依据是一次检测：保存（新建，或修改时开启、或在开启状态下更换
  Token）时带上检测任务 ID，Server 核对该任务属于本团队、已成功、调用了平台 API、
  Token 有效且具有完整 API 权限（GitLab 为 `api`），并且检测的正是要保存的
  Token：未保存的凭据按服务器、类型与 Token 的 SHA-256 摘要比对（摘要与任务
  一同只存于内存）；已保存的凭据按凭据 ID 与 `secret_version` 比对。
  不满足时返回 `422`，凭据不保存。检测结果只保留 60 秒，因此要在检测后尽快保存。
- 开启时 `expires_at` 取自检测结果（无限期为空），请求中的 `expires_at` 被拒绝；
  关闭不需要检测，`expires_at` 保留原值，之后由用户维护。
- 服务器的平台类型改为不具备 API 能力时，其上凭据的开关一并关闭。
- 修改凭据时依次锁定其服务器与凭据行（与管理员修改平台类型的顺序一致）再核对
  检测，避免核对之后、提交之前 Token 或平台类型被并发修改。
- 开启的凭据在测试连接时调用平台 API 并写回到期时间；检测发现缺少 API 权限时
  只记录 `last_error`，不自动关闭开关。未开启的凭据测试连接只执行 `ls-remote`，
  不改动 `expires_at`。
- 检测请求可以用 `api` 指定是否调用平台 API：未保存的凭据默认不调用；已保存的
  凭据默认按其 `api_enabled`，也可以在开启之前显式要求调用，此时只写回状态，
  不写回到期时间。
- 以后通过平台 API 注册 Webhook 等功能，同样只对开启的凭据可用；接收 Webhook
  不受开关影响（`ADR-0020`）。
- 迁移：已有凭据一律为未开启。没有生产数据，不做自动判断；M2 中以"用户名/密码"
  类型保存的 GitLab Token 可以改为 Token 类型重新创建。

接口与语义：

- `POST /teams/{team}/credential-inspections` 创建检测任务，权限同管理凭据
  （第 5.1 节），返回 `202` 与任务 ID。请求体二选一：
  - 未保存的凭据：`git_server_id`、`kind`、`username`、`secret`；
    团队对该服务器的访问级别要求与创建凭据相同；
  - 已保存的凭据（测试连接）：`credential_id`。

  另可带 `repo_path`，同时以 `ls-remote` 验证能否读取该仓库。
- 检测内容：
  - 要求调用平台 API（见上文）时，调用平台 API
    检测：有效性、到期时间、权限范围，以及是否具备轮转所需的 `api` 或
    `self_rotate`。GitLab 为 `GET /api/v4/personal_access_tokens/self`，
    个人、项目、群组访问令牌都用这个接口。
  - 给出 `repo_path` 时执行 `ls-remote`，不读取对象。Token 检测返回
    `AUTH_FAILED` 时不再执行；其他检测错误（例如只有 `read_repository`
    权限的 Token 调用 API 得到 403）不影响 `ls-remote`，两者都返回给调用者，
    错误码以 `ls-remote` 的为准。
  - 两者都不适用（例如不调用平台 API 且未给出 `repo_path`）时返回 `422`。
- 结果分类与运行一致（第 8.8 节）：API 返回 401 或 Token 未激活为
  `AUTH_FAILED`；返回 403 为 `ACCESS_DENIED`；网络、TLS 与超时各有错误码；
  其余（例如 404、响应不是预期的 JSON，可能不是 GitLab 或版本过旧）
  为 `UNKNOWN_ERROR`，附带说明。
- `GET /teams/{team}/credential-inspections/{id}` 查询结果，其他团队的任务返回
  `404`。状态为 `pending`（等待领取）、`running`、`succeeded`、`failed`、
  `expired`。
- 生命周期：任务创建后 60 秒内须完成，否则为 `expired`，迟到的上报返回 `409`。
  结果在完成后保留 60 秒供查询，然后丢弃。凭据明文在被领取时从任务中移除。
  每个团队最多 20 个、全局最多 1000 个未完成的任务，连同保留中的结果最多
  5000 个，超出返回 `429`。
- "在线 Worker"指已启用、覆盖该服务器区域、最近 60 秒内访问过 Server 的
  Worker。旧版本 Worker 不领取凭据任务，任务会超时。
- 测试已保存的凭据时，若凭据在任务创建后被修改（`secret_version` 变化，
  第 8.8 节），结果只返回给调用者，不写入凭据。否则写入：
  `last_checked_at` 总是更新；`AUTH_FAILED` 或 Token 未激活时状态为
  `invalid`；全部成功，或 `ls-remote` 成功（证明 Git 访问可用）时状态为
  `valid`，`last_error` 记录其余的检测错误（没有则清空），凭据已开启 API 集成
  且检测到 Token 信息时以其到期时间覆盖 `expires_at`（无限期为空）；其他错误
  只记录 `last_error`，不改变状态。
- 尚未在真实 GitLab 上验证：响应格式依据 GitLab 文档，测试使用模拟接口。

### 11.2 到期提醒

（`REQ-SRV-06`）

- 提醒对 `expiry_reminder_enabled` 为真且 `expires_at` 已知的凭据生效；
  无限期的凭据不提醒。
  - 启用 API 集成的凭据由检测得到 `expires_at`，提醒随开关开启（开启 API 集成
    时一并置为真，不能单独关闭）。
  - 其他凭据由用户选择是否提醒：开启时必须给出 `expires_at`；
    关闭时清空 `expires_at`，因为它只用于提醒。
- `reminder_days`：1–90，默认 15；自动轮转（P1）实现后，开启轮转时默认 7。
- 后台循环每小时检查一次：`expires_at - now < reminder_days` 时产生
  `credential_expiring`（第 13.1 节），已过期的同样产生，消息注明已过期。
  按第 13.2 节去重，故障特征为到期日期，因此在静默期（默认 24 小时）内只提醒
  一次，之后每个静默期提醒一次，直至续期（到期日期改变为新的故障）或关闭提醒；
  不再满足条件时删除状态，不发送通知。同一检查顺带删除已删除凭据或团队的
  凭据通知状态。

### 11.3 自动轮转（P1）

（`REQ-SRV-07`）

- 约束：`reminder_days < rotation_threshold_days < rotation_period_days`，
  默认 7 / 15 / 30。
- 触发：保存时开启轮转则立即触发；之后当剩余天数小于
  `rotation_threshold_days` 时触发。新到期时间为 `today + rotation_period_days`，
  调用时显式传入，不依赖 GitLab 的默认值。
- `rotation_state` 流转：

```mermaid
stateDiagram-v2
  [*] --> idle
  idle --> pending: 到达阈值 / 保存时立即轮转
  pending --> rotating: 使用该凭据的运行全部结束
  pending --> idle: 等待超时，稍后重试
  rotating --> idle: 成功，新 Token 加密入库
  rotating --> failed: GitLab 明确返回失败
  rotating --> unknown: 任务租约过期，结果未知
  failed --> pending: 退避后重试
  unknown --> idle: 用户更新 Token
```

- **轮转锁定**：`pending` 与 `rotating` 状态下，使用该凭据的运行与探测不会被领取；
  `pending` 等待正在执行的运行结束，上限默认 30 分钟，超时则放弃本次并稍后重试，
  不中断任何运行。
- 轮转期间及轮转刚完成时出现的 `AUTH_FAILED` 不把凭据标记为 `invalid`。
- `failed` 时产生"轮转失败"事件并按退避重试；`unknown` 时立即产生
  "轮转结果未知"事件。GitLab 已吊销旧 Token 而新 Token 未能送回的情况，
  属于平台能力限制，系统不做补救（`ADR-0012`）。
- Worker 收到新 Token 后，在内存中持续重试上报，直到 Server 确认或任务租约过期。
- 实现前需核实目标 GitLab 版本对个人、项目、群组访问令牌的自助轮转接口与
  `self_rotate` 权限的支持情况。

## 12. 安全

（`ADR-0007`）

- **主密钥**：通过环境变量或密钥文件提供 32 字节随机密钥。凭据与通知渠道配置使用
  AES-GCM 加密，并记录 `key_version`，为将来的密钥轮转预留。
- **明文最小暴露**：凭据明文只出现在创建或更新请求、检测请求、Server 解密后的
  `claim` 响应、Worker 内存中。任何查询接口都不返回明文。
- **脱敏**：日志写出前统一经过脱敏过滤（URL 中的用户信息、已知 token 与密码值、
  私钥块），Worker 上报日志前也执行同样的过滤。
- **用户认证**：密码使用 Argon2id 存储；会话使用 `HttpOnly`、`SameSite=Lax`
  Cookie，经 HTTPS 访问时带 `Secure`，并配合 CSRF 防护；登录失败有频率限制。
  失败记录的数量有上限，记满时拒绝无法记录的账号登录，
  而不是淘汰仍在计数的记录：淘汰会让攻击者通过轮换用户名无限尝试。
  登录失败只对存在的账号写入操作审计（`user.login_failed`，记录原因：密码错误
  或账号已停用）；不存在的用户名不写审计，避免攻击者用随机用户名灌满审计表。
- **初始管理员**：Server 启动时，若不存在启用状态的平台管理员，创建用户名为
  `admin`（已被占用时追加随机后缀）的管理员，生成随机密码并打印到标准输出，
  设置 `must_change_password`，写入操作审计。`must_change_password` 为真时，
  除修改密码与登出外的所有接口返回 `403`。
- **密码重置**：`code-syncer admin reset-password <username>` 生成新的随机密码并
  打印，同样设置 `must_change_password`。
- **Webhook**：地址为 `/hooks/{provider}/{public_id}`，`public_id` 随机生成；
  使用常量时间比较校验 secret；按来源限流。
- **出站最小化**：防火墙只放行中继机到已登记 Git 主机的 443/22 端口。
  Server 不需要任何出站访问 Git 服务器的权限（通知渠道除外）。

### 12.1 访问地址与反向代理

（`REQ-NET-01`、`REQ-NET-02`、`ADR-0014`）

Server 的网络相关配置（配置方式见第 17 节）：

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `server.url` | 空 | 对外访问地址（即 `SERVER_URL`），如 `https://sync.example.com`；只含协议、主机与端口，不含路径 |
| `server.trusted_proxies` | `[127.0.0.1, ::1]` | 受信任代理的 IP 或网段；`[]` 表示不信任任何代理 |
| `server.tls.cert` / `server.tls.key` | 空 | 原生 TLS 的证书链与私钥文件，必须同时配置 |
| `server.hsts_max_age` | `2592000`（30 天） | HSTS 有效期（秒），`0` 表示不发送 |

请求处理顺序：

1. **还原原始请求**：直接对端属于受信任代理时，才读取转发请求头，
   优先 `Forwarded`，其次 `X-Forwarded-For` / `-Proto` / `-Host`。
   从右向左跳过受信任代理的地址，第一个不受信任的地址即客户端地址，
   协议与主机取同一跳的值。不受信任的对端发来的转发请求头一律忽略。
2. **规范化重定向**：配置了 `SERVER_URL` 时，还原后的协议或主机（含端口）
   与之不一致，则以 `308` 重定向到 `SERVER_URL` 下的同一路径与查询参数。
   `/worker/v1/*`、`/healthz`、`/hooks/*` 豁免：Worker 地址是显式配置的，
   健康检查通常使用内部地址，Webhook 发送方一般不跟随重定向。
3. **HSTS 与 Cookie**：还原后的协议为 HTTPS 时，响应带
   `Strict-Transport-Security`，会话 Cookie 带 `Secure`。

启动检查：

- 原生 TLS 已启用而 `SERVER_URL` 为 `http://`：配置错误，拒绝启动
  （所有请求都会被重定向到明文地址）。
- `SERVER_URL` 为 `https://`、未启用原生 TLS 且不信任任何代理：配置错误，
  拒绝启动（协议永远无法匹配，所有请求都会循环重定向）。
- 监听地址不是本机回环地址、未启用原生 TLS，且 `SERVER_URL` 未配置或不是
  `https://`：告警，提示密码与会话会以明文传输。

反向代理不在受信任列表中时，Server 只能看到代理到 Server 这一段的协议，
可能导致循环重定向。部署反向代理时 MUST 把它加入受信任代理。

反向代理不应对 `/api` 开启压缩：Server 只压缩带内容哈希的静态文件，接口响应
保持不压缩以避免长度泄露 CSRF Token（第 15.1 节）。

### 12.2 原生 TLS

（`REQ-NET-03`、`ADR-0014`）

- 配置证书与私钥后，`server` 与 `all-in-one` 只提供 HTTPS，启动时先加载一次
  证书以尽早发现错误。
- 一体化部署启用原生 TLS 时，内置 Worker 通过 HTTPS 连接本机地址
  （第 10.1 节），只信任 Server 自己的证书（取证书文件中的第一张，
  不包含系统信任库），不校验主机名。
- 内置私有 CA 见第 12.4 节。

### 12.3 Worker 连接校验

（`REQ-NET-04`、`ADR-0015`）

- `worker.server_url` MUST 为 `https://`；只有主机为 `127.0.0.1`、`::1` 或
  `localhost` 时允许 `http://`。
- 校验模式由 `worker.tls.verify` 指定：

| 模式 | 说明 |
| --- | --- |
| `ca`（默认） | 使用系统信任的 CA；配置 `worker.tls.ca_file` 时只信任该文件中的证书，文件也可以直接是 Server 的自签证书 |
| `none` | 不校验证书与主机名。还 MUST 配置 `worker.tls.insecure_ack: credentials-can-be-intercepted`，否则拒绝启动；每次启动都告警 |
| `private-ca`（P1） | 信任 Server 内置私有 CA 的指纹，见第 12.4 节 |

- Worker 在心跳中上报校验模式（`ca`、`none`、`loopback-http` 等），
  记录在 `Worker.tls_verify`，平台管理员可以在 Worker 列表中看到。

### 12.4 内置私有 CA（P1 / P2）

（`REQ-NET-05`、`ADR-0015`）

- 启用后，Server 生成私有 CA（有效期 10 年）与由它签发的 Server 证书
  （有效期 1 年，主机名取自 `SERVER_URL` 与监听地址）。CA 私钥使用主密钥加密
  存储。
- Server 证书剩余有效期不足 60 天时自动签发新证书并切换，无需重启，
  也不需要 Worker 参与。
- 创建 Worker 时，响应除 Worker Token 外还给出 CA 指纹（SHA-256）。
  Worker 以 `worker.tls.verify: private-ca` 与 `worker.tls.ca_fingerprint: <指纹>` 启动：
  先在不发送任何数据的情况下完成 TLS 握手、取回证书链，确认链中有指纹匹配的
  CA 后，再以该 CA 为唯一信任锚建立正式连接。CA 证书保存在 Worker 本地。
- 未配置指纹时，首次连接信任收到的 CA（TOFU），保存并在日志中打印指纹，
  供平台管理员与 Server 上显示的指纹人工核对。
- （P2）CA 更换：剩余有效期不足 1 年时生成新 CA；心跳响应下发新 CA 指纹，
  Worker 在心跳请求中回报已持有的指纹；过渡期内新旧 CA 同时受信任；
  切换前 14、7、3、2、1 天仍有 Worker 未获得新指纹时通知平台管理员；
  平台管理员可以推迟切换（不晚于旧 CA 到期）或临时回滚。

## 13. 通知

（`REQ-NTF-01` ~ `REQ-NTF-04`、`ADR-0021`）

### 13.1 事件

| 事件 | 分类 | 主体 | 产生时机 |
| --- | --- | --- | --- |
| `run_failed` | 故障 | 作业 | 非试运行的运行以 `failed` 或 `partial` 结束，且不再自动重试（第 9.4 节） |
| `run_recovered` | 恢复 | 作业 | 运行结束后作业已没有未解决的失败项（见下文），且此前通知过故障 |
| `ref_force_updated` | 变更 | 作业 | 运行中有 ref 被成功强制覆盖 |
| `ref_deleted` | 变更 | 作业 | 运行中有 ref 被成功删除 |
| `credential_invalid` | 故障 | 凭据 | 运行、探测或检测把凭据标记为 `invalid`（第 8.8、11.1 节） |
| `credential_expiring` | 故障 | 凭据 | 凭据即将到期或已过期（第 11.2 节） |
| 轮转失败、轮转结果未知 | 故障 | 凭据 | 随自动轮转（`REQ-SRV-07`，P1）实现 |
| `worker_offline` | 故障 | Worker | 平台事件，见第 10.5 节 |
| `worker_recovered` | 恢复 | Worker | 平台事件：离线的 Worker 恢复联系 |
| `worker_incompatible` | 故障 | Worker | 平台事件：协议版本过旧被拒绝（第 10.2 节） |
| `no_available_worker` | 故障 | 平台 | 平台事件：运行长时间等不到可用 Worker（第 10.5 节） |

- 事件在产生它的事务中生成：运行结束（`complete`）时判断，与运行结果一同提交。
- 一次运行最多产生一条 `run_failed` 或 `run_recovered`，以及每种变更事件各一条
  （列出该次涉及的 ref）。
- 自动重试中的失败不通知：只有本轮重试结束后才通知，避免网络抖动产生的噪声。
  此前没有通知过故障时，重试成功不产生任何通知。
- 限定范围的运行（Webhook、手动指定 ref 或自动重试，`scope` 为源 ref 列表）
  只检查部分 ref。作业的故障状态因此按失败项记录（第 13.2 节），每次运行结束时
  只更新它检查到的部分：
  - 运行级错误（如源仓库不可达）说明这次运行没有检查任何 ref：未解决项保留，
    并加上该错误。
  - 否则运行检查了 `scope` 内的源 ref 以及所有目标仓库本身（源 ref 为空的
    目标级失败项）：这些未解决项以本次结果替换，`scope` 外的保持不变；
    全量运行检查全部。某目标仓库的目标级失败消失时，同时清除该仓库上原因码
    相同的各 ref 失败项（目标不可达时其上每个 ref 都会以同一原因失败）。
  - 随后会自动重试的运行同样更新它检查到的部分（重试只覆盖失败的 ref，
    本次已通过的 ref 不会再被检查），但不判断恢复，也不通知失败。
  - 未解决项清空时产生 `run_recovered`。分几次推送分别修好各个 ref，最后一次
    成功后即恢复；只靠 Webhook 触发的作业同样如此。
  - 失败时，若未解决项与运行级错误都已在本次故障通知过的范围内，视为同一故障
    （受静默期约束）；出现未通知过的失败项或错误时为新故障，立即通知。修好后
    再次失败的 ref 仍属已通知过的范围，不会绕过静默期。

### 13.2 去重与恢复

- 故障类事件按 `(主体类型, 主体, 事件)` 保存 `NotifyState`：`fingerprint`、
  `last_sent_at`、`suppressed_count` 与明细 `detail`。`run_failed` 的明细记录
  失败项 `(源 ref, 目标仓库, 目标 ref, 原因码)` 与运行级错误码，分两组：
  本次故障已通知过的（`known`）与尚未解决的（`outstanding`），规则见第 13.1 节。
  `fingerprint` 为 `known` 的 SHA-256，便于排查。
- 新的故障事件：没有状态，或出现 `known` 之外的失败项或错误时立即发送，
  当前未解决项并入 `known`，计数归零；属于 `known` 时，距 `last_sent_at`
  超过静默期（`notifications.quiet_hours`，默认 24 小时）才再次发送，消息附带
  "期间又发生 N 次"，否则只累加 `suppressed_count`。
- 只有确实写入了发件箱（至少一个启用的渠道订阅了该事件）才算已发送：没有渠道
  接收时状态照常更新，但 `last_sent_at` 记为从未发送、计数归零，不开始静默期，
  此时故障期间新增或启用的渠道在该故障下一次出现时即收到通知。已有渠道收到过的
  故障仍按静默期处理：状态按主体保存，不区分渠道。`worker_incompatible` 另记
  最近一次被拒绝的时间，用于判断 Worker 此后是否以受支持的版本访问过。
- 恢复事件只在该主体存在故障状态且未解决项清空时产生，立即进入发件箱，
  并删除该主体的全部状态。
- 变更类事件不去重。
- `credential_invalid` 的故障特征为凭据的 `secret_version`：同一密钥反复认证
  失败只通知一次（受静默期约束），换了密钥仍失效则立即通知。凭据恢复为
  `valid`、更换密钥或被删除时删除其状态，不发送恢复通知。

### 13.3 渠道与订阅

- `NotifyChannel` 属于一个团队（`team_id` 为空为平台渠道，见 `ADR-0021`）。
  类型：
  - `webhook`：POST JSON；配置了签名密钥时带 `X-Code-Syncer-Timestamp` 与
    `X-Code-Syncer-Signature: sha256=<hex>`（对 `<timestamp>.<body>` 做
    HMAC-SHA256）。
  - `wecom`（企业微信群机器人）、`dingtalk`（钉钉自定义机器人，可选加签）、
    `feishu`（飞书自定义机器人，可选签名校验）：使用各自的消息格式，
    按其返回的错误码判断成败。
  - 邮件（P1）不在本阶段实现。
- 渠道配置（地址与签名密钥）加密存储；接口返回 `url_hint` 与 `has_secret`，
  不返回明文。`url_hint` 只保留协议、主机与端口，路径以 `/…` 代替：路径、
  查询参数与用户信息都可能含有密钥（如飞书机器人的令牌在路径中）。
- 订阅属于渠道：每条订阅为"作业（空表示全团队）+ 事件列表"。渠道接收与其任一
  订阅匹配的事件。删除作业不删除订阅，界面显示该作业已删除。
- 凭据事件不属于某个作业，只发给全团队订阅；指定作业的订阅选择凭据事件时
  返回 `422`。
- 平台渠道（`team_id` 为空）由平台管理员在 `/admin/notify-channels` 管理，
  接口与团队渠道一致；订阅只能是全局的（不指定作业），事件只能是平台事件。
  平台事件只发给平台渠道，团队渠道收不到。
- 地址须满足 `ADR-0021` 的约束；白名单在保存渠道与每次发送时检查。

### 13.4 投递

- 发件箱（`NotifyOutbox`）一行对应一个渠道的一条通知。事件按当时的渠道与订阅
  展开为发件箱行，之后修改订阅不影响已生成的通知。
- 独立的通知线程每 5 秒检查一次：某渠道最早的待发通知已等待满聚合窗口
  （`notifications.batch_seconds`，默认 60 秒；`0` 表示不等待）时，把该渠道
  全部到期的待发通知合并为一条消息发送。合并后的消息超出渠道长度上限时截断，
  并注明省略的条数。
- 发送失败（网络错误、非 2xx、机器人返回错误码）按 1、2、4、8、16 分钟退避重试，
  共 5 次（连同首次共 6 次尝试），之后标记为放弃。尝试次数按通知各自计算：
  加入同一批次的新通知不继承其他通知已用的次数。渠道记录最近一次投递的时间与
  结果，供界面显示。
- 每条消息从建立连接到读完响应总共不超过 10 秒（`ADR-0021`；域名解析受系统
  解析器自身的超时约束）。地址无法解析等非网络错误同样按发送失败处理，
  不会让通知停留在待发状态。
- 长度上限按 UTF-8 字节计：企业微信 2000（其上限 2048），钉钉、飞书 18000，
  通用 Webhook 的 `text` 字段 60000。单条通知本身超长时截断并注明。
- 渠道被停用或删除后，其待发通知直接放弃。
- 消息文字为中文；指向作业、运行的链接由 `SERVER_URL` 生成（第 12.1 节），
  未配置时不带链接。
- 代理：HTTP 客户端读取 `HTTP_PROXY` / `HTTPS_PROXY` / `NO_PROXY`。
- "发送测试消息"同步发送一条测试通知并返回结果，不经过发件箱与聚合。

## 14. 配置版本与审计数据

（`ADR-0011`）

### 14.1 配置版本

- 作业的可执行配置（作业设置、远程仓库、规则、触发设置）规范化为 JSON 快照，
  包含规则 `id` 与凭据 `id`，不包含任何秘密。
- 保存时计算快照哈希；与当前版本相同则不产生新版本。
  不同则写入新的 `JobConfigRevision`（编号递增），并更新 `current_revision_id`。
- 运行在领取时绑定当前版本（第 9.3 节）；`RefResult.rule_key` 指向该版本中的
  规则，因此每个结果都能定位到具体配置条目。
- 作业类配置变更的操作审计，在 `before` / `after` 中记录版本号，不重复保存内容。
- 一个快照通常只有几 KB，且只在内容变化时产生，不会造成存储膨胀。

- 版本差异在前端计算：接口按编号返回任意版本的完整快照，界面取两个版本对比。

### 14.2 软删除

- 实体删除只设置 `deleted_at`，仓储层默认过滤已删除记录。
- 审计与运行记录通过 ID 引用实体，因此在实体删除后仍能显示其名称。

### 14.3 数据保留

（`REQ-AUD-07`）

| 数据 | 条件 | 默认保留期 | 配置项 |
| --- | --- | --- | --- |
| Ref 结果 | `action = noop` 且 `status` 不是 `failed` / `skipped`，或 `status = planned`（试运行） | 7 天 | `retention.unchanged_days` |
| Ref 结果 | `status = success` 且为实际变更 | 永久 | `retention.changed_days`（空表示永久） |
| Ref 结果 | `status ∈ failed / skipped` | 90 天 | `retention.failed_days` |
| 运行记录 | 仍有被保留的 Ref 结果，或被 Ref 当前状态引用（`RefState.last_run_id`） | 随引用方保留 | — |
| 运行记录 | 没有被保留的 Ref 结果且 `status = failed` | 90 天 | `retention.failed_days` |
| 运行记录 | 其余 | 7 天 | `retention.unchanged_days` |
| 执行日志 | `has_changes = true` | 1 年 | `retention.log_days` |
| 执行日志 | `has_changes = false` | 随运行记录删除 | — |
| 操作审计 | — | 1 年 | `retention.audit_days` |
| 通知发件箱 | 已发送或已放弃 | 7 天 | — |
| 配置版本 | 被保留的运行引用，或为当前版本 | 随引用方保留 | — |
| 配置版本 | 其余 | 与操作审计相同（1 年） | `retention.audit_days` |
| Ref 当前状态 | — | 不按时间清理，见第 14.4 节 | — |

- 保留期从 Ref 结果的 `scanned_at`（运行记录与日志从 `finished_at`，操作审计与
  配置版本从 `created_at`）起算。
  排队中与执行中的运行不清理。
- 失败与跳过的 Ref 结果不论 `action` 都按 90 天保留：目标仓库无法列出 ref 时，
  该目标的失败记为一条 `action = noop` 的结果。
- 运行被 Ref 当前状态引用时保留：没有变化的作业不产生新运行，它最近一次运行可能
  早已超过保留期，删除后当前状态将指向不存在的运行。这样保留的运行每个作业只有
  少数几条，其 Ref 结果仍按上表清理。
- 删除运行时一并删除它的触发记录与执行日志文件。`has_changes = true` 的运行在
  日志超过保留期后只删除日志文件，并清空 `log_path`。配置版本在既不是作业的
  当前版本、也不被任何剩余运行引用，且创建时间早于审计保留期时删除：
  版本历史可供查看与对比（`REQ-AUD-05`），审计记录也通过版本号引用它；
  版本号不重新编排。
- 后台循环在启动后不久执行一次清理，之后每天一次。清理按批次（每批 1000 行）
  删除并逐批提交，避免长事务；每次占用后台循环不超过 2 秒（截止时间在批次之间
  检查；单次查询过慢，或 Windows 上删除被其他进程占用的日志文件时重试，可能使
  一批超出），不推迟租约回收等其他工作。清理依次执行各步（各类 Ref 结果、运行、执行日志、操作审计、
  配置版本、通知发件箱），未完成时记住停下的步骤，之后的循环从该步继续，已完成的
  步骤在本轮中不再重复：单次查询就超过时间预算的一步不会让之后的步骤一直轮不到。
  数据库只用于删除，文件在对应记录删除并提交后再删除；删除文件失败只记录日志。
  清理出错时记录日志，10 分钟后从出错的步骤重试。
- 清理所用的查询都有索引支撑：Ref 结果按 `(status, scanned_at)` 与
  `(action, scanned_at)`，运行按 `finished_at` 与 `config_revision_id`，
  待过期的日志按 `has_changes = true` 且 `log_path` 非空的部分索引，
  Ref 当前状态按 `last_run_id`。
- 执行日志以 gzip 文件保存在 Server 数据目录下（`logs/<yyyy>/<mm>/<run_id>.log.gz`），
  数据库只保存路径与大小。`log_size` 是 Worker 上报的全部日志字节数，
  截断时大于实际保存的大小。
- 单次运行日志超过上限（`retention.log_max_mb`，默认 10 MiB）时，保留开头与结尾
  各一半，中间替换为截断标记，并设置 `log_truncated`。日志是逐段追加的：开头一半
  直接写入日志文件；之后的内容写入同目录下的尾部文件，尾部文件超过上限时只保留
  最后一半。运行结束（结果上报或租约回收）并提交后，把尾部追加到日志文件，
  超出上限时先写截断标记（含截去的字节数）；日志文件读写失败只记录日志，
  不影响运行结束。截断点尽量落在换行处。运行结束前读取日志时，返回开头、
  截断标记（如已截断）与当前尾部。
- 同一份日志的读取、追加、收尾与删除互斥（Server 是单实例，按文件路径的进程内
  锁即可，各处使用的日志存储对象共用）：否则读取可能在尾部文件被收尾删除的瞬间
  失败；Windows 上被打开的文件也不能改名或删除。其他进程（杀毒软件、备份）暂时
  占用文件时，Windows 上的改名与删除短暂重试（间隔 0.1 秒，共 20 次）。收尾合并后
  尾部文件仍被占用时，留下一个"已合并"标记：读取与再次收尾都不再使用这个尾部，
  再次收尾或删除日志时清理它。合并与写下标记之间失败（如磁盘写满）时，尾部仍可能
  显示两次。重试期间持有该日志的锁，每个文件最长约 2 秒并逐个累加（删除日志涉及
  四个文件，最长约 8 秒），期间对这份日志的其他操作等待；追加日志时持有运行的
  数据库锁，SQLite 上其他写操作随之等待。修剪尾部失败不影响追加，下次追加再试。

### 14.4 Ref 当前状态

（`REQ-AUD-08`、`ADR-0017`）

- `scanned_at` 是 Worker 读取两端 ref 的时刻（`ls-remote` 完成时），由 Worker 在
  结果中上报；同一次运行的记录共用这个时间。
- 非试运行的运行完成时，Server 在保存 Ref 结果的同一事务中更新 `RefState`：
  - 对本次每条 Ref 结果插入或更新对应的 `(target_remote_id, target_ref)` 行；
    `target_sha` 取运行后的目标 sha（成功时为 `new_sha`，否则为 `old_sha`）；
    成功的实际变更同时更新 `changed_at`。
  - 运行范围为全部 ref 且运行成功（没有失败项）时，即使本次没有任何 Ref 结果，
    该作业中本次没有扫描到的行（ref 已不存在，或不再被规则匹配）也标记为失效：`status = invalid`，
    `scanned_at` 与 `last_run_id` 记为发现失效的这次运行，其余字段保留最后的
    有效值。已失效的行在之后的运行中保持不变，因此 `scanned_at` 即失效时间；
    ref 重新出现时按普通结果覆盖，恢复为正常状态。行不会被删除。
  - 限定 ref 的运行、部分成功的运行只更新涉及的行，不标记失效：某个目标无法
    列出 ref 时，无法判断哪些行已经过时。
  - 运行级错误（例如无法访问源仓库）不产生 Ref 结果，也不改动当前状态。
- 查询接口按作业返回当前状态，可按目标仓库与结论（含 `invalid`）筛选，游标分页；
  `(job_id, status)` 上有组合索引。
- 不能用历史记录代替这张表：历史按保留期删除（无需同步的记录只保留 7 天），
  长期未运行的作业在历史中可能已没有任何记录；从历史中取每个 ref 的最新一条，
  代价也随运行次数增长，且无法按结论建索引。

### 14.5 操作审计查询

- 团队审计（`/teams/{team}/audit-logs`）只返回 `team_id` 为本团队的记录；
  平台审计（`/admin/audit-logs`）返回全部记录，可按团队筛选，或只看平台级记录。
- 两者都按时间倒序、游标分页，可按操作、对象类型、对象 ID、操作人与时间范围
  筛选。每条记录带操作人的用户名，操作人已删除时仍能解析。

## 15. API 概要

所有 API 都以 `/api/v1` 为前缀。错误响应结构统一为：

```json
{"error_code": "...", "message": "...", "details": {}, "request_id": "..."}
```

列表接口使用 `limit` + `cursor` 分页，返回 `items` 与 `next_cursor`。

作业的远程仓库与规则不单独提供子资源，而是作为作业文档的一部分整体提交（`POST` 创建、
`PUT` 替换）：一次保存只产生一个配置版本，不会出现远程仓库与规则不一致的中间状态。
已有远程仓库与规则通过 `id` 保留身份，规则用名称指定适用的目标仓库。

作业保存使用乐观并发控制，防止两人同时编辑时后保存者静默覆盖前者：

- 作业带有 `version` 计数器。保存使内容（含名称、启用状态）实际变化时加一；
  健康状态、重试次数等运行时状态的变化不计入。
- 读取与保存作业的响应都带 `ETag: "<version>"`，作业文档中也包含 `version`。
- `PUT` MUST 携带 `If-Match: "<version>"`：缺少时返回 `428`，
  版本已过期时返回 `412`（`VERSION_CONFLICT`），客户端应重新读取后再修改。
  `DELETE` 携带 `If-Match` 时同样校验，不携带时不校验。
- 版本校验与递增在同一条条件更新中完成，并发保存时只有一方成功。

| 范围 | 资源 |
| --- | --- |
| 认证 | `/auth/login`、`/auth/logout`、`/auth/password`、`/me` |
| 平台管理 | `/admin/teams`（含配额）、`/admin/teams/{team}/members`、`/admin/runs`、`/admin/users`（含 `POST /admin/users/{id}/password` 重置密码）、`/admin/zones`、`/admin/zone-flow-policies`、`/admin/git-servers`、`/admin/git-servers/{id}/team-access`、`/admin/workers`（含 `POST /admin/workers/{id}/token` 轮换 Token）、`/admin/audit-logs` |
| 团队 | `/teams/{team}/members`、`/credentials`、`/credential-inspections`、`/git-servers`（含本团队访问级别） |
| 作业 | `/teams/{team}/jobs`、`/jobs/{id}/webhook`（`GET` / `PUT` / `DELETE`，`POST /jobs/{id}/webhook/secret` 重新生成密钥）、`/jobs/{id}/revisions` |
| 触发 | `POST /teams/{team}/jobs/{id}/sync`（可选 `refs`）、`POST /teams/{team}/sync`（批量）、`POST /jobs/{id}/preview` 与 `POST /jobs/{id}/dry-run`（P1） |
| 运行 | `/teams/{team}/runs`、`/runs/{id}`、`/runs/{id}/results`（游标分页）、`/runs/{id}/log`、`POST /runs/{id}/cancel` |
| Ref 状态 | `/teams/{team}/jobs/{id}/refs`（游标分页，可按目标仓库与结论筛选） |
| 审计 | `/teams/{team}/changes`（变更历史，游标分页）、`/teams/{team}/audit-logs` |
| 通知 | `/teams/{team}/notify-channels`（订阅随渠道读写；`POST /notify-channels/{id}/test` 发送测试消息）、`/admin/notify-channels`（平台渠道，接口相同）、`/admin/notify-settings`（地址白名单） |
| Webhook 接收 | `POST /hooks/{provider}/{public_id}`（不在 `/api/v1` 下） |
| Worker | `/worker/v1/*`（见第 10 节） |

### 15.1 Web 界面

（`REQ-UI-01`、`REQ-UI-02`、`ADR-0009`）

- 界面是只调用上表 API 的单页应用，没有专用接口。使用 Element Plus 组件库，
  Pinia 管理会话与当前团队，Vue Router 管理路由。
- 构建产物输出到 `src/code_syncer/server/static/`（不入库），随 wheel 发布。
  Server 在 `/assets/*` 提供静态文件；其他不属于 API、Worker 协议、
  Webhook 接收与健康检查的 `GET` 请求返回 `index.html`，由前端路由处理。
  未构建前端时这些路径返回 `404`。
- 按功能分包（`REQ-UI-01`）：
  - 每个页面是一个懒加载的路由；页面中只有部分角色使用、或者在标签页里才显示的
    较大组件（例如作业的 Webhook 管理与配置历史）作为异步组件，打开时才加载。
  - Element Plus 按需引入：构建插件（`unplugin-vue-components` 的
    `ElementPlusResolver`）把模板中用到的组件及其样式引入到使用它的页面，
    多个页面共用的组件拆成共享包；不全量注册组件，也不引入全量样式。
    以函数调用的消息提示与确认框在入口中引入样式。组件文字的语言由根组件的
    `ConfigProvider` 设置。
  - 首次访问的范围是查看同步状态与手动触发所需的页面：登录、改密、总览、作业详情、
    运行列表与运行详情。构建后，`web/scripts/check-bundle.mjs` 读取 Vite 清单与
    构建时输出的"每个包包含哪些源模块"，对每个这类页面计算入口加该页面的
    静态依赖：其中出现团队配置（作业编辑、凭据、成员、操作审计）或平台管理的
    模块，或者 gzip 后的脚本与样式合计超过上限时，构建失败。
  - 实测（M3 首轮）：M2 每个页面的首次访问约 400–410 kB（gzip，脚本与样式合计），
    按需引入后为 112–256 kB，最大的是作业详情页（压缩前约 790 kB）。上限定为
    300 kB；超过时先把新增代码移出首次访问，确有必要再调高上限并更新这里的数值。
  - Server 升级后，旧版本按需加载的文件已不存在（文件名带内容哈希）。路由代码加载
    失败时重新加载当前页面以取得新版本（不跳到目标页，以免历史记录出错）；同一构建中
    同一目标在成功打开之前只自动重新加载一次，避免循环；
    异步组件使用错误组件，加载失败时不留空白。
  - 语言资源不按功能拆分：全部文字 gzip 后约 6 kB，其中团队配置与平台管理约 4 kB，
    拆分的收益小于维护成本。
- `index.html` 带内容安全策略：脚本、样式与连接只允许同源；Element Plus 使用
  行内样式，因此样式额外允许 `'unsafe-inline'`。`index.html` 不缓存，
  带内容哈希的静态文件长期缓存。这些静态文件在客户端支持时以 gzip 返回
  （1 kB 以上），省去反向代理的配置。接口不压缩：接口响应可能同时包含
  CSRF Token 与攻击者可影响的内容，压缩后的长度会泄露信息，Token 有被逐字节
  推测的风险（第 12.1 节）；`index.html` 很小，也不压缩。
- 会话使用登录接口设置的 Cookie；写请求带上登录时返回的 CSRF Token。
  需要修改密码的用户（`/me` 返回 `PASSWORD_CHANGE_REQUIRED`）只能进入改密页面。
- 文字（`REQ-UI-01`）：
  - 全部文字来自 vue-i18n 语言资源（`web/src/locales/`），M2 只有 `zh-CN`；
    ESLint 的 `no-raw-text` 规则禁止模板中直接写文字。
  - 错误提示按 `error_code` 查找文案（`errors.<CODE>`），找不到时显示 `message`。
  - 日期、时间与数字使用 `Intl` 按当前语言格式化，Element Plus 的组件文字随之切换。
  - 语言选择顺序：用户在本浏览器选过的语言、浏览器语言、默认 `zh-CN`；
    M2 不在服务端保存语言偏好。
- 角色：界面按当前团队中的角色（第 5.1 节）隐藏做不了的操作，
  例如观察者看不到编辑与触发按钮；权限仍以 Server 的判定为准，
  直接打开无权限的页面时显示无权限提示。
- 编辑作业：保存时带上打开编辑时的 `If-Match` 版本；返回 `VERSION_CONFLICT`
  时提示内容已被他人修改，由用户重新加载后再改，界面不自动合并。
- 凭据：
  - 服务器具备 API 能力且类型为 Token 时显示"启用 API 集成"开关，默认关闭
    （`ADR-0020`）。开启后提示需要 `api` 权限，并先检测
    （`/credential-inspections`），检测通过且具有 `api` 才能保存；关闭时不检测，
    提示 Git 传输所需的权限（`read_repository` 或 `write_repository`）。
  - 到期提醒（第 11.2 节）：开启 API 集成的凭据显示检测得到的到期时间与提醒
    阈值；其他凭据显示"到期提醒"开关，开启后填写到期日期与提醒阈值。凭据列表
    标出已开启提醒的凭据。
  - 已保存的凭据可以随时测试连接，结果按第 11.1 节写回凭据。
  - SSH 私钥凭据（第 8.9 节）：粘贴私钥，保存后显示公钥与指纹，可以复制；
    服务器未登记 SSH 地址时不能选择该类型。
  - 自动轮转（`REQ-SRV-07`，P1）实现前，界面不提供轮转设置。
- 通知（`REQ-NTF-02`、`REQ-NTF-03`）：团队的"通知"页面列出渠道及其最近投递结果，
  维护者可以新建、修改、停用、删除渠道，编辑订阅（全团队或指定作业 + 事件），
  并发送测试消息；渠道的地址与密钥只在填写时可见。平台管理中的"通知设置"维护
  地址白名单与平台渠道。
- 排队中的运行显示排队原因（第 10.5 节）。
- 平台管理（`REQ-UI-01`、`REQ-TEAM-02`）在 `/admin` 下，只对平台管理员显示：
  团队与成员、用户、网络区域与流向策略、Git 服务器与团队访问级别、Worker、
  全部运行的状态与全部操作审计。初始密码、重置的密码与 Worker Token
  只在生成时显示一次。平台管理员不是某个团队的成员时，看不到该团队的作业与凭据。
  Git 服务器表单可以填写 SSH 地址与主机密钥，保存后显示各主机密钥的指纹
  （第 8.9 节）。
- Worker 的在线状态按第 11.1 节的定义显示：最近 60 秒内访问过 Server。
  是否在线由 Server 按自己的时钟判定后随 Worker 列表返回，不依赖浏览器的时钟。

## 16. 技术栈与工程结构

（`ADR-0008`、`ADR-0009`）

| 部分 | 选型 |
| --- | --- |
| 语言 | Python ≥ 3.15，`uv` 管理依赖；Linux 离线安装包自带 Python 运行时，Windows 使用主机上的 Python（第 18.4 节） |
| Web 框架 | FastAPI + Pydantic |
| 持久化 | SQLAlchemy 2 + Alembic；默认 SQLite（WAL 模式），支持 PostgreSQL |
| Git | 系统 `git` CLI ≥ 2.32（LFS 扫描使用 `rev-list --filter=object:type`；Worker 启动时检查，不满足时拒绝启动）与 `git-lfs`（Worker 主机；Windows 上为 Git for Windows ≥ 2.48，含 git-lfs，见第 8.10 节） |
| 部署配置 | pydantic-settings（YAML 文件与环境变量，见第 17 节） |
| 前端 | Vue 3 + TypeScript + Vite，构建为静态 SPA，由 Server 托管 |
| 质量门禁 | `ruff format`、`ruff check`、`mypy --strict`、`pytest`、`markdownlint`；前端 `vue-tsc`、ESLint、Vitest |
| 交付 | 容器镜像；Linux 离线安装包（Python 运行时、依赖、前端静态资源、git-lfs）；Windows 离线安装包（依赖的 wheel、安装脚本、服务包装程序），见第 18 节 |

```text
src/code_syncer/
  core/      规则、计划、策略求值、Provider 抽象、协议模型（纯逻辑，无 IO）
  server/    API、领域服务、仓储、调度循环、通知、迁移
  worker/    领取循环、Git 执行器、探测器、凭据任务
web/         前端源码（Vue）
tests/       unit / integration（本地 git 仓库与假 Git 服务器）/ e2e
docs/        需求、设计、ADR
```

同一个发行包提供三个入口：`code-syncer server`、`code-syncer worker`、
`code-syncer all-in-one`；另有管理命令 `code-syncer admin ...`。

### 16.1 测试策略

- **单元测试**：模式匹配、计划计算、删除传播、快进判定、合并规则、策略求值、
  重试与健康状态、通知去重、权限矩阵。
- **集成测试**：使用本地 bare 仓库作为源和目标，覆盖真实的 fetch、push、
  `force-with-lease`、删除传播与镜像模式；用 `git http-backend`
  覆盖 HTTPS 认证；LFS 由测试内的最小 LFS 服务（批量接口与基本传输）经 HTTPS
  覆盖，SSH 上的 LFS 未经自动测试。
- **数据库**：同一套测试分别在 SQLite 与 PostgreSQL 上运行（PostgreSQL 由
  测试环境提供，每个测试使用独立数据库）。
- **分离部署测试**：Server 与 Worker 作为独立进程经原生 TLS 通信，同步数千个
  ref 与超过 Git `http.postBuffer` 的大包（分块传输）。
- **越权测试**：对每个团队级接口执行跨团队访问并断言返回 `404`。
- **兼容测试**：用 N-1 协议版本的 Worker 客户端跑通领取与上报。
- **端到端测试**：一体化启动后，验证从触发、领取、执行、审计到通知的完整链路。
- **平台**：同一套测试在 Linux 与 Windows 上运行（`REQ-NFR-01`）。只与某一平台
  有关的测试按平台跳过。Windows 上的测试仓库与 Worker 缓存一样使用 reftable；
  停止服务用 Ctrl+Break 代替 SIGTERM；SSH 测试使用默认 WSL 发行版中的 sshd
  （即使装有 Windows 自带的 OpenSSH 服务端；经 `/mnt` 访问测试仓库，WSL 中需要
  git ≥ 2.45 以读取 reftable，不改动主机），条件不满足时跳过并说明原因。
- **并行**：测试之间互不依赖，可以用 pytest-xdist 分进程并行运行。每个测试使用
  独立的数据库与临时目录，除 sshd 所需的系统目录外只写入各自的临时目录。
  测试启动的服务使用系统默认临时端口范围之下的端口（20000–32767），同一次运行的
  各测试进程分段选取，从段内随机位置开始并先确认可用：默认配置下系统不会自行分配
  这些端口，选定后到服务监听之前不会被同一次运行的其他测试进程占用；同一主机上
  同时进行多次运行时，端口冲突的概率很低。
- **密码散列**：在测试进程内运行 Server 的测试使用代价最低的 Argon2id 参数，以免
  散列占去约一半运行时间；生产参数由专门的测试覆盖，以子进程运行的 Server 也使用
  生产参数。

### 16.2 版本一的限制

- Server 是单实例，不做多副本高可用；Token 检测任务也依赖这一点保存在内存中。
  将来如需高可用，使用 PostgreSQL 并为后台循环增加领导者锁。
- 同一作业串行执行；不同作业推送同一目标仓库的不同 ref 可以并行。
- `all-in-one` 入口中 Server 与 Worker 共享进程环境变量。为通知设置的代理变量
  也会影响 Worker 的 Git 访问，必要时用 `NO_PROXY` 排除 Git 主机。
- Worker 协议全部是短轮询：领取每 2 秒一次，因此触发后最多延迟 2 秒才开始执行；
  取消请求随续租响应下发，最长要等一个续租周期（30 秒）。
  待评估的改进方向：增加一条由 Worker 发起的 SSE 下行通道，只传递信号
  （有任务可领、取消某个运行、保活），领取、续租、日志与结果仍是独立请求，
  租约不与连接存活绑定，并保留低频轮询兜底。展开前 MUST 重新评估是否有更好的
  方案并完善细节（代理缓冲与超时、多实例下的事件分发等），以新的 ADR 记录。
- Git 错误靠匹配报错文本归类，模式来自经验而非统计。后续另行设计采集机制：
  汇总 `UNKNOWN_ERROR` 的报错原文与重试结果，统计每个模式的命中次数与结果，
  据此集中调整分类。届时一并评估不依赖文本的信号来源，例如由 Worker 提供
  凭据助手，以 Git 的 `erase` 调用判定认证失败。

### 16.3 性能

（`REQ-NFR-03`）

规模模型：1000 个作业；单个源仓库 5000 个 ref 全部被规则匹配，同步到
2 个目标仓库；默认 5 分钟轮询。

开发约定：

- **Git 操作按仓库批量执行**：每个远程仓库一次 `ls-remote`，源仓库最多一次
  `fetch`（refspec 从标准输入传入），推送按批次进行，每批 500 个 ref。
  批次大小是权衡：每次推送有固定开销（认证、ref 通告、协商），批次越大次数越少；
  但一次推送整体失败时影响整批。首轮性能测试中，每批 100 个改为 500 个使大批量
  推送耗时减少约四分之一（`docs/perf/`）。`git push` 只能从命令行接收 ref，
  而 Windows 的整条命令行不超过 32767 个字符，因此批次同时受 ref 参数总长度
  限制：整条命令行（含 Git 路径、配置参数与远端地址）在 Windows 上不超过
  30000 个字符，其他平台不超过 256 KiB。同一上限也用于其他从命令行接收大量参数的
  Git 调用（`git lfs fetch` 的提交、`for-each-ref --contains`）。
  新增的逐 ref 处理 MUST 说明为什么不能批量。
- **数据库按运行批量读写**：Ref 结果批量插入；避免在循环中逐条查询（N+1）；
  调度与领取相关的查询要有索引支撑。
- **接口与界面分页**：运行列表、Ref 结果、变更历史都使用游标分页。

潜在热点及首轮性能测试（`docs/perf/2026-12-m2.md`）的结论：

| 位置 | 现状 | 风险 |
| --- | --- | --- |
| 快进判定 | 存在性一次批量检查；每对不同的 `(旧, 新)` 一个 `merge-base` 子进程 | 5000 个 ref 全部变化时约 4.5 s，可接受 |
| Ref 结果 | 每次运行为每个目标上的每个 ref 写一行，含"无变化"（`REQ-AUD-02`） | 5000 ref × 2 目标即每次运行 1 万行；"无变化"记录保留 7 天以限制总量 |
| Ref 当前状态 | 每次运行更新涉及的每一行 | 同样随 ref 数量线性增长；需按作业批量读取后批量写入 |
| 结果上报 | Worker 一次上报全部 Ref 结果 | 1 万条时 Server 写入 0.5–0.7 s |
| 轮询 | 每次轮询对源仓库执行完整的 `ls-remote` | 需要每秒约 3.3 次；4 个并发探测实测约 30 次/秒 |

性能测试：

- 测试代码放在 `tests/perf/`，不在默认的 `pytest` 中运行，需显式执行。
- 使用本地 Git 服务器生成指定数量的 ref 与作业，在 SQLite 与 PostgreSQL
  上分别测量：首次同步、无变化运行、少量 ref 变化、大量 ref 变化的耗时，
  调度延迟，数据库增长量，以及 Server 与 Worker 的 CPU 和内存占用。
- 结果记录在 `docs/perf/`，并据此在 `REQ-NFR-03` 中写入具体指标。

## 17. 部署配置

（`REQ-CFG-01`、`REQ-CFG-02`、`ADR-0016`）

### 17.1 来源与优先级

- 部署配置由一个配置模型定义，使用 pydantic-settings 从以下来源读取，
  优先级从高到低：命令行参数、环境变量、YAML 配置文件、默认值。
  各来源按配置项逐项合并，例如文件中写了 `server.tls.cert`、
  环境变量中写了 `server.tls.key`，两者都生效。
- 配置文件由 `--config` 或环境变量 `CODE_SYNCER_CONFIG` 指定，未指定时不读取文件。
  指定的文件不存在、不是 YAML 映射、含未知配置项或非法值时，拒绝启动并指出
  出错的配置项路径。
- 配置只在启动时读取，修改后需要重启。

### 17.2 环境变量映射

- 环境变量名 = `CODE_SYNCER_` + 配置项路径转大写，层级之间用 `__`（双下划线）
  连接。例如 `server.tls.cert` 对应 `CODE_SYNCER_SERVER__TLS__CERT`，
  `master_key` 对应 `CODE_SYNCER_MASTER_KEY`。配置项名自身只含单下划线，
  因此映射可逆、无歧义。
- 列表类配置项在环境变量中写为逗号分隔的字符串，`[]` 表示空列表。
- 值为空字符串的环境变量视为未设置。
- 以 `CODE_SYNCER_` 开头、但不对应任何配置项的环境变量在启动时告警并忽略，
  以便发现拼写错误或已改名的变量。下列变量不属于配置，不告警：
  `CODE_SYNCER_CONFIG`，以及 Worker 传给 Git 子进程的
  `CODE_SYNCER_GIT_USERNAME` / `CODE_SYNCER_GIT_PASSWORD`。

### 17.3 敏感配置

- `master_key` 与 `worker.token` 没有命令行参数。
- 它们各有 `*_file` 形式（`master_key_file`、`worker.token_file`），
  从文件读取并去掉首尾空白。两种形式同时配置时拒绝启动。

### 17.4 配置项

| 配置项 | 默认值 | 命令行参数 | 说明 |
| --- | --- | --- | --- |
| `data_dir` | `./data` | `--data-dir` | Server 数据目录（SQLite、日志、内置 Worker 缓存） |
| `master_key` / `master_key_file` | 空 | 无 | 32 字节随机数的 base64；Server 必填 |
| `database.url` | 数据目录下的 SQLite | 无 | SQLAlchemy 数据库地址 |
| `server.host` | `127.0.0.1` | `--host` | 监听地址 |
| `server.port` | `8080` | `--port` | 监听端口 |
| `server.url` | 空 | `--server-url` | 见第 12.1 节 |
| `server.trusted_proxies` | `[127.0.0.1, ::1]` | 无 | 见第 12.1 节 |
| `server.hsts_max_age` | `2592000` | 无 | 见第 12.1 节 |
| `server.tls.cert` / `server.tls.key` | 空 | `--tls-cert` / `--tls-key` | 见第 12.2 节 |
| `worker.server_url` | 空 | `--server-url` | 独立 Worker 必填，见第 12.3 节 |
| `worker.token` / `worker.token_file` | 空 | 无 | 独立 Worker 必填 |
| `worker.cache_dir` | `./cache` | `--cache-dir` | 独立 Worker 的仓库缓存目录 |
| `worker.concurrency` | `4` | `--concurrency` | 最大并发运行数 |
| `worker.tls.verify` | `ca` | `--tls-verify` | 见第 12.3 节 |
| `worker.tls.ca_file` | 空 | `--ca-file` | 见第 12.3 节 |
| `worker.tls.insecure_ack` | 空 | 无 | 见第 12.3 节；刻意不提供命令行参数 |
| `server.scheduling.lease_seconds` | `90` | 无 | 运行租约时长（30–3600 秒），见第 9.3 节；Worker 每三分之一租约续租一次 |
| `server.scheduling.retry_max_attempts` | `3` | 无 | 可重试失败的自动重试次数上限（0–10，0 表示不自动重试），见第 9.4 节 |
| `server.scheduling.retry_base_seconds` | `10` | 无 | 重试退避的基数（1–3600 秒），第 n 次重试等待基数 × 2^(n-1) |
| `retention.unchanged_days` | `7` | 无 | 见第 14.3 节；以下保留期均为正整数天数 |
| `retention.failed_days` | `90` | 无 | 见第 14.3 节 |
| `retention.changed_days` | 空 | 无 | 见第 14.3 节；空表示永久保留 |
| `retention.log_days` | `365` | 无 | 见第 14.3 节 |
| `retention.audit_days` | `365` | 无 | 见第 14.3 节 |
| `retention.log_max_mb` | `10` | 无 | 单次运行执行日志的上限（MiB，1–100），见第 14.3 节 |
| `notifications.quiet_hours` | `24` | 无 | 故障通知的静默期（小时，1–168），见第 13.2 节 |
| `notifications.batch_seconds` | `60` | 无 | 每个渠道的聚合窗口（秒，0–600），见第 13.4 节 |

- `server` 与 `all-in-one` 读取顶层、`server.*` 与 `retention.*`；独立 Worker 读取 `worker.*`。
  同一个文件可以同时包含两部分，各入口忽略与自己无关的部分。
- `all-in-one` 的内置 Worker 不读取 `worker.*`：它连接本机地址（第 10.1 节），
  缓存放在数据目录下。

## 18. 交付与安装

（`REQ-NFR-01`、`ADR-0024`、`ADR-0027`）

### 18.1 离线安装包（Linux）

每个架构（`x86_64`、`aarch64`）一个 `code-syncer-<版本>-linux-<架构>.tar.gz`，
附 `SHA256SUMS`。解压后的目录：

| 路径 | 内容 |
| --- | --- |
| `bin/code-syncer` | 入口脚本：把 `libexec` 放在 `PATH` 最前，以 `-I` 运行自带 Python 的 `code_syncer` |
| `python/` | CPython 3.15（python-build-standalone），已装入全部依赖与 `code_syncer` |
| `libexec/git-lfs` | git-lfs 官方二进制 |
| `systemd/` | `code-syncer-server`、`code-syncer-worker`、`code-syncer-all-in-one` 三个单元 |
| `config.example.yaml` | 示例配置 |
| `install.sh` | 安装脚本 |
| `licenses/` | Python 运行时及其静态链接的库（OpenSSL、SQLite 等）与 git-lfs 的许可证；Python 依赖的许可证在各自的 `dist-info` 中 |

- 主机要求：Linux，glibc ≥ 2.28；运行 Worker（含一体化）的主机安装 git ≥ 2.32
  与 OpenSSH 客户端（发行版软件包）。
- 安装包中的文件不可被组或其他用户写入；构建可复现（文件按名排序、时间取最后
  一次提交、标准库与依赖的字节码预先编译并按源码哈希校验、不记录构建路径与
  时间）。
- `install.sh`（root 运行，可重复执行，也可从已安装的版本目录运行）：
  - 复制到 `/opt/code-syncer/releases/<版本>`（属主 root，组与其他用户不可写，
    同版本重装时先移开旧目录再换入），`/opt/code-syncer/current` 指向它；
  - 不受 root 的 umask 影响，服务用户总能读取安装的文件；
  - 创建系统用户与同名组 `code-syncer`（已存在时沿用，并确保用户属于该组）；
  - 主机角色（`server` 或 `worker`）在首次安装时记入 `/etc/code-syncer/role`，
    之后的安装沿用；与记录不符的 `--worker` / `--server`、无效的角色记录，以及
    仍有 `master_key` 的 `worker` 主机均被拒绝；
  - `current` 指向更新的版本时拒绝安装（不支持降级）；
  - `/etc/code-syncer`（`root:code-syncer`，`0750`）下不存在时创建
    `config.yaml`（来自示例）与 `master_key`（32 字节随机数的 base64，`0640`）；
    已存在的文件不覆盖；
  - 按角色创建 `/var/lib/code-syncer` 或 `/var/cache/code-syncer`；
  - 安装 systemd 单元并 `daemon-reload`，不启用、不启动；
  - `worker` 角色（`--worker`）用于独立 Worker 主机：不创建主密钥（Worker 不持有
    主密钥）。主密钥对服务组可读，因此不在同一主机上同时运行 Server 与独立
    Worker 单元（需要时用一体化）；
  - 选项 `--no-systemd` 跳过单元（如容器内或非 systemd 主机）。
- 单元以 `code-syncer` 用户运行，配置为 `/etc/code-syncer/config.yaml`，数据目录
  `/var/lib/code-syncer`（`StateDirectory`），独立 Worker 的缓存
  `/var/cache/code-syncer`（`CacheDirectory`）。启用 `NoNewPrivileges`、
  `ProtectSystem=strict`、`ProtectHome`、`PrivateTmp` 等加固。一体化单元与
  Server、Worker 单元互斥（`Conflicts`）。
- 服务进程把 SIGTERM（`systemctl stop`、`docker stop`）当作 Ctrl+C 处理，Worker
  按第 9.3 节停止；一体化先停止内置 Worker 并等它报告被中断的运行（至多约 15
  秒），再停止 Server；Worker 与一体化单元的 `TimeoutStopSec` 为 90 秒，并设置
  `KillMode=mixed`：systemd 只向服务进程发送 SIGTERM，Git 进程由 Worker 自己
  结束，否则被 systemd 直接终止的 Git 会让运行记为普通的 Git 失败，而不是
  被中断。
- 升级：运行新版本的 `install.sh` 后重启服务；数据库迁移在启动时执行。不支持
  降级，升级前备份数据目录（或 PostgreSQL 数据库）。旧版本目录不自动删除。

### 18.2 容器镜像

- 基于 `python:3.15-slim-trixie`（基础镜像按标签与摘要固定）；git、git-lfs、
  OpenSSH 客户端来自 Debian 软件源；以 UID 10001 运行；`/data` 为数据目录卷；
  暴露 8080；健康检查访问环境变量 `HEALTHCHECK_URL`（默认
  `http://127.0.0.1:8080/healthz`，改端口或启用原生 TLS 时相应设置；运行独立
  Worker 时用 `--no-healthcheck`）。
- 入口经 `tini` 启动，回收停止的运行留下的子进程并转发 SIGTERM；停止时给足时间
  （`docker stop --time 60`）。
- 默认命令 `all-in-one --data-dir /data --host 0.0.0.0`；主密钥通过
  `CODE_SYNCER_MASTER_KEY_FILE` 指向挂载的机密文件。
- 离线环境用 `docker save` 导出、`docker load` 导入。

### 18.3 构建与验证

- `packaging/build.sh` 在开发容器中运行：构建前端与 wheel，按 `uv.lock` 导出带
  哈希的依赖清单，下载并校验 `packaging/versions.env` 中固定版本与 SHA-256 的
  Python 运行时与 git-lfs，用 `uv pip install --target` 按目标架构的
  manylinux_2_28 安装依赖，打包两种架构，输出到 `dist/`。Windows 安装包同时
  构建：依赖清单中的环境条件按 Windows 判断后（pip 按构建机判断，会漏掉只在
  Windows 上需要的依赖；对 3.15.0 至 3.15.99 答案不一、或依赖 Windows 版本号的
  条件使构建失败），以固定版本的 pip 下载 `win_amd64` 的 wheel（校验哈希），加上
  校验过的 Shawl，打成文件按名排序、时间取最后一次提交的 zip（`WINDOWS=0`
  跳过）。
- `packaging/smoke.sh` 在断网容器中验证每个安装包（Rocky Linux 8 与 Debian 13，
  两种架构）：在严格的 umask 下运行 `install.sh --no-systemd`，检查重复安装、
  角色与降级保护、文件权限，以 `code-syncer` 用户启动一体化服务，检查
  `/healthz`、初始管理员登录、内置 Worker 上线、`git lfs version`，以及 SIGTERM
  后正常退出。

### 18.4 Windows 离线安装包

（`ADR-0027`、`ADR-0026`）

`code-syncer-<版本>-windows-x86_64.zip`，附 `SHA256SUMS`，只有 x86_64，在
Linux 的构建环境中与 Linux 安装包一同构建（版本与哈希同样固定在
`packaging/versions.env`）：

| 路径 | 内容 |
| --- | --- |
| `wheels/` | `code_syncer` 与全部依赖的 wheel（适用于 CPython 3.15 `win_amd64`，含 `abi3` 与纯 Python），按 `uv.lock` 导出的带哈希依赖清单 |
| `bin/shawl.exe` | 服务包装程序 Shawl |
| `config.example.yaml` | 示例配置 |
| `install.ps1` | 安装脚本 |
| `licenses/` | Shawl 的许可证；Python 依赖的许可证在各自的 `dist-info` 中 |

- 主机要求：Windows 10 及以上或 Windows Server 2019 及以上，x86_64；Python 3.15
  x86_64（CPython 正式版、标准构建，为所有用户安装，不在用户目录下，如 python.org
  安装程序选择"Install for all users"；也可用 `-Python` 指定）；运行 Worker（含
  一体化）时需要 Git for Windows ≥ 2.48 x86_64，含 git-lfs：`worker` 角色与
  `-Service worker|all-in-one` 时缺少即拒绝，`server` 角色只提示。
  断网主机上，python.org 安装程序的每个 MSI 要等约两分钟（Windows 检查签名证书
  是否吊销，联网失败后才继续），只选需要的组件可以缩短安装时间。
- `install.ps1`（管理员运行，兼容 Windows PowerShell 5.1，可重复执行；以
  `-InstallRoot` 与 `-DataRoot` 指定目录且不注册服务时可不提升权限试装，此时
  安装者自己保留访问权限）：
  - 检查系统版本与架构、Python 与 Git，不符合时拒绝安装，指出缺少什么、要求的
    版本与获取方式；
  - 在 `C:\Program Files\code-syncer\releases\<版本>` 用主机上的 Python 创建
    虚拟环境，从 `wheels/` 离线安装（`--no-index`、校验哈希），`current` 是
    指向它的目录联接；控制台入口 `bin\code-syncer.exe` 在安装时用虚拟环境中
    pip 自带的 distlib 生成，以隔离模式（`-I`）运行该虚拟环境中的 Python（不用
    `.cmd`：cmd 在每次 Ctrl+C 后会询问"终止批处理作业"）；
  - 主机角色、降级保护、示例配置与主密钥的处理与 `install.sh` 相同（示例配置中的
    默认数据目录换成实际的 `-DataRoot`；先设好访问控制列表再写主密钥），配置与数据
    在 `C:\ProgramData\code-syncer`（`config.yaml`、`master_key`、`data\`、
    `cache\`、`logs\`（服务日志）、`role`）；
  - 设置 `C:\ProgramData\code-syncer` 的访问控制列表：不继承上级目录，
    `SYSTEM` 与 `Administrators` 完全控制；注册服务时加入服务账户的授权（对配置
    只读、对 `data\` 与 `cache\` 可写、可读 `master_key`），之后再次运行时保持；
  - `-Service <server|worker|all-in-one>` 可选：用 Shawl 注册名为 `code-syncer`
    的服务，以虚拟服务账户 `NT SERVICE\code-syncer` 运行，启动类型为手动、
    不启动；异常退出后 5 秒重启。Shawl 经 `current` 启动虚拟环境中的
    `python.exe -I -m code_syncer`，工作目录为数据目录，日志写入 `logs\`；
    以 `--kill-process-tree` 运行，超时后的强制结束经 Job Object 到达虚拟环境
    `python.exe` 启动的真正解释器及其 Git。
- 服务停止时 Shawl 向服务进程发送 Ctrl+C，Worker 与一体化等待至多 90 秒、
  Server 30 秒后强制结束；之后的行为与 Linux 的 SIGTERM 相同（第 9.3 节）。
  系统关机给服务的时间可能不足以上报被中断的运行，由租约过期回收。
- 不注册服务时，以管理员身份在控制台运行 `bin\code-syncer.exe`；Ctrl+C 与
  Ctrl+Break 都按停止处理。
- 升级：运行新版本的 `install.ps1` 后重启服务；重装同一版本前先停止本安装的服务
  （运行中的服务占用着该版本的文件），带 `-Service` 重新注册前先停止同名服务。不支持降级，旧版本目录不自动删除。虚拟环境中
  pip 生成的启动器指向安装时的临时目录，安装脚本删除它们，只留解释器。
  主机上的 Python 被卸载或换成其他次版本时，重新运行安装脚本。
- 验证：冒烟测试 `packaging/smoke-windows.ps1` 以管理员身份在干净的 Windows 上
  检查：缺少 Python 或 Git 时拒绝安装并给出指引（`-SkipDeps` 时跳过）；带 `-Service all-in-one` 安装后
  服务以虚拟服务账户、手动启动、经 `current` 运行，访问控制列表正确，
  `bin\code-syncer.exe` 可运行；启动服务后 `/healthz`、初始管理员登录、内置 Worker
  上线；停止服务时内置 Worker 先于 Server 停止，日志中没有异常；服务账户无法写入
  数据库时启动失败并给出修复命令，修复后服务正常启动（第 18.5 节）；服务进程被
  结束后由 Shawl 重新启动；服务运行时安装下一版本，重启服务后运行新版本；重复
  安装后访问控制列表不变，降级被拒绝。
  运行环境：
  - 发布前：在断网的沙盒中完整运行，从安装 Python 与 Git 开始。
  - 开发期间：可用联网的沙盒（`smoke-windows-online.wsb`）。断网时 python.org
    安装程序的每个 MSI 都要等约两分钟，联网后几秒即可。
  - 已装好 Python 3.15 与 Git 的环境（如虚拟机快照）：以 `-SkipDeps` 运行，跳过
    缺少依赖时的拒绝检查与依赖安装，改为确认两者已可用，其余检查不变。
    `packaging/smoke-vmware.sh` 在 VMware Workstation 的虚拟机中执行：恢复快照、
    复制安装包、以虚拟机的管理员运行冒烟测试、取回日志并关机。

### 18.5 运行方式切换与访问权限

（`REQ-NFR-01`、`ADR-0028`）

服务以专用账户运行（Linux 的 `code-syncer` 用户，Windows 的
`NT SERVICE\code-syncer`），直接运行时则是执行命令的账户。两者交替时，一方
留下的文件另一方可能无法访问：

- Linux 上以 root 直接运行（含 `migrate` 与 `admin reset-password`）时，新建的
  数据库、执行日志与缓存属于 root，之后服务无法写入；编辑器以 root 保存的
  `config.yaml` 可能只有 root 能读。以普通账户直接运行时读不到配置与主密钥。
- Windows 上目录继承访问控制列表，管理员直接运行时新建的文件服务同样可以访问，
  属主不同由 `safe.directory` 处理（第 8.6 节）；未提升权限的控制台进不了数据
  根目录，读不到配置与主密钥。私钥文件只授权运行账户（第 8.10 节），崩溃后留下
  的这类文件另一方无法删除，只记警告，不影响启动。

**启动检查**：`server`、`all-in-one`、`worker`、`migrate` 与 `admin
reset-password` 在打开数据库之前检查运行账户的访问，只检查开销固定的位置，
不遍历缓存中的全部对象：

- 可读：配置文件，以及以文件给出的主密钥、Worker 令牌、TLS 证书与私钥；
- 可写：SQLite 数据库文件、其 `-wal`、`-shm`、`-journal` 文件及所在目录；
  `server` 与一体化还有数据目录、执行日志目录及其下的年、月目录（`migrate` 与
  `admin reset-password` 只用到数据库）；Worker（含一体化的内置 Worker）还有
  缓存目录、其中的仓库目录（`<作业>.git`）与临时目录（`tmp`），以及仓库目录
  中的直接条目（Windows 上只到仓库目录：要在目录中创建文件才能检查，且其下
  继承同样的访问控制列表）。缓存目录中的其他条目（`lost+found`、其他账户的
  目录）不检查。

路径本身无法查看（例如所在目录不可进入）时按无法访问处理，而不是当作不存在。
POSIX 上按运行账户的实际权限判断（`os.access`）；Windows 上 `os.access` 不反映
访问控制列表，以实际打开文件、在目录中创建并删除临时文件的方式检查，开销与
仓库数量成正比。缓存目录不必由 Worker 独占：其他账户可读写不算问题，只有运行
账户自己无法访问才算。

检查不通过时启动失败（退出码 2），输出至多 10 个有问题的路径（含属主与需要的
访问）、当前账户，以及两种出路：服务失败时，以 root 或管理员运行
`code-syncer repair-permissions --config <配置文件>`；在控制台中失败时，改以服务
账户或 root 运行（Windows 上以管理员身份运行）。

Linux 上以 root 直接运行、而数据目录属于其他账户时，启动时记一条警告：此次
新建的文件将属于 root，之后服务可能无法启动；建议以该账户运行
（`sudo -u code-syncer …`），或事后运行修复命令。

**修复命令** `code-syncer repair-permissions [--config] [--user] [--yes]`：

- 需要 root 或管理员；否则说明需要提升权限并退出。
- 目标账户：Linux 默认 `code-syncer` 用户，Windows 默认
  `NT SERVICE\code-syncer`；`--user` 可指定其他账户。目标账户在任何修改之前
  解析，不存在时拒绝（默认的虚拟服务账户只在服务注册后存在）。
- 只处理配置（或 `--data-dir`、`--cache-dir`）中写明的数据目录与缓存目录：
  默认值是相对于当前目录的路径，整棵目录树都会被修改。文件系统的根目录、系统
  目录（如 `/var/lib`、`/etc`、`C:\ProgramData`）与当前用户的主目录被拒绝。另外
  处理启动检查涉及的 SQLite 数据库文件（无论 `database.url` 把它放在哪里），只处理
  这些文件本身；数据库在这些目录之外时，所在目录的访问需自行确认。
- 先列出将要做的修改（每类的数量与示例路径），交互运行时询问确认，`--yes` 跳过
  询问；非交互运行且没有 `--yes` 时只列出、不修改。
- Linux：数据目录与缓存目录及其下全部条目的属主与组改为目标账户与其主组。执行时
  重新遍历，经目录句柄修改、不跟随符号链接（`fwalk`），计划之后才换进来的链接
  也不会把修改引到别处；有多个硬链接的文件不修改（另一个名字可能在任何地方）；
  执行中消失的文件跳过。配置文件与以文件给出的密钥：只在目标账户（含其附加组）
  读不到时，组改为目标账户的主组并加上组可读，经文件句柄修改
  （`O_NOFOLLOW`）；符号链接不修改。
- Windows：需要 `--config`，它所在的目录即数据根目录（安装包的约定），不能是
  驱动器根目录或系统目录。只把 `install.ps1` 在其中创建的条目（`config.yaml`、
  `master_key`、`role`、`data`、`cache`、`logs`）恢复为继承访问控制列表
  （`icacls /reset`，目录带 `/T`）；不属于这些条目的已配置目录（在根目录之内
  或之外）只恢复其中的条目，
  目录本身保留自己的访问控制列表；这些条目之外的数据库文件恢复后单独授予写入。
  `icacls /T` 会跟随符号链接与目录联接，因此这些位置中有链接时拒绝修复并列出
  它们，执行前再检查一次（把数据目录以联接移到其他磁盘的部署需自行修复）。
  不用 `/C`：带它时 `icacls` 跳过无法修改的文件仍返回成功。
  恢复会去掉 `install.ps1` 对数据、缓存与日志目录的单独
  授权，随后重新授予目标账户对根目录可读、对这些目录与已配置目录可写（第 18.4
  节），无论配置是否写明它们。Windows 上不比较现有的访问控制列表，每次都列出并
  重新应用这两类修改。
- 某项修改失败时报告失败的项并以非零退出。
