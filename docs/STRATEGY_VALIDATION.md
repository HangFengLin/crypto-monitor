# 抗过拟合策略验证

`strategy_validation.py` 是独立研究入口。它复用生产 `ProjectSignalEngine` 与
`position_manager.py`，但不会修改 `config.yaml`、启动机器人、提交订单或部署 VPS。

## 研究前检查单（勾选后方可开跑／谈晋级）

- [ ] **门① 裸策略经济性**：对象确为裸策略（仅核心结构入场 + 单一事先登记的基准离场）；周期集合、样本起止、成本地板、「显著」判定式、`n_min`、最小时间跨度与市场状态覆盖、资金费是否计入，均已**跑前**登记；失败即停止，**不**用扫参／限笔／降频补救。
- [ ] **门② 路径证据**：调 TP／SL 或任何离场结构之前，已有真实 K 线路径 MFE／MAE 分布与可复算的入离场归因；触达率反事实遵守时间先后序与同 bar 保守规则；**不**用 `exit_reason` 胜率替代。
- [ ] **门③ L1 晋级全绿**：P1 登记一行、完整 BN+OKX 账户路径（禁 `skip-okx`）、真实资金费 + 合同滑点、FDR 不放宽、与永久曝光窗时间不重叠的全新冻结 OOS、三类回撤硬上限**及口径**齐备。
- [ ] 缺证即阻断（缺证 ≠ 可暂缓勾选）；未定参数不擅定（δ、`n_min`、回撤上限数值由主人／合同／登记簿在跑前写死）。
- [ ] 产物未混入晋级 `candidate_strategy.yaml`／实盘；未偷跑 15m 限笔／降频补丁；未复活 LEDGER-L0。

细则见下文「三道门（v0.2 规格）」。

新验证默认采用 `linear_usdm_v1`，手续费按入场和退出的实际名义本金计算，入场 K 线
计为观察的第一根。执行版本与观察边界写入 manifest；旧报告缺少版本字段时，读取为
`legacy_ratio_v1` 与原期限语义，不能混入新版账户对照。显式诊断旧实验可传入
`--return-model legacy_ratio_v1 --holding-limit-convention legacy_inclusive_end`。
正式验证固定全额 `structure_atr` 退出；成本压力用相同账户和输入完整重放，手续费率
与独立滑点各乘二，资金费结算源保持冻结。逐笔 CSV 不能代替账户路径。

安装研究和静态图表依赖：

```bash
python3 -m pip install -r requirements-validation.txt
```

## 快速验证

先运行离线测试：

```bash
PYTHONPYCACHEPREFIX=/tmp/codex-pycache python3 -m unittest discover -s tests
```

网络冒烟只取一周 BTC 数据，不属于常规 CI：

```bash
python3 strategy_validation.py \
  --smoke \
  --end 2024-01-08 \
  --skip-okx \
  --bootstrap-iterations 200
```

正式研究必须先提供独立账户合同及按交易所、品种绑定的完整资金费来源。合同未给定、
资金费缺失或冻结品种覆盖不完整时，程序拒绝正式候选筛选，不能按可用子集继续晋级。
合同的格式与来源限制见 [ACCOUNT_VALIDATION_CONTRACT.md](ACCOUNT_VALIDATION_CONTRACT.md)。
资金规模、风险比例、并发持仓、名义手续费和滑点需要事先确定；示例数值不能代替真实
经济与风险验收协议。正式账户只接受 `linear_usdm_v1` 与 `entry_bar_is_first`。

## 资金费取证入口

资金费证据由独立的只读取证器生成，不属于本程序的运行流程：

