# Code Syncer

## 文档

1. [产品需求](./docs/requirements.md)：做什么。需求编号为 `REQ-*`，并标注优先级。
2. [技术设计](./docs/design.md)：怎么做。包括拓扑、模型、执行语义与接口。
3. [架构决策记录](./docs/adr/README.md)：为什么这样做。
4. [交互约定](./docs/interaction.md)：已明确的界面交互规则，仅作验收参考。

## 规则

- 行为变更前，先更新需求或设计文档；重要取舍记录为 ADR。
- 已合入 `main` 的 ADR 不修改结论，如需推翻则新建 ADR 取代；
  尚未合入 `main` 的 ADR 可以直接修改。
- 需求与设计不写界面交互细节。讨论中明确得出结论的交互规则记入交互约定，
  按其中的流程在验收时核对，功能验收后清理。
- 测试名称或 PR 描述中引用相关的 `REQ-*` / `ADR-*`。
- 目标平台是 Linux 与 Windows（`REQ-NFR-01`）。部分代码与测试只在 Windows 上
  执行，其他平台的结果不能代表 Windows。改动以下内容后，合入前必须在 Windows
  上验证：Git 执行层与缓存（`src/code_syncer/worker/` 下的 `git.py`、
  `winjob.py`、`executor.py`、`agent.py`）、进程与信号处理
  （`src/code_syncer/cli.py`）、文件处理（`src/code_syncer/server/run_logs.py`、
  `src/code_syncer/access.py`），以及 Windows 安装包（`packaging/files/windows/`、
  `packaging/build.sh` 中 Windows 的部分、`packaging/smoke-windows*`、
  `packaging/smoke-vmware.sh`）。
- 所有 Markdown 必须通过 markdownlint（配置见 `.markdownlint.jsonc`）。
- Server 不直接访问 Git 服务器；Worker 不访问数据库、不持有主密钥。
- 团队级数据访问必须经过团队上下文，越权访问返回 `404`。
