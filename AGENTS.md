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
- 所有 Markdown 必须通过 markdownlint（配置见 `.markdownlint.jsonc`）。
- Server 不直接访问 Git 服务器；Worker 不访问数据库、不持有主密钥。
- 团队级数据访问必须经过团队上下文，越权访问返回 `404`。
