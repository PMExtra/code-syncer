# ADR-0024 交付：离线安装包与容器镜像

- 状态：已接受
- 日期：2026-12-14

## 背景

平台要在 Linux x86_64 与 arm64 上运行，并 MUST 支持完全离线安装
（`REQ-NFR-01`）。内部区域通常没有互联网，也未必有 Python 3.15 或可用的
软件源。Worker 依赖 `git`（≥ 2.32）、`git-lfs` 与 OpenSSH 客户端，Server
不依赖它们。需要决定安装包携带什么、依赖主机提供什么，以及如何验证。

## 决策

- **两种交付物，同一版本**：每个架构一个离线安装包
  `code-syncer-<版本>-linux-<架构>.tar.gz`，以及容器镜像。
- **安装包自带 Python 运行时**：使用 python-build-standalone 的 CPython 3.15
  （`install_only_stripped`），依赖按 `uv.lock` 导出、带哈希校验，以
  manylinux_2_28 的预编译 wheel 装入该运行时，不在安装时编译，也不需要网络。
  因此主机 glibc MUST ≥ 2.28（RHEL / Rocky 8、Debian 10、Ubuntu 20.04 及更新）。
  入口是 `bin/code-syncer`，以隔离模式（`-I`）运行自带的 Python。
- **携带 git-lfs，不携带 git 与 OpenSSH**：git-lfs 是单个静态二进制，发行版
  软件源中常常没有或版本较旧，随包携带（官方发行版，构建时校验 SHA-256），
  入口脚本把它放在 `PATH` 最前。git 与 OpenSSH 客户端各发行版都有，且安全
  更新应随操作系统获得，由主机提供；Worker 启动时检查 git 版本。只运行
  Server 的主机不需要它们。
- **下载固定版本与哈希**：构建所需的外部文件（Python 运行时、git-lfs）的版本与
  SHA-256 记录在仓库中，构建时校验；升级它们是一次代码变更。容器镜像的基础镜像
  同样按摘要固定。构建可复现，安装包中的文件不可被组或其他用户写入。
- **许可证**：随包附带 Python 运行时及其静态链接库（取自 python-build-standalone
  的 full 归档）与 git-lfs 的许可证；Python 依赖的许可证保留在各自的
  `dist-info` 中。
- **systemd 与安装脚本**：安装包附带 `install.sh` 与 Server、Worker、一体化三个
  systemd 单元。安装脚本把版本目录放在 `/opt/code-syncer/releases/<版本>`，
  切换 `current` 链接，创建系统用户、`/etc/code-syncer` 下的示例配置与主密钥
  （已存在时不覆盖），安装但不启用单元。主机角色（Server 或 Worker）首次安装时
  记录下来，升级时沿用，Worker 主机不会因漏写选项而得到主密钥。升级即安装新版本后重启服务，数据库
  迁移在启动时自动执行；不支持降级。
- **容器镜像**：基于官方 `python:3.15-slim`（Debian），git、git-lfs、OpenSSH
  客户端来自 Debian 软件源，以非 root 用户运行，数据目录为卷 `/data`。离线环境
  用 `docker save` / `docker load` 搬运镜像。
- **验证**：构建脚本之后，用冒烟测试在断网（`--network none`）的容器中安装
  两种架构的安装包：Rocky Linux 8（glibc 下限）与 Debian 13；启动一体化服务，
  检查健康检查、登录与内置 Worker 上线。非本机架构的容器借助仿真运行。

## 放弃的方案

- **只提供 wheel，依赖主机的 Python**：内部区域的主机多没有 Python 3.15。
- **携带 git 与 OpenSSH**：需要为多种发行版静态构建，且安全更新脱离操作系统。
- **PyInstaller 等单文件打包**：启动时解压、调试困难，对 cryptography 等扩展
  模块的兼容需要额外维护。
- **安装时从内网镜像安装依赖**：不满足"完全离线"。

## 影响

- 主机需 glibc ≥ 2.28；运行 Worker 的主机需安装 git（≥ 2.32）与 OpenSSH 客户端。
- 依赖缺少 manylinux_2_28 wheel 时构建失败，需要换版本或调整 glibc 下限。
- 安装包体积主要来自 Python 运行时与依赖（约数十 MB）。
