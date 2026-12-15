# 架构决策记录（ADR）

每份 ADR 记录一个重要取舍：背景、决策、放弃的方案以及影响。
已合入 `main` 的 ADR 不再修改结论；如需推翻，新建一份 ADR，并将旧 ADR 的状态
改为"已被 ADR-XXXX 取代"。尚未合入 `main` 的 ADR 可以直接修改。

## 索引

| 编号 | 标题 | 状态 |
| --- | --- | --- |
| [ADR-0001](./0001-restart-and-doc-structure.md) | 项目重启与文档结构 | 已接受 |
| [ADR-0002](./0002-relay-topology.md) | 双连通中继机拓扑与出站式 Worker | 已接受 |
| [ADR-0003](./0003-team-isolation.md) | 单实例多团队隔离模型 | 已接受 |
| [ADR-0004](./0004-provider-abstraction.md) | Git 传输与平台能力分层的 Provider 抽象 | 已接受 |
| [ADR-0005](./0005-refspec-rules.md) | 规则采用 refspec 风格映射，镜像模式为规则预设 | 已接受 |
| [ADR-0006](./0006-execution-model.md) | 作业级串行、触发合并与租约式领取 | 已接受 |
| [ADR-0007](./0007-credential-delivery.md) | 凭据集中加密，按运行下发给 Worker | 已接受 |
| [ADR-0008](./0008-tech-stack.md) | Python + SQLite 优先，仅 Server 访问数据库 | 已接受 |
| [ADR-0009](./0009-vue-frontend.md) | 前端采用 Vue 3 | 已接受 |
| [ADR-0010](./0010-zone-flow-policy.md) | 区域流向策略 | 已接受 |
| [ADR-0011](./0011-config-revision-and-audit-retention.md) | 配置版本化、软删除与分级数据保留 | 已接受 |
| [ADR-0012](./0012-credential-inspection-and-rotation.md) | 凭据检测与轮转由 Worker 执行 | 已接受 |
| [ADR-0013](./0013-plain-http-git-servers.md) | 允许按 Git 服务器登记明文 HTTP 地址 | 已接受 |
| [ADR-0014](./0014-server-url-native-tls-and-proxies.md) | Server 访问地址、原生 TLS 与反向代理 | 已接受 |
| [ADR-0015](./0015-worker-tls-verification-and-private-ca.md) | Worker 证书校验模式与内置私有 CA | 已接受 |
| [ADR-0016](./0016-unified-deployment-config.md) | 统一的部署配置：YAML 文件与环境变量映射 | 已接受 |
| [ADR-0017](./0017-ref-state-and-history.md) | Ref 当前状态与逐条历史记录 | 已接受 |
| [ADR-0018](./0018-git-error-classification.md) | Git 错误归类：只识别确定的报错，其余记为未知 | 已接受 |
| [ADR-0019](./0019-source-side-access.md) | 源端同样受访问级别约束 | 已接受 |
| [ADR-0020](./0020-api-integration-per-credential.md) | 平台类型与"启用 API 集成"解耦 | 已接受 |
| [ADR-0021](./0021-notification-delivery.md) | 通知的投递与地址白名单 | 已接受 |
| [ADR-0022](./0022-ssh-transport.md) | SSH 传输 | 已接受 |
| [ADR-0023](./0023-lfs-sync.md) | LFS 对象同步 | 已接受 |
| [ADR-0024](./0024-packaging.md) | 交付：离线安装包与容器镜像 | 已接受 |
| [ADR-0025](./0025-windows-git-environment.md) | Windows 上的 Git 运行环境 | 已接受 |
| [ADR-0026](./0026-windows-cancel-and-stop.md) | Windows 上的取消与停止 | 已接受 |
| [ADR-0027](./0027-windows-delivery.md) | Windows 交付：离线安装包、可选服务与文件保护 | 已接受 |
| [ADR-0028](./0028-mode-switch-access.md) | 运行方式切换时的访问权限：启动检查与确认后修复 | 已接受 |

## 模板

新建 ADR 时复制以下结构，文件名为 `NNNN-short-title.md`：

```markdown
# ADR-NNNN 标题

- 状态：提议 / 已接受 / 已被 ADR-XXXX 取代
- 日期：YYYY-MM-DD

## 背景

## 决策

## 放弃的方案

## 影响
```
