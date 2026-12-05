# 多文件 JSON/JSONL 状态发布操作单（跨文件一致性边界与兼容检查）

- 记录日期：2026-12-05
- 状态目录现状（只列目录/大小/时间，**未读内容**）来自监工只读核查报告 **v2**：
  `/Users/meta-lin/.orca/bots/bot-2/reports/crypto-monitor-20261205/verification-report-20261205-v2.md`
  （188 行，sha256 `365b35916db7545e381660113525bebd4d5adf829c0a8d1ce5d988ec735383d9`）。
  v1 报告 `verification-report-20261205.md` 仅保留为历史对照；状态目录清单在 v2 中未变，
  但**证据边界**以 v2 为准（见 `docs/RELEASE_BASELINE_20261205.md` 第〇节）。
- 宿主状态卷：`/opt/crypto-project/runtime`。**未见 SQLite 库文件**（无 `.db`/`.sqlite`），
  状态为多文件 JSON/JSONL + 锁文件。
- 本文件是**方案**，不是执行记录：本轮**没有**停写、没有静默窗口、没有线上快照、没有状态备份。

下文"写入顺序 / 去重约束 / 读取兼容边界"中，凡标注"（候选代码）"的，均可在候选仓对应文件里核对；
凡标注"（未核实）"的，必须在实施前只读确认，不得凭推测填写。

---

## 0. 通用规则

1. **一致集合**：同一组内的文件必须作为**一个集合**处理。逐文件热拷贝会得到互相矛盾的状态。
   未来做离线备份时，必须在同一个静默窗口内取得整组，或使用应用支持的一致快照机制。
2. **原子替换**：候选代码对单文件写入一律使用"临时文件 + `os.replace`"（`runtime_utils.atomic_write_text`、
   `product_settings.atomic_json`、`pattern_runtime._persist`、`signal_engine_state._save`）。
   因此单文件不会出现半截内容；但**跨文件**没有事务，顺序就是一致性边界。
3. **去重优先于恢复**：恢复旧 checkpoint/队列/账本不是默认回滚动作。旧产物配新状态可能造成
   重复通知或账目破坏。默认回滚是**回滚镜像**，状态保持前滚；确需恢复状态时必须有
   一致性边界 + 去重校验。
4. **不补造**：不强行补造不存在的 WAL/SHM；不补填无法证明的 SHA；不把未执行的动作写成完成。

---

## 1. 通知队列与锁：`feishu-outbox.json` + `feishu-outbox.json.lock`

- 现状（只读）：`feishu-outbox.json`（5.6 MB，13:33 更新）+ `feishu-outbox.json.lock`；另有 `feishu-config.json`。
- 写入顺序（候选代码 `automatic_notifications.py`）：
  `Outbox.save()` 先写 `feishu-outbox.json.tmp`、`flush`、`fsync`，再 `replace` 到目标；
  `.lock` 由 `SenderLease` 用 `fcntl.flock(LOCK_EX|LOCK_NB)` 持有，**同一时刻只允许一个发送者**。
- 去重约束（候选代码）：
  - 观察提醒去重存储是 `data["alerts"]`，键为**未加前缀**的 alert key（`observation:<round>:<symbol>`）；
    入队键为 `alert:<alert key>`，`message_id = sha256(入队键)[:24]`。
  - `observation_cursor` 记录 `path/device/inode/offset/anchor_sha256/skip_partial`；
    轮转（`.1…`）按 inode 匹配后**先排空未读旧文件**再读新文件；缺失历史只标记 `observation_gap`，
    不假装完整恢复。
  - 单个 `observation_batch` 内若出现重复 alert key，整批判为 `InvalidObservationBatch`，**在任何子项入队之前**拒绝。
  - `delivery_history` 上限 200 条；PR #3 新增 `feishu_code` 字段，旧队列按"无业务码证据"补 `None`，不从文本推断。
