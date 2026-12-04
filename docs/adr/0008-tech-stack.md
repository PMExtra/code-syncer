# ADR-0008 Python + SQLite 优先，仅 Server 访问数据库

- 状态：已接受
- 日期：2026-11-12

## 背景

团队熟悉 Python；内部区域通常无法访问互联网，部署依赖越少越好；
Worker 可能部署在多台中继机上。

## 决策

- Python ≥ 3.12 + FastAPI + SQLAlchemy 2 + Alembic，使用 `uv` 管理依赖。
- 默认使用 SQLite（WAL 模式），同时支持 PostgreSQL。不引入 Redis 或外部队列，
  队列与租约都由数据库实现。
- **只有 Server 访问数据库**；Worker 通过 HTTP 协议与 Server 交互。因此即使
  使用 SQLite，也可以有多台 Worker。
- Git 操作调用系统 `git` CLI，不使用 libgit2 或纯 Python 实现，以获得完整的
  协议、认证与 LFS 兼容性。
- 前端构建为静态 SPA，由 Server 托管；框架见 ADR-0009。
- 单一 Python 发行包，提供 `server`、`worker`、`all-in-one` 三个入口；
  `core` 包保持无 IO，供两端共享。

## 放弃的方案

- Worker 直连数据库：会让 SQLite 无法支持多 Worker，并且需要把数据库凭据和
  主密钥分发到中继机上。
- 使用 Celery、Redis 等外部队列：增加部署依赖，任务语义也要和审计数据分开维护。
- GitPython、dulwich 等库：对认证、协议 v2、LFS 的支持不如 git CLI 完整。

## 影响

- 单实例 Server 是 V1 的可用性边界。
- 离线安装包需要包含 wheel 依赖与前端静态资源，并要求中继机预装 `git`。
