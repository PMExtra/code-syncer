# 性能测试

性能测试的方法见[技术设计](../design.md)第 16 节，需求见 `REQ-NFR-03`。

## 运行

测试代码在 `tests/perf/`，默认的 `pytest` 不收集，需显式开启：

```bash
CODE_SYNCER_PERF=1 CODE_SYNCER_PERF_OUT=docs/perf/<轮次> uv run pytest tests/perf
```

在 PostgreSQL 上运行时另设 `TEST_DATABASE_URL`。可选的环境变量：

| 变量 | 默认值 | 含义 |
| --- | --- | --- |
| `CODE_SYNCER_PERF_REFS` | `5000` | 大仓库场景的 ref 数 |
| `CODE_SYNCER_PERF_JOBS` | `1000` | 轮询场景的作业数 |
| `CODE_SYNCER_PERF_PUSH_BATCH` | 代码中的值 | 覆盖每次推送的 ref 数，用于比较批次大小 |
| `CODE_SYNCER_PERF_OUT` | `perf-results` | 结果 JSON 的输出目录 |

两个数据库不要同时运行，以免互相争用 CPU。

## 轮次

| 轮次 | 说明 |
| --- | --- |
| [2026-12-m2](./2026-12-m2.md) | 首轮（M2），据此写入 `REQ-NFR-03` 的指标 |
