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
| `gate1_verdict` | string \| null | 三道门门①判定；`promotion_candidate` 时必填且仅接受 `pass` / `passed` / `通过` |
| `gate2_path_evidence_ref` | object \| null | 门②路径证据引用 `{path, sha256}`；`promotion_candidate` 时必填 |
| `gate3_oos_window` | object \| null | 门③新 OOS 窗 `{start, end}`；`promotion_candidate` 时必填 |
| `drawdown_hard_caps` | object \| null | 门③三类回撤硬上限；`promotion_candidate` 时必填 |
| `manifest_path` | string \| null | 成功后填 |
| `parent_id` | string \| null | 重跑/续作指向前序 |
| `registration_mode` | `normal` \| `backfill` | |
| `manifest_sha256` | string \| null | backfill 时记补登**前**哈希 |
| `manifest_mutated` | bool | 默认 `false` |
| `manifest_sha256_before` / `manifest_sha256_after` | string \| null | 仅 `manifest_mutated=true` |

## 三道门晋升必填字段（`authority=promotion_candidate`）

四字段由 `tools/three_gates.py` 做 **fail-closed** 校验，`tools/experiment_registry.py` 的
`validate_authority` / `make_record` / `append_record` / `write_sidecar` 都会调用；任一不通过 →
`RegistryRejected`，**写入前拒绝**（登记簿与 sidecar 文件都不被创建／改写）。非晋升行可带可空
（默认 `null`），历史行不带这四字段仍可读，但**不能被晋升**。

晋升行另有三条硬约束（同样 fail-closed）：

- `status` 必须为 `"succeeded"`——`failed` / `aborted` / `pending` / `running` / 缺失 `status` 的
  `promotion_candidate` 行一律拒绝（失败或未完成的实验不得进入 promotion）；
- `prior_exposure_note` 必须是非空 **string**（非字符串一律拒绝，不抛未捕获异常）；
- 写入路径不止 `append_record`：`write_sidecar`（`registry_record.json`）在写盘前同样调用
  `validate_record_for_append`，不能用 sidecar 绕过四字段门禁。
- 任何行显式给出的 `status` 若不在 `pending|running|succeeded|failed|aborted` 内一律拒绝。

| 字段 | 必需形状 | 拒绝条件（举例） |
|------|----------|------------------|
| `gate1_verdict` | 非空 string，值 ∈ `pass` / `passed` / `通过`（大小写不敏感，首尾空白忽略） | 缺失、null、空串／空白、非 string（数字、bool、对象、数组）、非通过值（`fail`、`blocked`、`not_run` 等） |
| `gate2_path_evidence_ref` | object，键恰为 `path`（非空 string）+ `sha256`（64 位 hex） | 缺失、null、空对象、string／数组、缺 `path` 或缺 `sha256`、`path` 空白、`sha256` 非 64 位 hex、多余键 |
| `gate3_oos_window` | object，键恰为 `start` + `end`（ISO 日期 `YYYY-MM-DD` 或 ISO8601 时间，缺时区按 UTC） | 缺失、null、空对象、缺 `start` 或缺 `end`、空白、不可解析、`start >= end`、多余键、与永久曝光窗 `2024-06-20→2026-06-20`（含首尾整日）有任何接触或重叠 |
| `drawdown_hard_caps` | object，键恰为 `per_trade` / `intraday` / `portfolio`；每项 object，键恰为 `value`（有限正数，非 bool）+ `basis`（非空 string） | 缺失、null、空对象、缺任一类、任一类非 object 或空对象、缺 `value` 或缺 `basis`、`value` 非数字／bool／null／≤0／NaN／inf、`basis` 空白或非 string、`intraday.basis` 未声明合法切日时区、多余键 |

口径说明（规格 §4.2）：单笔按账户净值%还是名义%、日内切日时区、组合按峰谷 MDD（或其它事先
定义）都必须写进 `basis`；**数值与口径缺一即阻断**。具体数值由主人／合同／登记簿跑前写死，
代码不判断数值是否合理，也不校验被引用证据的字节是否存在——那属于评审复核（见 README B3）。

`intraday.basis` 的切日时区必须是**合法时区写法**：`UTC`、`UTC±H`（H 为 0–14）、或
`UTC±H:MM`（MM 为 00–59），可与中文紧贴（如 `账户净值%，UTC+8切日`）。英文词内假匹配
（`outcome`、`dutch`）与非法偏移（`UTC+99`、`UTC+15`、`UTC+8:99`）一律拒绝。

`gate3_oos_window` 保守判定：永久曝光窗按含首尾整日的闭区间 `2024-06-20 → 2026-06-20` 处理，
**两个端点也不得接触**——即使按半开区间 `[start, end)` 看 `end == 2024-06-20` 并不重叠，同样
拒绝。因此新 OOS 窗的 `start` 与 `end` 必须**整体严格**落在 `2024-06-20` 之前，或落在
`2026-06-21` 起（含当日）。

## `funding_evidence_digest` 算法（固定）

对合同 `funding_evidence` 绑定的 path+sha256 列表：

1. 按 `(exchange, symbol)` 排序；
2. 逐行 UTF-8 拼接 `exchange\tsymbol\tsha256\n`；
3. 对拼接体做 sha256；
4. 无绑定 → 空串。

## 失败原因码

`preflight_would_reject` | `coverage_incomplete` | `funding_incomplete` | `oom_or_killed` | `evaluation_error` | `registry_rejected` | `unknown`
