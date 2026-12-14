# L0 研究工作台（研究/冒烟层）

本页定义 crypto-monitor 的 **L0 研究层**，与 **L1 正式验证**严格分开。
L0 用来快速看数据链路、信号、参数直觉；**不产生可晋级证据**。

## L0 vs L1

| 维度 | L0 研究 / 冒烟 | L1 正式验证（晋级） |
| --- | --- | --- |
| 入口 | `strategy_validation.py --smoke`；`vectorbt_research.py` | `strategy_validation.py` + `--account-contract` |
| 数据 | 本机 `runtime/backtest-data`（缓存/最近窗口） | `experiments/` 冻结输入（universe + 合同 + 资金费证据 sha） |
| 输出目录 | `reports/research_smoke_<UTC>/`、`reports/vectorbt_poc_<symbol>_<ts>/` | `reports/strategy_validation_<UTC>/` |
| 权威标记 | `RESEARCH_ONLY`、`test_summary.status=smoke_only`、`manifest.output_kind=research_smoke` | `manifest`/`test_summary`/`candidate_strategy.yaml` |
| 可否晋级 | **否** | 只有 L1 产物可进入晋级讨论 |
| 成本/账户 | 不要求合同 | 必须显式 account contract（缺失即拒绝） |

**过冒烟 ≠ 过晋级。** L0 结果任何情况下都不得被引用为样本外有效性、上线依据或候选晋级证据。

## 本机冒烟一键路径

在 `New project` 工作根下（缓存已在 `runtime/backtest-data`）：

```bash
python3 strategy_validation.py \
  --smoke \
  --cache-dir runtime/backtest-data \
  --reports-dir reports
```

- 输出固定落在 `reports/research_smoke_<UTC>/`，不会写进 `strategy_validation_*` 晋级目录。
- 冒烟不需要 `experiments/` 合同；`--skip-okx` 只允许用于诊断，不代表正式覆盖。
- 本机 workers 上限见 [LOCAL_BACKTEST_PROFILE.md](LOCAL_BACKTEST_PROFILE.md)（`--data-workers`/`--evaluation-workers` ≤ 4）。

## VectorBT 快速筛选

```bash
python3 vectorbt_research.py --reports-dir reports
```

- 输出 `reports/vectorbt_poc_<symbol>_<ts>/`；`manifest.json` 强制 `status=RESEARCH_ONLY`、`authority=RESEARCH_ONLY`。
- 只加速“已缓存信号 + 过滤器”的研究筛选；不得写 `candidate_strategy.yaml`，不得生成可被误读为 L1 的 manifest 权威字段。

## 与三道门的交叉引用

三道门规格见 [STRATEGY_VALIDATION.md「三道门（v0.2 规格）」](STRATEGY_VALIDATION.md#三道门v02-规格)。
L0 是快速证伪／诊断层，**不产生可晋级证据**，因此：

- **L0 不得绕开门①「禁止扫参补救」的精神**：L0 的快速筛选、参数直觉、VectorBT 组合筛选都只能
  用来**证伪**假设，不得用来「补」过门①（不得靠扫描参数、限笔、降频或其它补丁把裸策略经济性
  做成看起来过门）。L0 结果不得被叙述为门①通过，更不得叙述为 L1 晋级或可部署。
- **调离场类 L0（改 TP／SL、离场结构、持仓周期等）必须先满足门②证据**：没有真实 K 线路径
  MFE／MAE 分布与可复算入离场归因时，只能在产物中显式标「**门②阻塞**」，并只输出数据缺口清单；
  **不得**据此改离场参数上线，**不得**写入晋级候选。
- **门③全绿前** L0 产物不得写晋级 `candidate_strategy.yaml`、不得触碰实盘；既有 `RESEARCH_ONLY`
  护栏与目录隔离继续有效。
- 门①诊断若涉及更高周期或更长持仓，跑前须显式声明成本地板是否计入资金费；未声明 → 缺证阻断。

## 防混层护栏（代码 + 测试）

- 冒烟入口输出目录名必须是 `research_smoke_*`；正式入口输出目录名必须是 `strategy_validation_*`，互相拒绝（`strategy_validation.ensure_research_output_dir`）。
- VectorBT 产物目录不得以 `strategy_validation_` 开头（`vectorbt_research.write_research_artifacts`）。
- 冒烟 manifest 额外带 `l0_smoke=true`、`output_kind=research_smoke`，便于机读区分。
- 测试：`tests/test_l0_research_workbench.py`。

## 禁止事项

- 不把 L0 产物（含手改过的 `manifest.json`）当作 L1 证据或晋级输入。
- 不改 `experiments/` 证据字节/sha，不部署，不放宽 `validation_account` 门槛。
- 不在跑正式全池（L1）时并行开第二次全池或 L0 全池。
