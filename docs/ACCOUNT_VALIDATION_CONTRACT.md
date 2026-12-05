# 正式研究账户合同

`strategy_validation.py --account-contract <JSON>` 使用显式冻结账户协议。程序不替项目
所有者选择资金规模、风险预算或滑点；缺少合同会在正式研究获取数据之前拒绝运行。
合同不修改 `config.yaml`，也不授权下单。网络冒烟可不提供合同，其结果仅为逐笔诊断。

顶层字段：

| 字段 | 要求 |
| --- | --- |
| `schema_version` | 整数 `1` |
| `research_only` | 布尔值 `true` |
| `mark_frequency` | 字符串 `bar_close` |
| `execution` | 下表全部字段，不接受额外执行字段 |
| `funding_evidence` | 按 `binance`、`okx` 和各自冻结品种绑定的来源文件 |

`execution` 字段：

| 字段 | 类型和约束 |
| --- | --- |
| `initial_equity` | 有限正数；账户初始资金 |
| `risk_fraction` | `(0, 1]`；每次入场的初始止损风险预算 |
| `max_positions` | 正整数；最多并发持仓数 |
| `max_risk_fraction` | `(0, 1]`；全账户初始风险占用上限 |
| `direction_risk_fraction` | `(0, 1]`，或 `long`、`short` 各自的上限映射 |
| `fee_rate` | `[0, 1)`，须与冻结 CLI 参数相等 |
| `slippage_bps` | `[0, 10000)`；与手续费分别建模 |
| `max_hold_bars` | 正整数，须与冻结 CLI 参数相等 |
| `reward_risk` | 有限正数，须与冻结 CLI 参数相等 |
| `stop_mode` | `structure_atr` |
| `return_model` | `linear_usdm_v1` |

账户引擎还限制总名义持仓不超过资金；不会因多币并发让每笔都占用同一份完整资金。
该研究账户不是交易所保证金、杠杆或强平模拟。最大回撤来自统一时间轴的收盘盯市，
包含持仓浮盈亏；它不是 tick 级或盘中极值回撤。

每个资金费绑定的形状如下，尖括号表示必须替换的证据，不是默认值：

```json
{
  "binance": {
    "<冻结品种>": {"path": "<来源文件路径>", "sha256": "<文件字节SHA256>"}
  },
  "okx": {
    "<冻结品种>": {"path": "<来源文件路径>", "sha256": "<文件字节SHA256>"}
  }
}
```

相对路径以合同所在目录解析。来源文件必须包含准确的 `symbol`、`exchange`、
`market="linear_perpetual"`、对应交易所的 `source`、`complete=true`、`gaps=[]`、
非空 `raw_records` 和 `records`。原始结算字段 `fundingTime`、`fundingRate`、
`markPrice` 必须逐条对应规范化 `time`、`rate`、`mark_price`，不得重复结算。
不能用 Binance 文件满足 OKX 的资金费要求，也不能用信号输入里的最后费率代替结算。
新 Binance 采集文件保留原始记录并声明市场身份；旧文件不会自动改写或补造身份。

## OKX 资金费证据的生成方式

`load_funding` 要求每条 `raw_records` 同时有 `fundingTime`、`fundingRate`、`markPrice`。
OKX 官方资金费归档（下载中心 `module=3`）只有 `instrument_name,funding_rate,funding_time`，
**没有 mark price**；K 线归档是成交价而不是 mark price。因此 OKX 证据由
`research_funding_data.collect_okx_funding(symbol, inst_id, start, end, ...)` 生成：

- 资金费：`historical_market_data.fetch_okx_funding_history(inst_id, start, end)`（官方月度归档 + 公开 REST 尾部）。
- mark price：`historical_market_data.fetch_okx_mark_price_candles(inst_id, start, end, bar="4H")`，
  公开只读接口 `/api/v5/market/history-mark-price-candles`；`limit=100`，用 `after` 向前翻页
  （返回早于 cursor 的 bar），只保留 `start <= ts < end` 且 `confirm == "1"` 的行。
- 取值规则：结算时刻 `T` 取资金费 `fundingTime`；`mark_price(T)` 等于 **`ts == T` 的 mark K 线的 `open`**。
  K 线 `ts` 是 bar 起始时刻，`open` 即结算整点的 mark price。**不做任何插值、不用相邻 bar 的 close 兜底、
  不用成交价/指数价、不用其它交易所的 mark price。**
- 诚实标注：该值是"结算时刻 mark K 线 open 的重建值"，**不是**资金费接口原生的 `markPrice` 字段；
  证据固定写 `mark_price_field="open_at_settlement"` 并附 `mark_price_note` 说明。
- 品种绑定：证据 `symbol` 必须与 `universe_snapshot` 的 `symbol` 一致（如 `BTCUSDT`），`inst_id`
  必须来自冻结快照的 `okx_inst_id`（如 `BTC-USDT-SWAP`），两者分别记录；程序不会由 symbol 猜测拼接 `inst_id`。

缺口语义（任一出现即 `complete=false` 并逐条写入 `gaps`，绝不写 0 或插值）：

