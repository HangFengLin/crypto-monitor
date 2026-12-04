# 历史研究归档入口

这些目录保存当时的协议、脚本与结果，不参与监控服务启动。把文件收回同一条审查线，不代表采纳策略，也不代表历史实验已被复现。

- **十月研究。** 从[研究目录索引](RESEARCH_ARCHIVE_20261025.md)进入各项目及报告。来源是原始提交 [`5605875`](https://github.com/HangFengLin/crypto-monitor/commit/560587509e41d23df4cca62acbcce03dad4ea734)。部分输入行情、账户账本与明细从未入库；保留原路径与摘要，不用新生成的数据替代冻结输入。
- **CHAN3_V1。** 读[原报告](chan3_v1/REPORT.md)时请同时看[运行后口径说明](chan3_v1/POST_RUN_NOTE.md)。原结论是 **REJECT**。仅提取 [`c88c9bc`](https://github.com/HangFengLin/crypto-monitor/commit/c88c9bcb88f3e6d73047f2a398cff954687934d4) 的 19 个研究文件；该分支继承的 VPS 发布改动未被带入。

要验证仓库内保存的文件是否仍与 CHAN3 原始清单一致，无需联网或重跑回测：

```bash
python -m unittest discover -s tests -p 'test_chan3_archive_integrity.py'
```

该检查固定两份清单本身的 SHA-256，并逐项核对清单列出的已归档协议、代码、结果与报告。它不证明外部历史行情仍可获得或研究结论正确。冻结文件不就地格式化；后续研究请使用新的目录或版本。

**在其他检出目录运行测试：** `test_t28_cross_period` 和 `test_t28_equal_risk` 使用临时协议副本，让测试从当前仓库读取源文件和成本表。副本沿用原协议记录的 SHA-256，不需要创建原 Mac 目录。修复只涉及这两份合成测试的输入准备；历史协议、研究脚本和报告保留原样，未入库的真实行情仍是历史复现的限制。
