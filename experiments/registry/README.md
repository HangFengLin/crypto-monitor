# experiments/registry/（实验登记簿模板）

本目录是 P1 **实验登记簿**的仓库侧模板。运行时 JSONL 落在本机、不入库。

## 跟踪文件

- `README.md`（本文件）
- `schema.md`（字段说明）

## 运行时文件（gitignore）

- `experiment_registry.jsonl`：append-only；同 `id` 以**最后一条**为准；禁止物理改写历史行。
- 每次 run 在报告目录写 sidecar `registry_record.json`（runner 路径与 backfill 路径都写）。

## 状态机

`pending` → `running` → `succeeded` | `failed` | `aborted`

## B1「无登记 ⇒ 非正式结论」

| 入口 | 缺登记 id |
|------|-----------|
| Runner 非 smoke L1 | **硬拒，不开跑** |
| 裸调 `strategy_validation.py` | 允许跑；manifest `registry_missing=true`；不得读成正式结论/晋级通过 |

正式结论充要条件：`experiment_registry_id` 存在 ∧ 登记同 id 最新 `succeeded` ∧ `registry_missing` 不为 true。

## B2 authority

- L0：仅 `research_only`
- L1：默认 `not_publishable`；runner **不得**自动写 `promotion_candidate`
- `promotion_candidate`：仅主人另授后 append 新行，且 `prior_exposure_note` 非空

## B3 三道门晋升必填字段（fail-closed）

进入 promotion（`authority=promotion_candidate`）的每一行，除 `prior_exposure_note` 外还必须带
四个三道门字段；**未填不得进入 promotion 流程**：

| 字段 | 形状 | 含义 |
|------|------|------|
| `gate1_verdict` | string，仅接受通过值 `pass` / `passed` / `通过` | 门① 裸策略经济性判定 |
| `gate2_path_evidence_ref` | `{"path": string, "sha256": 64 位 hex}` | 门② 真实路径 MFE/MAE + 入离场归因产物的引用 |
| `gate3_oos_window` | `{"start": ISO 日期/时间, "end": ISO 日期/时间}` | 门③ 全新冻结 OOS 窗（保守判定：`start` 与 `end` **两个端点都不得接触**永久曝光窗 `2024-06-20→2026-06-20`，须整体严格落在 `2024-06-20` 之前或 `2026-06-21` 起） |
| `drawdown_hard_caps` | `{"per_trade": {...}, "intraday": {...}, "portfolio": {...}}`，每项 `{"value": 正数, "basis": 非空字符串}` | 门③ 三类回撤硬上限；数值与口径缺一即阻断；`intraday.basis` 须声明**合法**切日时区（`UTC` / `UTC±H` / `UTC±H:MM`，拒绝 `outcome` 这类词内假匹配与 `UTC+99` 这类非法偏移） |

晋升行另有三条硬约束：必须 `status == "succeeded"`（失败／中止／未完成一律拒绝）、`prior_exposure_note`
必须是非空 string、且 **sidecar 写入路径同样强校验**（`write_sidecar` 在写盘前调用
`validate_record_for_append`，不能用 `registry_record.json` 绕过门禁）。

字段形状、取值词表与失败信息见 [schema.md](schema.md)。

### 文档规范 vs runner 强校验的边界

- **强校验（代码，fail-closed）**：`tools/three_gates.py` + `tools/experiment_registry.py`。
  `validate_authority` / `make_record` / `append_record` / `write_sidecar` 都会校验：字段缺失、null、
  空串／空白、类型非法、结构不符（含嵌套缺项、空对象、多余键）、`gate1_verdict` 非通过值、
  `gate2` 引用非 `path + sha256`、`gate3` 窗不可解析／`start >= end`／与永久曝光窗接触或重叠、
  `drawdown_hard_caps` 缺类、缺数值或缺口径、晋升行 `status != "succeeded"`、未知 `status`、
  非字符串 `prior_exposure_note`。任一不通过 → `RegistryRejected`，**写入前拒绝**，
  登记簿与 sidecar 文件都不被创建／改写。
- **文档规范（评审复核，代码不判）**：δ、`n_min`、回撤上限具体数值是否合理；被引用证据的字节
  是否真实存在；研究结论是否成立。
- **历史兼容**：非晋升历史行不带新字段仍可读（`iter_records` / `latest_record` /
  `is_formal_conclusion` 不拒绝），但**不能被晋升**；`registry.promotion_gate_errors(row)`
  可只读列出不可晋升的原因。
- runner 仍**不得**自动写 `promotion_candidate`；主人另授后按下列方式 append（两个入口都强校验）：

```python
from pathlib import Path
from tools import experiment_registry as registry

record = registry.make_record(
    experiment_id=registry.generate_experiment_id(),
    hypothesis_one_liner="...",
    layer="L1",
    status="succeeded",
    authority="promotion_candidate",
    prior_exposure_note="...",
    gate1_verdict="pass",
    gate2_path_evidence_ref={"path": "reports/path_evidence/mfe_mae.json", "sha256": "<64 hex>"},
    gate3_oos_window={"start": "2026-06-21", "end": "2026-12-31"},
    drawdown_hard_caps={
        "per_trade": {"value": 0.02, "basis": "账户净值%"},
        "intraday": {"value": 0.05, "basis": "账户净值%，UTC 切日"},
        "portfolio": {"value": 0.15, "basis": "峰谷 MDD"},
    },
)
registry.append_record(Path("experiments/registry/experiment_registry.jsonl"), record)
```

## 入口

```bash
scripts/run_validation_local.sh --layer L1 --hypothesis "..." \
  --universe-snapshot experiments/universe_snapshot.json \
  --account-contract experiments/account_contract.json

# 阶段2 backfill（默认不改 manifest 字节；--mutate-manifest 需主人授权）
python3 tools/validation_runner.py backfill \
  --report-dir reports/strategy_validation_... \
  --hypothesis "..." --attempt-index 3 \
  --prior-exposure-note "relative to 20260621 already exposed"
```