- 读取兼容边界：
  - 旧队列文件可被新代码读取（`alerts`/`delivery_history`/`feishu_code` 都有升级路径）。
  - **新代码写出的队列能否被旧镜像读取未核实**。若发布包含队列结构变化，必须先在隔离副本上
    验证"旧产物能读取新写入状态"，否则不能原地回滚。
- 备份/恢复注意：`.lock` 是运行期句柄，**不要**把锁文件当作状态的一部分去"恢复"；
  恢复时只恢复 `feishu-outbox.json`，并在隔离副本上验证 `Outbox` 能加载且不重复入队。

## 2. 信号与观察恢复：`signal_events.jsonl`（+ 轮转 `.1`–`.5`）+ `signal_events.jsonl.observations.json`

- 现状（只读）：`signal_events.jsonl`（9.6 MB）+ 5 个轮转 `.1`–`.5`、`signal_events.jsonl.observations.json`（观察检查点）。
- 写入顺序（候选代码）：
  - `runtime_utils.append_jsonl` 追加一行；超过 `EVENT_LOG_MAX_BYTES` 时按 `EVENT_LOG_BACKUP_COUNT`（默认 5）轮转；
    **若文件尾部不是换行，先补一个换行**，把被打断的记录保留为独立非法行，不与下一条合法事件拼接。
  - 观察批次顺序是**先写 journal，后改 checkpoint**：`commit_observation_rounds()` 先
    `append_event_to_disk(batch)`，成功后才把该轮从 `state.observation_pending_rounds` 移除并
    `save_observation_checkpoint()`。因此进程若停在两次写之间，**journal 是权威**。
  - `signal_events.jsonl.observations.json` 由 `atomic_write_text` 原子替换。
- 去重约束（候选代码）：
  - `restore_observation_checkpoint` 从 journal 里收集 `type == "observation_batch"` 的
    `event_key`（去掉 `observation-round:` 前缀）作为 `committed`；**已提交的轮不再重建**，
    也不为其中的 `support`/`indicator` 原始事件恢复发送（PR #3 修复点）。
  - 未提交轮按 `round_id` 重建，并按 `event_key` 去重（同一 `event_key` 不重复追加）。
  - 指示器键空间为 `sent_alerts`（由 `indicator_keys` 的值更新），支撑结构键为 `<symbol>:<interval>`。
  - **定向回归**：`tests/test_release_notification_idempotency.py` 固定了"崩溃窗口不重复发送"与键空间。
- 读取兼容边界：
  - `signal_events.jsonl` 是**追加型**日志，新旧镜像都能读旧行；但 `observations.json` 的
    `support_states`/`indicator_keys`/`pending_rounds`/`active_round` 结构有严格校验，
    损坏时**保留原字节**并暂停观察提醒（`module_errors["observations"]`），不覆盖、不删除。
  - 轮转文件与游标身份（device/inode/anchor）绑定；用 `copytruncate` 或跨文件系统搬运会触发
    从 0 重读 + 去重，或标记 gap。**未来做状态备份时必须整组一起取（含 `.1`–`.5` 与 `.observations.json`）**。

## 3. 形态观察：`pattern-observer.json` + `pattern-observer-revisions/`

- 现状（只读）：`pattern-observer.json`（1.1 MB，13:30 更新）+ `pattern-observer-revisions/`。
- 写入顺序（候选代码 `pattern_runtime.py`）：
  - `_persist` 写 `.<name>.<pid>.tmp` 后 `replace` 到 `pattern-observer.json`。
  - 发生 `PatternHistoryRevision` 恢复时，**先把原字节归档**到
    `pattern-observer-revisions/<sha256>.json`（临时文件 → `fsync` → `chmod 0444` → `os.link` → 目录 `fsync`），
    **再**写新的 `pattern-observer.json`。归档路径已存在且字节不同 → `PatternRecoveryArchiveConflict`（拒绝覆盖）。
- 去重约束（候选代码）：批次身份为 `pattern-round:<sha256(identity 列表)[:24]>`，
  其中 identity 为 `<id>:<stage>:<bar_close_time>`；事件键为 `pattern:<id>:<stage>:<bar_close_time>`。
  历史回填/预热事件不得进入实时通知批次（`pattern_validation` 校验）。
