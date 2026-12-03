# 电影节导览目录版本操作演示

在新数据库中运行 `python3 -m service --db state/demo.sqlite3 demo`。输出包含逐步的动作名和结构化结果。下表按顺序列出动作与每步预期响应。

| 步骤 | 动作 | 预期响应字段 |
| --- | --- | --- |
| 1 | `stage-catalog` | revision, created |
| 2 | `stage-policy` | revision |
| 3 | `publish-catalog` | generation |
| 4 | `publish-policy` | generation |
| 5 | `stage-catalog` | revision, created |
| 6 | `publish-policy` | HTTP 409 |
| 7 | `record-signal` | HTTP 409 |
| 8 | `record-signal` | inserted |
| 9 | `record-signal` | inserted |
| 10 | `route-guide` | route, reason |
| 11 | `route-guide` | reason |
| 12 | `record-signal` | 动作执行成功 |
| 13 | `record-signal` | 动作执行成功 |
| 14 | `route-guide` | route, circuit |
| 15 | `read-guide-queue` | route, expired |
| 16 | `read-guide-queue` | HTTP 404 |
