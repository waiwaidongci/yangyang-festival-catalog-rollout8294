# 试验入场率与新版导览加量

影展在旧版导览正常服务期间并行试验新版。本文档描述在既有目录/策略/信号服务之上
新增的**试验批次计量与可撤回加量**子系统，实现于 `service/domain/trial.py`，
通过同一套 CLI 与 HTTP 动作暴露（动作名见 `GET /v1/actions`，带 `trial-`/
`-trial-` 等前缀的一组别名指向相同处理函数）。端到端演示见
`fixtures/trial-demo.json`：

```sh
python3 -m service --db /tmp/trial-demo.sqlite3 demo --scenario fixtures/trial-demo.json
```

## 业务规则到机制的对应

| 业务规则 | 机制 |
| --- | --- |
| 两版都能派才入组 | 发号时解析当前已发布 catalog/policy（含无障碍、`max_queue` 与新版健康熔断），或采用调用方显式给出的 `available`；只有 `control` 与 `new` 均为真时该号 `cohort=1`，计量只统计入组号。 |
| 每人取本批首号 | 号码按 `batch` 归批；每批第一个落账的号码成为 `first_number`（首号），批行持久化其到期时刻；后续号码回读都带 `first_number` 与 `is_first`。并发首号由写事务串行化，先落账者为首号。 |
| 按抽中该版的概率倒数加权 | 每个号码在发号时快照抽中版本的概率 `p`（来自活动加量概率、战役基线 `new_pct`、调用方 `new_pct` 或显式 `probability`），持久化 `weight = 1/p` 与完整 `basis`。组内加权入场率为 `Σ w·y / Σ w`。 |
| 等本批首号全到期再比 | `evaluate-trial` 以请求时间 `time` 检查作用域内每批首号 `time >= expires_at`（边界含等号，与 `read-guide-queue` 一致）；任一未到期返回 `status="pending"`，不产生加量决定。 |
| 未入场算零 | 计量包含全部入组号码；没有闸机记录的号码 outcome `y=0`。 |
| 晚到闸机记录按实到时间归回原号 | `record-gate` 以 `event` 自然键去重，必填原号 `number` 与实到时间 `time/arrived_at`；记录永久挂在原号下，号码 `arrived_at` 取最早实到时间；补报晚于到期也照常受理。 |
| 两组都有样本且新版领先才加量 | 成熟后要求两组样本数均 ≥ 战役 `min_samples`（默认 1），且 `rate_new > rate_control`（严格大于，平局不加量）。`evaluate-trial` 自动建立活动加量；`grant-allocation` 显式执行同一校验，不满足分别返回 409 `comparison_not_mature` / `samples_insufficient` / `new_not_leading`。 |
| 补报重算若不再领先，新号撤掉这次加量 | 再次 `evaluate-trial` 用最新闸机记录重算；若已成熟但新版不再领先（含样本不足），当前活动 boost 置为 `revoked`（原因 `recompute_new_no_longer_leading` 等），之后发号回退基线概率；已发新号与权重保留在计量中。 |
| 补报与发号并发按落账先后算 | 所有动作在 `BEGIN IMMEDIATE` 写事务内提交；每个变更动作向 `trial_ledger` 写入自增 `seq`，号码/闸机行保存各自的 `posted_seq`。并发调用由 SQLite 写锁串行化，`seq` 顺序即落账顺序；`trial-ledger` 可回读。 |
| 未到期的旧号照常核销 | `settle-trial-number` 不设到期门槛，到期前后均可核销，幂等；核销不改变入场结果。 |
| 按号回读发号时的依据 | `read-trial-number` 返回版本、`p`、`weight`、批/首号、到期、`available`、熔断/来源快照、活动 boost、draw/bucket、闸机明细与核销状态；`basis` 为发号时不可变快照。错误访客读取他人号码返回 404。 |

## 主要动作

| 动作（规范名） | 作用 | 关键输入 |
| --- | --- | --- |
| `start-trial` | 创建/更新战役配置（基线新版概率、加量概率、队列时长、hash 轨道、最小样本） | `key,time,new_pct,boost_pct,queue_minutes,track,min_samples` |
| `issue-trial-number` | 发号、抽版、快照概率与权重、建立/加入批次与首号 | `key,number?,batch?,time,arm?/variant?,new_pct?/probability?,visitor?,accessible?,available?` |
| `record-gate` | 闸机记录/补报（自然键幂等，载荷变更 409） | `event,number,time`(实到),`reported_at?`,`terminal?` |
| `evaluate-trial` | 成熟性检查 + IPW 比较 + 自动加量/撤量，留存评估 | `key,time,batches?[],evaluation?,boost_pct?` |
| `grant-allocation` | 显式加量（复用同一门槛；活动 boost 存在时幂等） | `key,time,boost?`, `boost_pct?` |
| `revoke-allocation` | 显式撤量（按 `boost` 或当前活动 boost；无活动时幂等） | `key,time,boost?,reason?` |
| `read-trial-number` | 按号回读发号依据与闸机/核销/到期状态 | `number,visitor?,time?` |
| `settle-trial-number` | 核销号码（未到期也可，幂等） | `number,time,state?` |
| `trial-status` | 战役看板：批次、计数、活动/历史 boost、评估、ledger 头 | `key` |
| `list-trial-numbers` / `list-trial-evaluations` / `list-trial-boosts` / `trial-ledger` | 只读列表 | `key?`, `limit?`, 过滤项 |

输入同时接受常见别名字段（`at`/`issued_at`、`arrived_at`、`ticket`、
`new_available` 等）与一组动作别名（如 `issue-guide-number`、
`record-gate-event`、`compare-trial`、`increase-guide-allocation`、
`revoke-boost`、`inspect-trial-number`、`settle-number`、`trial-dashboard`）。

## 计量口径

对作用域内每个入组号码 `i`：版本臂 `v_i ∈ {control,new}`，抽中概率
`p_i`（发号快照），权重 `w_i = 1/p_i`，入场 `y_i ∈ {0,1}`（有闸机记录为 1）。

```
rate_v = Σ_{i:v_i=v} w_i·y_i / Σ_{i:v_i=v} w_i
```

响应中每个臂同时给出原始 `samples/entries/entry_rate` 与加权
`weight_sum/weighted_entries/weighted_rate(=rate)`，以及明细 `records`。
判定使用严格不等号；概率随批次/加量轮次变化时，倒数加权才会改变结论，
这也是每号持久化发号依据的原因。

## 持久化与事务

新增表 `trial_campaign`、`trial_batch`、`trial_number`、`trial_gate`、
`trial_evaluation`、`trial_boost`、`trial_ledger`，由 `trial.configure(db)`
在 Storage 初始化时建立（`CREATE TABLE IF NOT EXISTS`），与既有
catalog/policy/signals/decisions 表共用同一 SQLite 文件、WAL 与外键。
业务拒绝完整回滚当前动作；写动作的自然键（号、闸机事件、评估、boost）
提供域级幂等，`start-trial`/`issue-trial-number`/`record-gate`/
`grant-allocation`/`revoke-allocation`/`settle-trial-number` 同时登记在
`REPLAY_ACTIONS`，可配合 `Idempotency-Key` 重放。
