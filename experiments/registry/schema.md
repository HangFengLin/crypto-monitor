# experiment_registry.jsonl schema

每一行是一个 JSON 对象（append-only）。同 `id` 以最后一条为准。

| 字段 | 类型 | 说明 |
|------|------|------|
| `id` | string | `exp_<UTCCompact>_<short>` |
| `created_at` / `recorded_at` | string | ISO8601Z |
| `hypothesis_one_liner` | string | 一句话假设 |
| `layer` | `L0` \| `L1` | 分层 |
| `code_tree_sha` | string | 运行时代码树 / HEAD |
| `universe_sha256` | string | 可空于纯 L0 |
| `contract_sha256` | string | L1 必填 |
| `funding_evidence_digest` | string | 见下方算法；无绑定写空串 |
| `command` | string | 完整命令行 |
| `start` / `end` / `seed` / `bootstrap_iterations` | … | 冻结窗 |
| `data_workers` / `evaluation_workers` / `data_executor` | … | 实际使用值 |
| `report_dir` | string | 绝对或相对项目根 |
| `status` | `pending` \| `running` \| `succeeded` \| `failed` \| `aborted` | |
| `conclusion` | string | 短结论；失败写原因码 |
| `attempt_index` | int | 同假设第几次 |
| `prior_exposure_note` | string | 已曝光区间说明；升 `promotion_candidate` 时非空 |
| `authority` | string | 见 README B2 |
| `manifest_path` | string \| null | 成功后填 |
| `parent_id` | string \| null | 重跑/续作指向前序 |
| `registration_mode` | `normal` \| `backfill` | |
| `manifest_sha256` | string \| null | backfill 时记补登**前**哈希 |
| `manifest_mutated` | bool | 默认 `false` |
| `manifest_sha256_before` / `manifest_sha256_after` | string \| null | 仅 `manifest_mutated=true` |

## `funding_evidence_digest` 算法（固定）

对合同 `funding_evidence` 绑定的 path+sha256 列表：

1. 按 `(exchange, symbol)` 排序；
2. 逐行 UTF-8 拼接 `exchange\tsymbol\tsha256\n`；
3. 对拼接体做 sha256；
4. 无绑定 → 空串。

## 失败原因码

`preflight_would_reject` | `coverage_incomplete` | `funding_incomplete` | `oom_or_killed` | `evaluation_error` | `registry_rejected` | `unknown`
