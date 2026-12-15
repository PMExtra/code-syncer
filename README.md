# Code Syncer

Code Syncer 是一个自托管的 Git 同步中继平台。它运行在能够同时连通内部区域与
外部区域的中继机上，帮助多个团队在无法直接互通的 Git 服务之间，
可控、可审计地同步代码。

## 核心能力

- 支持 GitLab 与标准 Git（HTTPS / SSH），并预留扩展其他平台的抽象。
- 同步作业：一个源仓库同步到多个目标仓库，支持镜像模式和 refspec 风格的映射规则。
- 触发方式：手动、轮询（源端变化时才同步）、GitLab Webhook、定期校准。
- 团队隔离：凭据、作业、审计按团队隔离，平台统一管理 Git 服务器与中继机。
- 流向管控：平台管理员按网络区域与服务器访问级别控制代码能流向哪里。
- 审计：每次同步都能回答"做了什么、为什么没做成、最终改了什么"。

## 文档

- [产品需求](./docs/requirements.md)
- [技术设计](./docs/design.md)（含网络拓扑图）
- [架构决策记录](./docs/adr/README.md)

## 当前状态

项目已经重启（见 [ADR-0001](./docs/adr/0001-restart-and-doc-structure.md)），第一版归档在
`archive/v1` 分支。正在实现 M1 纵向切片：一体化部署、本地登录、HTTPS Token 凭据、
映射规则、手动触发、配置版本与 Ref 结果，以及最小 REST API。

## 安装

