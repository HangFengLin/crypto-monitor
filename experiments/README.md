# experiments/（本地冻结验证输入，模板）

本目录是**本机**正式 `strategy_validation` 的冻结输入包，不是公开证据库，也不是发布产物。
仓库只跟踪这个模板；`experiments/**` 的证据文件（universe 快照、`account_contract.json`、
`funding_evidence/**`）一律不入库。

## 布局约定

```
experiments/
  universe_snapshot.json     # 冻结 universe 快照（字节 sha256 由运行方记录）
  account_contract.json      # 冻结账户/成本合同 + funding_evidence 绑定（path + sha256）
  funding_evidence/binance/  # 每品种资金费原始证据（大文件，不入库）
  funding_evidence/okx/      # 同上（OKX，markPrice 按结算时刻 K 线开盘重建）
  load-validation.json       # load_contract/load_funding 验收输出（可选）
  registry/                  # P1 实验登记簿模板（README + schema）；JSONL 本机不入库
```

## 权威身份

- `account_contract.json` 内逐品种 `path + sha256` 是证据绑定；快照与合同的**字节 sha256** 由运行方
  记录并在报告/manifest 中引用。
- 本模板不含具体 sha、机器路径或证据内容——那些属于运行机器上的本地输入。

## 验收

```
validation_account.load_contract(args)     # 合同 schema/固定项/执行九字段
validation_account.load_funding(contract, experiments_dir, venue, symbols)  # 逐品种 path+sha256
```

两者都通过，才说明本地输入包自洽；仍**不等于**晋级或可发布。

## 禁止

- 不把 `funding_evidence/**`、`account_contract.json` 真值或任何证据大文件提交进本仓。
- 不改证据字节或已记录的 sha；重生成时走新窗口/新合同并另留审计记录。
- 本目录不是可发布证据；正式晋级与部署仍须另行授权。
