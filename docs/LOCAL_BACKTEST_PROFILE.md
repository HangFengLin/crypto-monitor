# 本机回测档位（MacBook Air M5 / 16 GB）

本页只记录**本机运行策略**，不是数据或验证口径；正式输入的权威仍是
`experiments/universe_snapshot.json` 与 `experiments/account_contract.json` 的字节 sha256。

## 机器

- Apple M5，10 核（4P+6E），16 GB 内存
- 研究根：`New project`；缓存体量以本机 `du -sh runtime/backtest-data` 为准（2026-12 实测约 2.7 GB）
- 跑前检查：可用内存建议 > 6 GB；磁盘可用 > 30 GB；**不要与第二次全池 validation 并行**

## 正式全池推荐参数

```bash
python3 strategy_validation.py \
  --universe-snapshot experiments/universe_snapshot.json \
  --account-contract experiments/account_contract.json \
  --start 2024-06-20 --end 2026-06-20 --seed 20260620 \
  --bootstrap-iterations 2000 \
  --cache-dir runtime/backtest-data \
  --reports-dir reports \
  --data-workers 4 \
  --evaluation-workers 4 \
  --data-executor process
```

- 代码默认 `--evaluation-workers` 上限为 8；16 GB 跑全池账户回放建议用 **4**，降低与 IDE/浏览器叠跑时的 OOM 风险。
- 内存仍紧：改 `--data-executor thread` 且/或 `--evaluation-workers 2`。
- 正式模式禁止 `--skip-okx`。

## L0 研究 / 冒烟

- 冒烟用 `--smoke`；只有诊断才允许 `--skip-okx`。
- 任何 VectorBT/PoC 结果保持 `RESEARCH_ONLY`，不得当作晋级权威。

## 本机取证旁路（网络现实）

- Binance fapi 在本机网络曾返回 HTTP 451：复用已授权证据包、GitHub Actions 或旁机取证，须明文出处。
- OKX download-center 查询区间 > 6 个月会被拒绝：正式取证逻辑按 ≤ 90 天分片（代码债跟踪中）。

## 证据目录

- `experiments/**` 为本地证据，仓库 `.gitignore` 忽略；权威为合同/快照/各文件 sha256。
- 模板见 `experiments/README.md`。

## 成功标准

- 用上述 workers 跑完一趟正式全池不 OOM。
- 同一 tree + 同一 experiments sha 下关键结论可复现。