- 读取兼容边界：`pattern-observer.json` 结构由 `pattern_observer`/`pattern_validation` 严格校验，
  未知或不一致的 checkpoint 会被拒绝（`rejects_unknown_or_inconsistent_checkpoint`），
  损坏文件**不被覆盖**。因此旧镜像读新状态是否兼容必须在隔离副本上验证。

## 4. 宇宙与快照：`paper-universe.json` + `paper-universe-snapshots/`

- 现状（只读）：`paper-universe.json` + `paper-universe-snapshots/`；另有 `watchlist.json`。
- 写入顺序（候选代码 `paper_universe.py`）：**先写快照，后写主文件**——
  `atomic_json(<stem>-snapshots/<snapshot_id>.json, data)` 然后 `atomic_json(self.path, data)`。
  `snapshot_id = sha256(json.dumps(data, sort_keys=True))[:16]`，即**内容寻址**。
- 去重约束：同一内容得到同一 `snapshot_id`，重复刷新不会产生矛盾快照；
  `refresh` 在 `status()["ready"]` 或 `now < next_attempt` 时直接返回，失败时记录错误并暂停新开仓。
- 读取兼容边界：主文件与快照必须成对取得；只恢复主文件而不恢复对应快照，会让"当前宇宙"
  与"可审计快照"脱节。**未核实**宿主上快照目录的保留策略（是否清理旧快照）。

## 5. 信号引擎状态：`signal-engine-state/`

- 现状（只读）：`signal-engine-state/`。
- 写入顺序（候选代码 `signal_engine_state.py`）：checkpoint 用
  `.<name>.<pid>.<tid>.tmp` + `fsync` + `replace`；payload 内含 `schema_version`、`identity`、
  `strategy_config`、`state`，并带 `sha256` 摘要（`{"payload": ..., "sha256": ...}`）。
  **可执行决策**额外先写 `signal-engine-state/decisions/<stem>-<last_close>.json`（决策输入），
  再提交 checkpoint；因此存在"输入已写、checkpoint 未提交"的孤儿输入恢复路径。
- 去重约束：checkpoint 身份含品种、周期、命名空间、实际执行版本与执行配置 revision；
  相同 closed bar 重复扫描返回首次响应；倒退时间、损坏 checkpoint 或写入失败拒绝新信号；
  原子写失败回滚内存状态；不同代码/配置版本**不自动继承**旧候选。
  决策输入文件已存在且内容不同 → `recorded decision input differs; preserve original artifact`（拒绝覆盖）。
- 读取兼容边界：`schema_version` 与 `sha256` 校验失败即拒绝（fail closed）。
  **新镜像写出的 checkpoint 能否被旧镜像读取未核实**；若 schema 变化，必须先给兼容与恢复方案。

## 6. 模拟交易账本：`strategy_trades.json`

- 现状（只读）：`strategy_trades.json`（1.7 MB）。
- 写入顺序（候选代码 `app.py`）：`save_strategy_trades` 用 `atomic_write_text` 整文件原子替换。
- 去重约束：持仓更新先验证整批未消费 K 线——完全重复的 close time 幂等，冲突重复拒绝；
  账本存在但读取/JSON/结构校验失败时**保留原字节**、记录 ledger fault、拒绝注册与自动更新，
  **不删除账本**让系统假装从未持仓。
- 读取兼容边界：`return_model` 为 `None` 与缺失在统计上必须保持区分（`calculate_strategy_stats` 已按
  `"null"` 与 `LEGACY_RATIO_V1` 分组；`tests/test_review_monitor_faults.py` 覆盖）。
  旧持仓保留开仓时的费用、止损与版本；新退出另记当前 `exit_engine_version`。
  **旧镜像能否读取新写入账本未核实。**

## 7. 运行设置：`runtime-settings.json` + `settings-versions/`