| gap reason | 含义 |
| --- | --- |
| `settlement_not_on_mark_bar_grid` | 结算时刻不在 mark bar 网格（如 4H 网格下的 07:00）；**不得就近取 bar** |
| `missing_mark_price` | 结算时刻没有 mark K 线 |
| `unconfirmed_mark_price` | 该 K 线 `confirm != "1"` |
| `invalid_settlement` | 资金费行缺字段，或 rate 非法/非有限 |
| `invalid_mark_price` | mark 值非法、非有限或不大于 0 |

`complete=true` 只在"窗口内每个资金费结算都有已确认 mark"且"资金费与 mark 分页都覆盖到请求区间"
时成立。分页预算耗尽只能 incomplete：`incomplete_reason` 分别记 `page_budget_exhausted`（资金费）
与 `mark_price_page_budget_exhausted`（mark）；分页已覆盖但存在 gap 时记 `gaps_present`。
资金费行重复或不前进、mark 分页不前进或重复页都会抛 `ValueError`（fail closed）。
`raw_records` 与 `records` 严格 1:1、按时间排序、无重复结算；`exchange="okx"`、
`market="linear_perpetual"`、`source` 含 `okx`。

缓存与来源：mark K 线按 `okx/swap/mark_price_candles/<bar>/<instId>/history/<start>_<end>.json`
落盘（键同时含 endpoint 与 bar），只有分页覆盖到请求区间时才写缓存，预算截断的结果不会入缓存；
429 与网络错误沿用 `data_client.read_json_url` 的有界退避。

正式执行先准备完整冻结品种池，再检查来源和资金费覆盖；任一缺失会阻断筛选。完整性
声明和哈希证明的是调用者提交的来源绑定，仍需独立核对历史覆盖及实际发布时点。
实际结算以持仓数量 × 结算 mark price × rate 计入现金，按多空方向取符号。

每次回放保存 `account_replays/`，绑定评分及预热输入、事件、资金费来源 SHA、策略配置、
账户合同、窗口、交易所、成本倍数和执行源码 SHA。逐笔记录净损益须与最终账户净值
变化对账。成本压力重新运行账户，手续费率和滑点各乘二；资金费源不变。

## 按品种上市首 bar 起评分（覆盖语义）

`run_account_window` 对每个品种 s 使用：

```
first_bar(s) = 数据集中该品种首根真实 bar 的 open_time（不合成、不前向填充）
eff_start(s) = max(score_start, first_bar(s))
```

- 评分/账户窗口是 `[eff_start(s), score_end)`。硬门槛按品种保留：
  `eff_start(s) <= open_time < score_end` 的 bar 必须非空、首 bar open 等于 `eff_start(s)`、
  末 bar close+1 等于 `score_end`、`len(selected)*step == score_end-eff_start(s)`；
  **上市后任何内部缺口仍然拒绝**，不合成、不填充、不缩池、不挪全局窗口。
- `first_bar(s) <= score_start` 的品种 `eff_start == score_start`，数据、事件、逐笔结果和
  净值与改动前逐字节一致（黄金回归）。
- 前一根 bar（`eff_start - step`）只作为执行参考；晚上市品种没有这一根时直接省略。
- 信号预热不变：`ProjectSignalEngine.detect` 在 `len(ready) < 100` 时返回 wait，调用方的
  `ready[-250:]` 只是传递上限，不是门槛；不引入 `first_bar + 250*step`，也不加严。
- 资金费不放松：`_funding_calendar` 仍按每品种自身 bar 覆盖校验
  `complete is True and start <= bars_start and end >= bars_end`。晚上市品种的既有证据
  （`start` 为研究窗起点、`records` 起于上市之后）在 `bars_start = first_bar(s)` 下通过；
  上市后缺任一所需结算（例如证据 `start` 晚于该品种首根 bar）仍然拒绝。
- `data_coverage.csv` 的全局列（含 `funding_coverage`、`kline_coverage`）是**含上市前区间**
  的诊断比，不是本评分闸门；本闸门只看上市后。

审计产物：每次正式运行额外写 `scoring_coverage.csv`，每个 (exchange, symbol, fold) 一行：

```
exchange,symbol,fold,scoring_start,scoring_end,scoring_expected_bars,scoring_bars,scoring_missing_bars,coverage_semantics
```

`scoring_start`/`scoring_end` 为 UTC 毫秒时间戳，`scoring_expected_bars = (scoring_end - scoring_start)/step`，
`scoring_missing_bars` 必须为 0，`coverage_semantics` 固定为 `per_symbol_listing_first_bar`。
`manifest.json` 同时写入 `coverage_semantics`、`coverage_semantics_authority`、
`coverage_semantics_note` 三个字段；该语义**不是** 20260621 旧报告的语义。

原合同的完整字节 SHA 随实验冻结。同一协议恢复允许移动合同路径，但不允许改变风险
或成本数值；报告恢复始终写入新目录。已曝光样本仍然已曝光，程序生成候选文件只表示
满足既有研究筛选条件，不能证明新样本外有效性或授权交易。
