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