离线安装包与容器镜像的内容、主机要求与升级方式见
[技术设计第 18 节](./docs/design.md#18-交付与安装)与
[ADR-0024](./docs/adr/0024-packaging.md)。安装包解压后以 root 运行：

```sh
./install.sh
systemctl enable --now code-syncer-all-in-one   # 或 code-syncer-server / code-syncer-worker
```

构建安装包（在开发容器中，需要访问互联网下载固定版本的 Python 运行时与 git-lfs）：

```sh
packaging/build.sh        # 输出到 dist/
packaging/smoke.sh        # 在断网容器中验证（在宿主机运行，需要 Docker）
```

## 开发

需要 Python ≥ 3.15、[uv](https://docs.astral.sh/uv/) 与 `git` ≥ 2.32。
工具与依赖默认使用最新的稳定版或 LTS 版本；停留在旧版本时在此注明原因
（例如 TypeScript 停在 6.x，因为 `typescript-eslint` 尚不支持 7.x）。

### 在容器中开发

宿主机不需要安装 Python、Node 或 PostgreSQL。`dev/Dockerfile` 提供开发与测试环境
（Python、uv、Node.js LTS、git、git-lfs、OpenSSH），只挂载仓库目录：

```sh
docker build -t code-syncer-dev --build-arg DEV_UID="$(id -u)" --build-arg DEV_GID="$(id -g)" dev/
docker network create code-syncer-net
docker run -d --name code-syncer-pg --network code-syncer-net \
  -e POSTGRES_USER=test -e POSTGRES_PASSWORD=test \
  -p 127.0.0.1:55432:5432 postgres:19.0
docker run -d --init --name code-syncer-dev --network code-syncer-net \
  -v "$PWD:$PWD" -w "$PWD" code-syncer-dev sleep infinity
docker exec code-syncer-dev uv sync
```

之后的命令都在容器内执行，例如 `docker exec code-syncer-dev uv run pytest`。
虚拟环境位于容器内的 `/opt/venv`；容器内访问 PostgreSQL 的地址是
`code-syncer-pg:5432`。

容器内以普通用户 `dev` 运行：以 root 运行时，依赖属主与访问权限的测试会被跳过。
容器不放宽 Git 的属主检查，因此在 Linux 宿主机上构建镜像时，需要传入仓库属主的
UID 与 GID（如上，默认均为 1000），否则 Git 会拒绝该仓库，容器内也无法写入仓库
目录；以前用 root 容器生成的文件（如 `web/node_modules`、`dist/`、`.cache/`）
需要先改回仓库属主。以上针对以 root 运行的 Docker；无 root 的 Docker 或 Podman
会把宿主机用户映射为容器内的 root，需要另行映射（如 Podman 的
`--userns=keep-id`）。macOS 上的 OrbStack 让挂载的文件显示为当前用户所有，不受
影响。

### 测试与检查

```sh
uv sync
uv run pytest -n auto
uv run ruff check src tests && uv run mypy
```

`-n auto` 按 CPU 数分进程并行运行（pytest-xdist），也适用于下面的 PostgreSQL。
只跑少量测试，或需要 `-s`、`--pdb` 调试时去掉该参数，按顺序运行。

数据库相关测试默认使用 SQLite。设置 `TEST_DATABASE_URL` 后改用 PostgreSQL，
每个测试会在该实例上新建并删除一个独立数据库：

```sh
docker run -d --name code-syncer-pg -e POSTGRES_USER=test -e POSTGRES_PASSWORD=test \
  -p 127.0.0.1:55432:5432 postgres:19.0
TEST_DATABASE_URL=postgresql+psycopg://test:test@127.0.0.1:55432/postgres uv run pytest
```

Markdown 检查：

```sh
npx --yes markdownlint-cli2@0.24.2 "**/*.md"
```

一体化启动（主密钥为 32 字节随机数的 base64）：

```sh
export CODE_SYNCER_MASTER_KEY="$(head -c 32 /dev/urandom | base64)"
uv run code-syncer all-in-one --data-dir ./data --port 8080
```

首次启动会在标准输出打印初始管理员密码，首次登录后需要修改。

### Web 界面

前端源码在 `web/`，需要 Node.js ≥ 26（LTS）。构建产物写入
`src/code_syncer/server/static/`，由 Server 在根路径提供；构建 wheel 前须先构建前端。

```sh
cd web
npm ci
npm run lint && npm run typecheck && npm test
npm run build
```

`npm run build` 最后运行 `scripts/check-bundle.mjs`：首次访问的页面加载了团队配置
或平台管理的代码，或者体积超过上限时构建失败（见技术设计 §15.1）。
`src/components.d.ts` 由构建插件生成，用于模板中 Element Plus 组件的类型检查，
需要随代码提交；用到新的组件时，构建后它会出现变更。因此 `npm run build` 先构建、
再做类型检查；检查失败时 `static/` 中留下的产物不能用于打包。

开发时可以运行 `npm run dev`，它把 `/api` 代理到 `http://127.0.0.1:8000`
（用 `CODE_SYNCER_DEV_BACKEND` 修改）。

### 配置

全部配置都可以写在 YAML 文件中，用 `--config` 或 `CODE_SYNCER_CONFIG` 指定；
每一项也可以用环境变量设置，变量名由路径推导：加 `CODE_SYNCER_` 前缀、
层级之间用 `__` 连接、全部大写。优先级为命令行参数 > 环境变量 > 配置文件 > 默认值。
完整列表见 [设计 §17](./docs/design.md)。

```yaml
data_dir: /var/lib/code-syncer
master_key_file: /run/secrets/master.key   # CODE_SYNCER_MASTER_KEY_FILE
server:
  host: 0.0.0.0
  url: https://sync.example.com            # CODE_SYNCER_SERVER__URL
  trusted_proxies: [10.0.0.0/8]            # CODE_SYNCER_SERVER__TRUSTED_PROXIES=10.0.0.0/8
  tls:
    cert: /etc/code-syncer/tls.pem         # CODE_SYNCER_SERVER__TLS__CERT
    key: /etc/code-syncer/tls.key
worker:                                    # 独立 Worker 使用
  server_url: https://sync.example.com
  token_file: /run/secrets/worker.token    # CODE_SYNCER_WORKER__TOKEN_FILE
  tls:
    ca_file: /etc/code-syncer/ca.pem
```

独立 Worker 必须通过 HTTPS 连接 Server（回环地址除外）。`worker.tls.verify: none`
只用于抓包调试，还需配置 `worker.tls.insecure_ack: credentials-can-be-intercepted`。