- 现状（只读）：`runtime-settings.json` + `settings-versions/`。
- 写入顺序（候选代码 `product_settings.py` `save()`）：**先写历史，后写主文件**——
  `atomic_json(settings-versions/<current.revision>.json, current)`、
  `atomic_json(settings-versions/<doc.revision>.json, doc)`，最后 `atomic_json(self.path, doc)`。
- 去重约束：`expected_revision` 必须等于当前 `revision`，否则 `SettingsConflict`（乐观并发）；
  `version(revision)` 要求 `revision` 为 16 位小写十六进制。
- 读取兼容边界：`config_revision`、`config_engine_version` 与实际 `engine_version`、
  `execution_revision` 分开保存；旧配置经完整性与类型校验后可使用**显式兼容默认值**，
  新增字段列在 `strategy_defaults_applied`，**不改写原配置字节**。
  设置损坏时停止采用新配置并要求恢复有效版本。

## 8. 监工列出但本操作单未展开的项

`monitor-faults.json`、`monitor-faults.jsonl`（5.6 MB）、`feishu-config.json`、`watchlist.json`、
`research-runs/`、`jindan-v1/`、`backtest-data/`、`child-signal-analysis-*`、`regime-analysis-cache/`。
这些在现状目录里存在，但**内部结构与跨文件一致性本轮未检查**。任何涉及它们的备份/恢复方案
都必须先做只读结构清点，不得凭目录名推断。

---

## 9. 待核查（不执行、不读内容）

- `legacy_okx_drain.py` 与 `legacy-drain.env`（宿主上为 root-only）：**与 `research_only` 边界的关系待核查**。
  本轮未读其内容、未执行、未评估其是否可能下单或写状态。列为发布阻断项之一，直到完成只读评审。
- 状态文件的 **schema 版本**未核实：现状只看到目录、大小、时间，没有读内容，也没有版本标记。
  模板 `deploy/release-manifest.template.json` 的 `state_schema_version` 因此保持 `null`。

---

## 10. 未来离线镜像/状态备份（**尚未执行，不得写成完成记录**）

以下为**计划**，执行前需要单独批准；每一项都写明存放路径、校验方式、责任人占位。
责任人一律写"待指定"，不得由本文件替主人指派。

| 项目 | 存放路径（待批准） | 校验方式 | 责任人 | 状态 |
|---|---|---|---|---|
| 当前运行镜像离线产物 | 待指定（不得放在工作区或仓库内） | `docker save` 产物的 sha256 + 载入后 `docker image inspect` 的 ID 与 `sha256:1ef575f4…` 比对 | 待指定 | **未执行** |
| 状态一致集合备份 | 待指定 | 每文件 sha256 清单 + 组内跨文件一致性校验（见第 1–7 节）；在隔离副本上验证可读 | 待指定 | **未执行** |
| 镜像与源码对应清单 | 待指定 | 镜像内逐文件哈希清单 vs 源码同一路径哈希 | 待指定 | **未执行**（现状已比对范围只有：镜像标签声明的 revision、容器 `/app` 根目录 50 个 `.py`、抽查的 14 个非 `.py`、`/api/health` 指纹；全镜像与 `public/site` 构建产物未比对） |
| 完整构建来源记录 | 待指定 | 构建上下文来源、构建主机、构建日志、build args | 待指定 | **未执行**（现状均不可取得；`docker history` 未显示 ARG 只记为"不可取得"，不证明没有使用过 build args） |
| 发布记录（含清单） | 待指定 | 清单内 `verified_scope`/`unverified_scope` 逐项复核 | 待指定 | **未执行** |

在上述任一项完成之前，"无当前运行镜像离线恢复产物""状态缺少一致性边界与去重校验方案"
"完整构建来源仍有未验证边界"仍是**发布阻断**条件（见 `docs/RELEASE_BASELINE_20261205.md`
与方案 v1.1 第三节）。**不得**用抽样结果推出全量结论；证据不足就写"未验证"。
