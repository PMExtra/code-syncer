# ADR-0005 规则采用 refspec 风格映射，镜像模式为规则预设

- 状态：已接受
- 日期：2026-11-12

## 背景

旧设计定义了 `mirror / plain / glob / regex` 四种模式，加上 alias 正则替换和
lagging/conflict 两套策略，学习成本高，而且 lagging 的定义有误。
镜像模式直接使用 `git push --mirror`，会推送 GitLab 的只读内部 ref，
也无法逐 ref 审计。

## 决策

- 映射规则采用 Git 用户熟悉的 refspec 风格：完整 ref 名，最多一个 `*`，
  例如 `refs/heads/release/*` → `refs/heads/upstream/release/*`。
- 每条规则只有一个非快进策略：`reject`（默认）/ `force` / `skip`。
  快进更新始终直接执行。
- 删除传播是规则上的显式开关，默认关闭。
- 镜像模式不是独立的执行路径，而是一组隐式规则：对每个镜像命名空间生成
  `N* → N*`，`force`，`prune`。默认命名空间为 `refs/heads/` 与 `refs/tags/`。
- 多个源 ref 映射到同一目标 ref 时，这些 ref 全部判为失败。

## 放弃的方案

- 正则加替换模板：表达力更强，但易出错且难以静态校验；目前没有确定的需求。
  如果确有需要，可以作为新的规则类型增加。
- `git push --mirror`：会推送 `refs/merge-requests/*` 等 ref 而被目标端拒绝，
  并且只能整体成功或失败。

## 影响

- 镜像与映射共用同一套计划、推送与审计代码。
- 一个仓库可以同时把同一分支映射到多个命名空间（多条规则命中同一源 ref）。