- Binance：`research_funding_data.collect_funding(symbol, start, end)`（公开 `/fapi/v1/fundingRate`，原生带 `markPrice`）。
- OKX：`research_funding_data.collect_okx_funding(symbol, inst_id, start, end, ...)`。OKX 官方归档没有
  mark price，结算 mark price 由公开只读接口 `/api/v5/market/history-mark-price-candles` 在结算整点的
  K 线 `open` 重建（`mark_price_field="open_at_settlement"`），不是资金费接口原生 `markPrice` 字段；
  `symbol` 与 `inst_id` 都必须取自冻结快照，取值规则与缺口语义见
  [ACCOUNT_VALIDATION_CONTRACT.md](ACCOUNT_VALIDATION_CONTRACT.md#okx-资金费证据的生成方式)。

取证产物（证据 JSON、缓存归档、冒烟日志）**不进 Git**；`experiments/` 目录下的
`account_contract.json` 数值与正式晋级回测未获授权，取证器本身不写合同、不生成 `experiments/`。

默认研究区间为最近完整 UTC 日之前两年、市值前 100 的 Binance USD-M 永续，并把同一
快照中排名最高的 20 个 OKX SWAP 留作晋级复核。先冻结品种池，并为池内全部品种准备
账户合同的资金费 SHA 绑定，再运行：

```bash
python3 strategy_validation.py \
  --universe-snapshot experiments/universe_snapshot.json \
  --account-contract experiments/account_contract.json \
  --bootstrap-iterations 2000
```

随机种子默认固定为 `20260620`，需要复现实验时可显式传入
`--seed 20260620`。正式模式拒绝 `--skip-okx`；该开关仅用于冒烟诊断。无账户合同的
冒烟指标固定标记 `account_verified=false`，不具有账户或候选晋级权威。
历史数据默认按快照顺序使用 4 个进程并发准备（`--data-workers 4`）；完成的指标、
高周期上下文、资金费率和 OI 会按区间与基线配置哈希写入压缩缓存。落盘和统计顺序
仍按不可变快照固定，因此并发不会改变随机结果；受限环境可改用
`--data-executor thread`。OKX 历史分页固定串行执行，避免公开接口并发触发 429 后
把前 20 复核池静默缩小；429 会进行有上限的指数退避。
候选回放默认按品种使用最多 8 个进程（`--evaluation-workers 8`，实际默认不超过
机器 CPU 数）；每个 fold 和候选的结果仍按快照顺序聚合。

## VectorBT 高速研究 PoC

`vectorbt_research.py` 是正式验证之前的离线筛选层。它从一份既有 prepared 缓存读取
K 线，不访问交易接口；生产 `ProjectSignalEngine` 和 `position_manager.py` 先生成一次
不可变信号事件及逐笔退出结果，VectorBT 再同时计算下列研究过滤组合：

- `min_signal_score`
- `min_structure_score`
- `divergence_filter`
- `signal_direction`
- `block_local_countertrend`

这些字段不改变背驰检测和确认状态机。`confirmation_mode`、背驰强度阈值、RSI、ADX、
微观结构等会改变信号生成的参数仍必须走 `strategy_validation.py`，不能放进这个 PoC
假装获得同等验证。

安装研究依赖后，显式传入一份缓存：

```bash
python3 -m pip install -r requirements-validation.txt
python3 vectorbt_research.py \
  --prepared-cache runtime/backtest-data/prepared/okx/BTCUSDT/15m/<cache>.json.gz
```

默认组合为 162 组。程序会先执行一次原始 `run_backtest`，再校验缓存路径的交易数量、
方向、入场、初始止损、目标、退出和净收益完全一致；一致性失败时退出码为 2。研究区间
只允许在前 80% 时间开仓，并在永久留出集前再预留完整 `max_hold_bars`，不会读取最后
20% 的交易结果。

每次运行写入新的 `reports/vectorbt_poc_<symbol>_<UTC时间>/`，包含：

- `manifest.json`：输入 SHA-256、数据覆盖、研究/留出边界、一致性和实测耗时；
- `candidate_results.csv`：全部候选的交易数、胜率、期望、复利收益和回撤；
- `candidate_trades.csv`：候选逐笔交易；
- `report.md`：只列达到最低交易数的研究摘要。

所有产物固定标记 `RESEARCH_ONLY`。预计提速按“原始单次回放耗时 × 候选数”计算，属于
投影，不是全部候选逐个重跑的实测；任何候选仍需回到本文件的 walk-forward、永久留出
集、FDR、成本压力和 OKX 跨市场门槛。

首次运行会下载并缓存官方归档，耗时和磁盘占用取决于品种上市时间。建议在正式运行时
显式指定 UTC 区间，以便日后完全复现：

```bash
python3 strategy_validation.py \
  --start 2024-06-20 \
  --end 2026-06-20 \
  --universe-snapshot experiments/universe_snapshot.json \
  --account-contract experiments/account_contract.json \
  --cache-dir data/strategy_validation \
  --reports-dir reports
```

## 数据时间边界

- Binance K 线使用官方月包并以日包补齐当前 UTC 月；已结束月份若没有月包则视为
  合约尚未上市，不再逐日探测。Unicode 合约路径会做百分号编码。资金费率通过官方接口按时间分页。
- OI 使用 Binance Vision 的 5 分钟 `metrics` 日包，只下载信号涉及日期及其前一日，并校验官方 checksum。
- OKX K 线来自 OKX 历史 K 线接口；资金费率使用 OKX 官方月度历史归档并由 REST
  补齐当前月，避免 REST 约三个月的可见窗口截断两年研究。OI 使用同一币种 Binance
  USD-M 合约作为代理，报告会明确标注。
- 资金费率和 OI 按源事件时间匹配信号 K 线实际收盘毫秒前的最后值；恰好在下一根
  K 线开盘的事件不会被计入上一根，不使用未来值后向填充。源事件时间不自动证明实际
  发布时间或可得时间，真实 publication/available_at 链仍需独立核验。
- 每段包含 250 根指标预热；交易不得跨 fold 边界，验证边界隔离 96 根 15 分钟 K 线。
- 候选集合预先声明，不在训练窗内继续拟合参数；240 天训练窗和 60 天验证窗边界
  会写入产物，验证期只检验预声明候选。

## 本机运行档位

本机（MacBook Air M5 / 16 GB）全池推荐 workers 与内存/磁盘检查见
[LOCAL_BACKTEST_PROFILE.md](LOCAL_BACKTEST_PROFILE.md)。正式口径不受影响。

## 本地 experiments 输入（不入库）

正式验证的 `experiments/` 输入包（universe 快照、`account_contract.json`、`funding_evidence/**`）只留在
运行机器上：仓库 `.gitignore` 忽略 `experiments/**`，仅放行薄 `experiments/README.md` 模板与 `.gitkeep`。
证据的可信身份是合同内逐品种 `path + sha256` 绑定与快照/合同字节 sha256；不把证据大文件提交进公开仓，
重生成时另走新窗口/新合同并保留审计记录。本目录不是可发布证据，正式晋级与部署仍须单独授权。

## 候选覆盖文件

额外候选只能写在独立 YAML 中，且顶层只能包含 `strategy`。每个候选仍应只改变一个
参数族，避免组合搜索扩大多重比较空间：

```yaml
strategy:
  confirmation_mode: both
```

运行时传入：

```bash
python3 strategy_validation.py \
  --candidate-overrides experiments/candidates.yaml \
  --universe-snapshot experiments/universe_snapshot.json \
  --account-contract experiments/account_contract.json
```

需要声明多个预设候选时，使用 `candidates` 列表；每项必须包含唯一名称和单一参数族：

```yaml
candidates:
  - name: stricter_rsi
    strategy:
      buy_rsi_threshold: 35
      sell_rsi_threshold: 65
```

无效字段会直接失败。只有候选通过全部门槛时，报告目录才会生成
`candidate_strategy.yaml`；该文件也不会自动写回生产配置。

## 输出与判读

每次运行使用独立目录 `reports/strategy_validation_<时间戳>`，包含：

- `manifest.json`、`data_config_hashes.json`、`artifact_hashes.json`：区间、随机种子、配置、缓存数据和产物哈希。
- `report_source_notes.json`：技术报告章节契约、图表映射、来源产物和图表省略原因。
- `universe_snapshot.json`：不可变研究池快照及排除原因。
- `data_coverage.csv`：各品种 K 线、资金费率和 OI 覆盖情况。这些是**全局诊断列，包含
  上市前区间**，不是评分闸门；本文件不因按品种评分而改变列或语义。
- `scoring_coverage.csv`：按品种评分覆盖证据，每个 (exchange, symbol, fold) 一行，列为
  `exchange,symbol,fold,scoring_start,scoring_end,scoring_expected_bars,scoring_bars,scoring_missing_bars,coverage_semantics,skip_reason`。
  `scoring_start`/`scoring_end` 为 UTC 毫秒时间戳，`scoring_expected_bars = (scoring_end - scoring_start)/step`，
  非 skip 行的 `scoring_missing_bars` 必须为 0，`coverage_semantics` 固定为 `per_symbol_listing_first_bar`。
  折窗完全早于上市的品种写显式行 `skip_reason=not_yet_listed`（`scoring_missing_bars=0`），见下文 B1。
- `preflight_coverage.json` / `run_progress.json`：上市预检与逐折进度产物，见「预检 / 进度产物」。
- `coverage_gate.json`：每个交易所请求、已评估、失败及异常品种名单和哈希。任一冻结
  品种准备失败会在筛选前停止，仍保存覆盖错误，不能生成晋级结果。
- `account_contract.json`、`account_replays/`：原账户合同字节及统一资金回放的成交、
  费用、资金费、持仓、逐根收盘盯市净值、输入/源码绑定。候选门禁使用该账户回撤，
  不再使用按退出时间排列的逐笔复利曲线。
- `validation_trades.csv`、`test_trades_*.csv`：逐笔交易。
- `walk_forward_folds.csv`、`fold_metrics.csv`、`candidate_comparison.csv`、`test_summary.json`：
  训练/验证边界、walk-forward、FDR 与晋级门槛。
- `group_stats.csv`：边际和预声明二维分组，仅用于生成假设。
- `group_stats_full_8d.csv`：完整八维诊断，不用于排序或直接生成生产规则。
- `report.html`：总体、walk-forward、最终测试、成本压力及跨交易所复核摘要。

账户净值包含收盘时的持仓浮盈亏；它不能证明盘中最坏回撤，也不能代替真实保证金、
强平和盘口成本验收。资金费文件的 `complete` 和来源声明需要独立复核，哈希只能证明
绑定与字节完整性。程序筛选通过仍为 `RESEARCH_ONLY`，不等于通过绝对经济目标。

## 按品种上市首 bar 起评分

每个品种 s 的评分/账户窗口是 `[eff_start(s), score_end)`，其中
`eff_start(s) = max(score_start, first_bar(s))`，`first_bar(s)` 是数据集中该品种首根真实
bar 的 open_time（不合成、不前向填充）。

- 硬门槛按品种保留：上市后任何内部缺口仍然拒绝；不缩池、不挪全局窗口、不合成或填充 bar。
- `first_bar(s) <= score_start` 的品种行为与旧实现逐字节一致。
- 信号预热不变：`len(ready) < 100` 时引擎返回 wait；调用方的 `ready[-250:]` 只是传递上限，
  不是门槛，不引入 `first_bar + 250*step`，也不加严。
- 资金费不放松：仍按每品种自身 bar 覆盖校验 `complete`、`start <= bars_start`、`end >= bars_end`；
  晚上市品种证据（`start` 为研究窗起点、`records` 起于上市后）在 `bars_start = first_bar(s)`
  下通过，上市后缺任一所需结算仍拒绝。
- 审计字段：`manifest.json` 写入 `coverage_semantics="per_symbol_listing_first_bar"`、
  `coverage_semantics_authority`（含 owner 授权与设计 sha256）、
  `coverage_semantics_note`（上市后缺口仍拒绝；全局 `data_coverage.csv` 列含上市前诊断，
  非本闸门；**这不是 20260621 旧报告的语义**）。逐品种 `scoring_start` 见 `scoring_coverage.csv`。

默认 `--min-group-trades 30`，统计输出包含 Wilson 95% 胜率区间、按 UTC 周分块的
bootstrap 区间，以及候选间比较的 BH-FDR 0.10 校正。最终 20% 测试集只在选定候选后
运行一次；若没有候选通过，正确结果就是保留基线且不生成晋级 YAML。

## 预检 / 进度产物

刀1（上市/折窗预检）与刀2（逐折增量落盘）只加速信息传递，**不改晋级门槛、合同、
资金费、C 语义或折窗跳过语义**。刀3（`--resume-dir` 断点续跑）见下一节。

### 刀1 预检顺序

`run_validation` 在 datasets + `coverage_gate.json`/`data_coverage.csv`、合同/资金费硬失败、
`walk_forward_windows` 之后，调用 `run_coverage_preflight(...)` 写出 `preflight_coverage.json`
（及可选 CSV）。正式模式若存在任一 `would_reject` 则非零退出，**不调用**
`evaluate_validation_candidates`；smoke 模式默认不因 `would_reject` 硬失败，仍可写诊断分类。

分类（每个 fold × exchange × symbol）只用四类：`full` | `listing_first_bar` |
`skip_not_yet_listed` | `would_reject`。`skip_not_yet_listed` 的唯一条件是合法
`first_bar >= score_end`；`first_bar` 缺失/不可解析 → `would_reject`（reason=
`missing_or_unparseable_first_bar`），禁止归入 skip。预检与账户评估共用
`classify_fold_symbol` / `scoring_coverage_ok`（`validation_preflight.py`）。

### B1 — skip 行如何被闸门消费

1. `skip_reason=not_yet_listed` 的行排除在评分完备性分母之外（等价 PR#9 缺席：本折不要求
   该品种 scoring 连续、不进该折账户回放）。
2. 「全品种 `scoring_missing_bars==0`」类断言只对 `skip_reason` 为空/缺失的行成立；skip
   行单独计数（`skip_not_yet_listed_count` / `manifest.skips.not_yet_listed`）。
3. 终局 `manifest.json` / 报告限制节区分 `skips.not_yet_listed` 与真实覆盖失败 /
   `would_reject`；禁止把 skip 计成通过或失败。

### B4 — 晋级权威判定

`run_progress.json` 在每个 candidate × fold 完成时原子刷新（临时文件 + `os.replace`），
字段含 `phase`（`evaluating|finalizing|failed|done`）、`promotion_authority`（**恒为
false**）、`identity`、`completed_units`、`current_fold`、`completed_folds`（仅汇总）、
`elapsed_sec`、`skips.not_yet_listed`、`last_error`、`updated_at`。增量 CSV /
`run_progress` **禁止**写入 `passed` / `promote` / 晋级布尔。

读者判定「可谈晋级权威」的充要条件 = 终局 `manifest.json` 存在 **且**
`run_progress.phase == "done"`。`phase=failed` 即使有部分 CSV 也不算通过。

## 断点续跑（刀3 `--resume-dir`）

同目录按 `completed_units`（candidate×fold）续跑未完成评估，写回原报告 PATH，
禁止另开新 stamp 目录。正式与 smoke 均支持；正式仍禁 `--skip-okx`。

```bash
python3 strategy_validation.py \
  --account-contract experiments/account_contract.json \
  --universe-snapshot <原快照> \
  --resume-dir reports/strategy_validation_<时间戳>Z
# 或经 tools/validation_runner.py / scripts/run_validation_local.sh 透传同一旗标
```

冷启动首次写 `run_progress.json` 即带 `identity`（universe / contract / funding digest /
window / seed / coverage_semantics / code_fingerprint / experiment_registry_id）与
`completed_units`。每个 candidate×fold 成功落盘后原子更新 `completed_units`；
`completed_folds` 仅在该折全部应付 candidate 完成后汇总，**不得**用于跳过判定。

跳过权威 = `completed_units` ∩（`fold_metrics.csv` 与 `scoring_coverage.csv` 对应行存在且可解析）。
progress 有 unit 但 CSV 缺行/不可解析 → 该 unit **重做**并打日志，不整目录硬拒。
续跑前重算 identity 全等比对；任一不等 → 非 0，点名冲突键，**不删**已有进度。

| 情况 | 行为 |
|------|------|
| 终局 `manifest.json` 且 `phase==done` | 非 0，stderr 含「已完成，无需续跑」 |
| 无 `run_progress.json` | 硬拒 |
| 刀2-only 旧 progress（有 `completed_folds`、无 `completed_units`） | 硬拒；请用整包重放开新目录或等带 units 的新冷启动中断后再续 |
| `phase==failed` | 允许续跑：phase 写回 `evaluating`，从第一个未通过交集校验的 unit 起跑 |
| 完整 preflight 且 identity 匹配、`would_reject==0` | 跳过重预检 |
| identity 不匹配 | 硬拒，不重预检、不删进度 |
| 仅 preflight 缺失/损坏但 identity 匹配 | 重跑预检；`would_reject>0` 仍阻断（正式） |
| 同 PATH 已有活进程锁 | 硬拒，禁止双写 |

中途 `promotion_authority` 仍恒 false；仅终局 manifest ∧ `phase=done` 可谈晋级权威。
经 runner 带 `experiment_registry_id` 的原 run，续跑必须同 id；裸调续跑保持
`registry_missing`，不得借续跑补登变正式。

### 与整包重放工具对照

| | 刀3 `--resume-dir` | `resume_strategy_validation.py` |
|--|-------------------|----------------------------------|
| 目录 | **同一**未完成报告目录 | **新**报告目录 |
| 输入 | 含 `completed_units` 的 progress + 冻结 experiments | 冻结输入整包再跑 |
| 跳过 | 已校验的 candidate×fold | 通常不跳折（整评估重来） |
| 旧刀2-only 目录 | **硬拒** | 可用（开新树） |

## 数据源失败后的整包重放（新目录）

如果官方端点限流或单个归档路径失败，或目录只有刀2-only 旧 progress、无法用刀3 续跑，
先保留原报告目录，再运行：

```bash
python3 resume_strategy_validation.py \
  --report-dir reports/strategy_validation_<时间戳> \
  --account-contract experiments/account_contract.json \
  --reports-dir reports/replayed_accounts \
  --cache-dir runtime/backtest-data
```

该入口保留旧报告，在其目录之外建立**新**报告。它校验原生产配置、候选注册表、基线、
品种快照及哈希后，使用原区间和候选重新执行完整账户回放；旧逐笔 CSV 不能恢复账户
浮亏、资金约束或资金费。原实验已有账户合同的，必须提供同一 SHA 的合同；改变风险
或成本属于新实验，不能伪装为断点恢复。仅有旧逐笔诊断的线性实验需要新显式账户协议，
旧 `legacy_ratio_v1` 实验不能通过此入口变成账户验证。

重放已经看过的历史区间仍是已曝光样本；更换目录、修复代码或重建账户不会使它成为
未见过的样本外数据。缺失任一冻结品种或完整资金费来源，程序硬失败并保留阻塞原因。
**不要**把本工具与刀3 `--resume-dir` 混用或改名冒充。

## 三道门（v0.2 规格）

来源：`chan-formal-backtest-three-gates-spec-20261213.md`（v0.2 窄口复审稿，
sha256 `02fc955ca347ae1fb7b0f22c31598ac85331342769bf08dc742c0314222bd772`）。

身份：正式**研究规格与入口约定**，独立于发布冻结树。本章只落文档与校验约定，
**不授权**跑数、改 `main`、部署或改运行中参数。三道门对评审是强制检查项；
**过冒烟 ≠ 过门①／门②／门③。**

| 层 | 用途 | 允许入口 | 禁止 |
|---|---|---|---|
| **L0** | 快速证伪／诊断 | `research_smoke_*` / `vectorbt_poc_*` 等；产物 `RESEARCH_ONLY` | 写晋级 `candidate_strategy.yaml`；宣称可部署；冒充 L1 manifest |
| **门①** | 跨周期长样本裸策略经济性 | 只读／诊断报告目录；须事先登记窗与成本假设 | 用扫参「补」过门；把诊断窗叙述为新 OOS |
| **门②** | 路径证据（离场设计前置） | 事件研究表／路径分布产物 | 用 `exit_reason` 胜率替代；无路径证据调 TP/SL |
| **L1** | 账户路径晋级闸门 | `strategy_validation` + 冻结合同／宇宙／资金费；**须过门③全绿** | `skip-okx`；放宽 FDR；未登记碰已曝光窗当 OOS；全绿前写 candidate／实盘 |
| **L2** | 发布 | 人审 + 主人另授权 | 本章不涉及 |

权威数据仍只认本机 `experiments/`（合同 + universe + 资金费 sha）与 `runtime/backtest-data`；
VPS LIST／线上账本／未冻结缓存不作 L1 证据。

### 门① — 跨周期长样本裸策略经济性（强制阻断）

**裸策略**（本门唯一合格对象）= **仅**核心结构入场 + **单一**事先登记的基准离场；**不含**
后置过滤、冷却、白名单／黑名单、限笔／降频补丁或多参数网格。叠加上述任一层后，不得再自称
「裸策略」过门①。

对拟研究的裸策略，在**事先登记的跨周期、长样本**上评估**扣费前**单笔期望：

- 扣费前单笔期望 **≤ 0**，或
- 虽 > 0 但**未显著高于**「往返手续费 + 滑点」的成本地板（及登记声明计入的其它成本），

则**否决该假设方向**；**禁止**通过扫描参数、限笔、降频或其它补丁试图补救过门。

**成本地板**引用已冻合同语义，不新造费率：往返手续费 ≈ 2 × 单边 fee，往返滑点 ≈ 2 × slip，
以当次 L1／诊断登记绑定的合同 sha 为准，不得口头改费率。「显著高于」必须在**跑前**写死判定式
（例如扣费前均值 − 成本地板 ≥ δ，且 δ 与单侧检验／区间规则一并登记）；δ 或检验式未登记 →
**缺证阻断**，不得临场选定。**资金费**：诊断若涉及更高周期或更长持仓，跑前须显式声明成本地板
是否计入资金费，未声明 → 缺证阻断；L1 晋级路径**强制**含真实资金费（门③），与门①诊断声明
不得互相偷换。

**跑前必填**（缺任一项 → 缺证阻断；具体数值本章不擅定）：

- 周期集合、样本起止、品种／宇宙规则；
- 信号与成交假设（含是否用收盘／下一根开盘）；
- 成本地板、「显著」判定式、资金费是否计入的声明；
- 最小有效样本量 `n_min`；
- 最小时间跨度与市场状态覆盖要求（须事先写清如何度量；未写清 → 缺证阻断）；
- 确认对象符合裸策略界定。

**事后必出**：单笔扣费前收益分布、实际 n、相对成本地板的判定结果；时间切半与／或折窗敏感性结果。

**事后否决（门①不得放行）**：

- 实际 `n < n_min`；
- 时间切半或折窗出现**符号反转**（相对成本地板的优势方向不一致）；
- **单一爆发段主导**（主导定义未事先登记则缺证阻断；写清后触发则否决／记 fragile）。

**门①明确禁止**：

- 在 15m 上继续微调限笔／降频阈值以求「看起来过门①」；
- 把门①通过叙述为 L1 晋级或可部署；
- 将永久曝光窗 `2024-06-20→2026-06-20`（或其子区间 holdout）叙述为「新的长样本 OOS」；
- 以换 random seed 声称获得新样本外。

### 门② — 调止盈／止损前的真实路径证据（强制阻断）

在调整止盈、止损或任何离场结构**之前**，必须具备：

1. **真实 K 线路径**上的 **MFE／MAE 分布**（按入场后路径计算，字段与采样频率事先登记）；
2. **入场／离场归因**（为何入、为何出；规则可复算，禁止仅口述）。

**禁止**用账本或回测里的 `exit_reason` 胜率（如 `protection_reached`≈99% / `stop_loss`＝0%）
替代上述证据——该胜率为机制必然，无信号／离场优劣信息（LEDGER 复盘 R1）。

**证据最小集**：MFE／MAE 分位表（至少 p25／p50／p75）与样本 n；与拟议 TP／SL 距离的**触达率
反事实**（不加宽／不收窄的可计算对照）；入离场规则的可复算定义（单组事先参数；禁止同报告
网格扫离场）。

**路径先后序硬约定**：触达率反事实必须按**时间先后路径**判定，禁止仅用全持仓窗「最大 MFE」替代：

- 若路径**先触及 SL**，该笔**不得**再计入后续 TP／加宽止盈触达成功；
- 若**同一根 K 线（同 bar）**同时触及 TP 与 SL：按**保守原则判先触 SL**；若需否定该保守结论，
  必须下钻**更细粒度**路径核验（粒度事先登记），否则维持先触 SL。

无 MFE／MAE、无法重建路径、或触达率未遵守先后序约定 → **门②失败关闭**；此时只允许出
「数据缺口清单」，**不得**改离场参数上线或写入晋级候选。LEDGER-L0-A 已指出无路径证据时
「加宽止盈」不可先验成立，系列保持暂停；本门把该要求升格为正式规格强制项，不恢复 LEDGER 跑数。

### 门③ — L1 晋级与实盘前全绿（强制阻断）

#### 永久曝光窗与新 OOS 口径

`2024-06-20 → 2026-06-20`（及该窗上已发生的 L0／L1，含阶段2 T225416Z、Idea1／3 等）为
**永久已曝光历史**：该窗结果只可作机制／诊断叙述，**不得**叙述为新的样本外有效性。

主张新 OOS：必须**全新冻结**、且与 `2024-06-20 → 2026-06-20` 在**日历时间上严格不重叠**的
**未曝光**区间（例如未接触过的前瞻新增时段，或严格独立的未曝光历史外窗），并在跑前写入 P1
登记簿（含 `prior_exposure_note`）。**禁止**以更换 random seed 冒充新 OOS；禁止把永久曝光窗内的
子区间 holdout 标为新 OOS。

#### L1 全绿清单（缺一阻断）

在写任何晋级身份的 `candidate_strategy.yaml` 或触碰实盘之前，须**同时**满足：

| # | 要求 |
|---|---|
| 1 | **P1 实验登记簿**一行已存在，绑定本次假设／参数族／尝试预算 |
| 2 | **完整 BN + OKX** 账户路径（禁止 `skip-okx` 冒充晋级） |
| 3 | **真实资金费**证据绑定 + 合同内**滑点**语义（非零费率口头假设） |
| 4 | **FDR／多重比较**按既有晋级闸门；**禁止**放宽 q、事后删候选减比较集 |
| 5 | **全新冻结样本外**（与永久曝光窗时间不重叠的未曝光区间；跑前冻结登记） |
| 6 | **三类回撤硬上限**事先登记且回测报告出示未击穿（见下） |

#### 三类回撤硬上限及口径

单笔回撤、日内回撤、组合回撤三类必须**事先登记**，且回测报告出示未击穿。具体数值**不在本章
擅定**，须主人或合同／登记簿在跑前写死；**数值或口径缺一 → 缺证阻断**。口径至少写明：

- 单笔：按账户净值%还是名义%；
- 日内：切日时区（UTC 或 UTC+8）；
- 组合：峰谷 MDD（或其它事先定义）。

阶段2 负证据仍有效：`baseline_retained`、无候选过 FDR；不得因「接近」重开同候选碰 FDR。

#### 全绿前禁止

- 写入晋级 `candidate_strategy.yaml`；
- 实盘／改运行中策略参数／部署。

L0／诊断目录命名与字段必须与晋级权威隔离（既有 `RESEARCH_ONLY` 护栏继续有效）。

### 负面证据清单（必须写入任何新缠论试验）

- 阶段2：`baseline_retained`；无候选过 FDR
- L0 Idea1／3：否决不晋级
- 11-04 双孕线四组净收益为负（同族慎开）
- 2026-10-04：炼气不可整体验收
- 研究选向 C：先不立项跑数；新跑数须另开 item + 授权
- LEDGER-L0：B 构成效应＋剔爆发日归零＋bootstrap 含 0 → 不可升格；系列暂停
- 禁止：15m 限笔／降频微调作为过门手段

### 文档规范与 runner 强校验的边界

P1 登记簿四个字段 `gate1_verdict`、`gate2_path_evidence_ref`、`gate3_oos_window`、
`drawdown_hard_caps` 在规格／文档中为**晋升流程必填**。为避免文档与代码漂移，落仓后由
`tools/three_gates.py` 与 `tools/experiment_registry.py` 做 **fail-closed 强校验**
（`validate_authority` / `make_record` / `append_record` / `write_sidecar`）：

- **代码校验**：字段缺失／null／空白／类型非法／结构不符；`gate1_verdict` 非通过值；
  `gate2_path_evidence_ref` 非 `path + sha256` 结构；`gate3_oos_window` 不可解析、
  `start >= end`、或与永久曝光窗有任何接触／重叠（两个端点亦不得接触）；
  `drawdown_hard_caps` 三类缺任一类，或任一类缺数值／缺口径（含日内未声明**合法**切日时区）。
  另：晋升行必须 `status == "succeeded"`、`prior_exposure_note` 必须是非空 string、未知 `status`
  一律拒绝；sidecar（`registry_record.json`）写入前同样校验，不能绕过门禁。任一不通过即拒绝进入
  promotion，且**写入前拒绝**（登记簿与 sidecar 文件都不被创建／改写）。
- **代码不校验**：δ、`n_min`、回撤上限的具体数值是否合理；证据字节是否真实存在；
  研究结论是否成立。这些仍由评审按三道门清单复核。
- **历史兼容**：非晋升历史行不带新字段仍可读（`iter_records` / `latest_record` /
  `is_formal_conclusion` 不拒绝），但**不能被晋升**——`append_record` 在写入前拒绝缺字段的
  `promotion_candidate` 行；`registry.promotion_gate_errors(row)` 可只读列出不可晋升的原因。
- **本次未改动**：`strategy_validation.py` 写 `candidate_strategy.yaml` 的既有判定
  （`allows_authoritative_candidate_path`）不在四字段强校验范围内——该文件是 L1 研究产物
  （仍为 `RESEARCH_ONLY`），晋级身份由登记簿 `promotion_candidate` 行决定；「门③全绿前禁止写
  晋级 candidate」仍由流程与评审约束，既有 L0／裸调不写 candidate 的护栏不变。
- 字段形状与取值词表见 [experiments/registry/schema.md](../experiments/registry/schema.md)。

## L0 研究/冒烟层

快速冒烟与 VectorBT 快速筛选属于 **L0 研究层**，输出目录与权威标记都与正式验证分开，
冒烟通过不代表晋级通过。入口、输出约定与防混层护栏见
[L0_RESEARCH_WORKBENCH.md](L0_RESEARCH_WORKBENCH.md)。
