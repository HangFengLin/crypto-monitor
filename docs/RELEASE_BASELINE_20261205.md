# 发布基线记录：current（线上现状）与 candidate（本候选）

- 记录日期：2026-12-05
- 记录人：编码经理（Orca worker）
- **证据来源（采用 v2 证据边界）**：
  `/Users/meta-lin/.orca/bots/bot-2/reports/crypto-monitor-20261205/verification-report-20261205-v2.md`
  （188 行，sha256 `365b35916db7545e381660113525bebd4d5adf829c0a8d1ce5d988ec735383d9`，已本机核对一致）。
  v1 报告 `verification-report-20261205.md` **仅保留为历史对照**，本文件的措辞不采用 v1 的
  "整镜像等同"与"重启随 tag 换版"表述。
- 本文件**不是**部署记录：本轮没有部署、没有重建、没有重启、没有写线上元数据、没有推送。

两栏含义：

- **current** = 线上 VPS 的现状，**只写监工已只读核实的事实**；未核实的一律写"未验证/不可取得"。
- **candidate** = 本地隔离候选仓 `candidate/release-integration-20261205` 的事实，由本轮本地命令得出。

---

## 〇、证据边界一览（已比对 / 未比对）

**已比对（本轮唯一可用的对应关系证据）**

1. 镜像**标签声明**的 `org.opencontainers.image.revision = c47a2423d1dd933139ae498e85254fb5dc1a6770`
   —— 这是**标签声明，不是内容证明**。
2. 容器 `/app` **根目录 50 个 `.py`** 的 sha256 与本地 `c47a242` 一致，无多出、无缺失。
3. **抽查的 14 个非 `.py`** 文件与 `c47a242` 一致：`Dockerfile`、`docker-compose.yml`、`pyproject.toml`、
   `config.yaml`、`requirements.txt`、`locks/runtime-py311-linux-x86_64.txt`、
   `sites/lianqi/app/pattern-monitor.tsx`、`sites/lianqi/app/lianqi-dashboard.tsx`、`public/app.js`、
   `deploy/jindan-v1/OPERATIONS.txt`、`deploy/jindan-v1/Dockerfile.web`、`docs/PATTERN_OBSERVATIONS.md`、
   `tests/test_pattern_observer.py`。
4. 线上 `/api/health` 的 `code_fingerprint = 710415e47faec72b`；按 `c47a242` 的
   `runtime_utils.code_fingerprint` 算法对 12 个文件本地计算得同一值，**且这 12 个输入文件
   （11 个根目录 `.py` + `docker-compose.yml`）都在上述已比对范围内**。

**未比对 / 未验证（不得用抽样结果推出全量结论）**

- 全镜像其余内容未逐项哈希：`tests/`、`scripts/`、`sites/` 源码、`jindan_live/`、`locks/validation-*` 等。
- `public/site` 为**构建产物**，无法与 git 字节比对（仅 `index.html` mtime 2026-11-18 13:01 UTC）。
- **完整构建来源未验证**：构建上下文来源、构建主机、构建日志**不可取得**；
  `docker history` 未显示 ARG **只记为"不可取得"**，**不作为"没有使用过 build args"的证明**。
- 字节级可重现性未验证；`RepoDigests=[]`（无仓库摘要，记为缺失）。

---

## 一、current（线上现状，只读核实）

| 项目 | 已核实事实 |
|---|---|
| 宿主 | ssh `crypto-vps` → `119.28.142.113`，hostname `VM-0-8-ubuntu`，用户 `ubuntu`，uptime 136 天 |
| 容器 | `crypto-project`（`723e38302cba`），Up 2 weeks（healthy），`Restarts=0`，`StartedAt=2026-11-18T13:02:27Z` |
| 容器**绑定镜像 ID** | `Image=crypto-project:jindan-v1-20261029`，`ImageID=sha256:1ef575f4673ec9fa29c479ec729e346431a231025e92f282ed08cd5857194f59` |
| compose | project `crypto-project`；config_files `/opt/crypto-project/docker-compose.yml` + `/opt/crypto-project/deploy/jindan-v1/web-override.yml`；working_dir `/opt/crypto-project`；compose `2.32.4`；config-hash `b68ea75b38a7abb4e972744db99a99ca179210de2363422f67862126c917aa58` |
| 入口 | `Cmd ["python","app.py"]`，`WorkingDir=/app`，`User=appuser`，端口 `80->8080`，健康检查 `GET /api/health` |
| 挂载 | 仅 3 条，**源码不挂载**：`./.env -> /app/.env (ro)`、`./runtime -> /app/runtime (rw)`、`./reports -> /app/reports (rw)` |
| 镜像 ID | `sha256:1ef575f4673ec9fa29c479ec729e346431a231025e92f282ed08cd5857194f59` |
| 镜像 Created | `2026-11-18T21:01:32+08:00` |
| 镜像 RepoDigests | `[]`（**缺失**） |
| 镜像 Labels | 仅 `org.opencontainers.image.revision = c47a2423d1dd933139ae498e85254fb5dc1a6770`（**标签声明，非内容证明**） |
| 镜像 RepoTags | `crypto-project:jindan-v1-20261029` 与 `crypto-project:candidate-c47a242`（同一 ID）。标签名含日期 `20261029`，与镜像 `Created 2026-11-18` 不符：**只能说明名称不能作为版本依据**；本轮**不据此断言曾发生复指动作** |
| 构建形态 | `docker history` 显示的层序列为**完整构建**形态：`COPY . .` → `pip install --no-cache-dir --require-hashes -r /tmp/runtime-requirements.txt`（来自 `locks/runtime-py311-linux-x86_64.txt`）→ `COPY /src/public/site /app/public/site` → `chown` → `USER appuser` → `CMD ["python","app.py"]`；未见 `Dockerfile.web` 增量层 |
| 构建参数 | `docker history` **未显示 ARG，记为"不可取得"**，**不作为"没有使用过 build args"的证明**；构建上下文来源、构建主机、构建日志同样**不可取得** |
| 内容对应（**本轮已核对范围，非全量**） | 见第〇节：标签声明的 revision + 容器内 50 个根目录 `.py` + 抽查的 14 个非 `.py` + `/api/health` 指纹，与 `c47a242` 一致。**未比对全镜像、未比对 `public/site` 构建产物** |
| 线上健康（只读 GET） | `ok=true`、`execution_mode=research_only`、`market_data_source=binance_usdm`、`report_count=141`、`site_monitor_ok=true`、`discord_configured=false`、`signal_tracking_enabled=true` |
| 宿主源副本 | `/opt/crypto-project` **不是 git 仓库**；`.codex-source-revision.json`（root，10-29 23:13）声明 `commit=76a11693c24544e20fff3ce5ec4b5963db1e8cd9`、`tree=c0b51031ba3fbe54503d107772c3a252184a365a`、`image=sha256:d3a88178870bc3af410eeef8842c8d33b12fe027b6dbcc2bcb803a218604df63`、`source_files_checked=251`、`runtime_data_synced=false` |
| 宿主与运行不一致 | 宿主 `app.py` sha256 `a59436352aec…` ≠ 运行容器 `app.py` `6917203632c3…`；宿主 `Dockerfile` `a4feaa033c57…` ≠ `c47a242` `681bb692294a…`；宿主 `docker-compose.yml`、`deploy/jindan-v1/web-override.yml`、`deploy/jindan-v1/Dockerfile.web` 与 `c47a242` 一致 |
| 宿主发布记录 | **没有任何 `c47a242` 或镜像 ID `1ef575f4…` 的发布记录**（`releases/`、`jindan-release/`、`deploy/`、`backups/` 全量 grep 无命中；最新记录为 10-30 与 11-03） |
| 自动部署 | **未发现**：GitHub webhooks = 0；唯一 workflow `.github/workflows/ci.yml` 无部署步骤；`ubuntu` 无 crontab；root crontab（本轮自动部署只读核查所要求，`sudo -n` 只读取得）只有腾讯云 stargate；systemd 无 deploy/watchtower 单元；`docker ps -a` 无自动更新容器；compose 项目只有 `crypto-project` 与 `jindan-v1` |
| 残余风险（只报告，不擅改） | ① 任何有 sudo 的会话都能手动发布；② 容器**已绑定镜像 ID**，`restart: unless-stopped` 与宿主重启**不会**因标签变化而换版；可变标签的风险只发生在**重建 / 重新 create / `compose up` 重新解析标签**时（compose override 目前以标签 `crypto-project:jindan-v1-20261029` 固定镜像，而该名称不能作为版本依据）；③ GitHub 账号近期有写入且无法归属会话；④ `/etc/cron.d/yunjing`、`sgagenttask` 未读 |

### current 栏的未验证项（必须保留为未验证）

- **全镜像内容未逐项比对**：除 50 个根目录 `.py` 与 14 个抽查非 `.py` 外，`tests/`、`scripts/`、`sites/` 源码、
  `jindan_live/`、`locks/validation-*` 等未哈希；`public/site` 为构建产物，无法与 git 字节比对。
- **完整构建来源未验证**：构建上下文来源、构建主机、构建日志不可取得；`docker history` 未显示 ARG 仅记为
  "不可取得"，**不证明没有使用过 build args**；无仓库摘要（`RepoDigests=[]`）；字节级可重现性未验证。
- root-only 文件未读：`/etc/cron.d/yunjing`、`sgagenttask`、`runtime/legacy-drain.env`、`legacy_okx_drain.py` 内容。
- 状态文件内部结构/schema 版本、队列/账本/checkpoint 跨文件一致性未检查（仅目录、大小、时间）。
- GitHub 写入的会话归属、Codex 云端执行环境是否具备推送权限未验证。

---

## 二、candidate（本候选）

| 项目 | 本地核实事实 |
|---|---|
| 工作区 | `/Users/meta-lin/orca/workspaces/crypto-monitor-candidate-20261205/crypto-release-candidate-20261205` |
| 分支 | `candidate/release-integration-20261205` |
| 合并提交 | `34c863c45eca563dc2c977c1fc6659a1f6ba993f` |
| tree | `3b07c279689d37ccbcbc3b9fcdfac1a517be5cf2` |
| 两个 parent | `f33e05ebeb5fa15c97493d9dd08607ea7697e38d`（GitHub main）、`c47a2423d1dd933139ae498e85254fb5dc1a6770`（PR #3 head） |
| 共同祖先 | `76a11693c24544e20fff3ce5ec4b5963db1e8cd9` |
| 合并方式 | `git merge --no-ff`（真实双亲合并；未 squash、未 rebase、未 cherry-pick）；预演 `git merge --no-commit --no-ff` 结果为 "Automatic merge went well"，无冲突 |
| 内容来源 | PR #3 的 30 个路径逐 blob 等于 `c47a242`；main 的 79 个路径逐 blob 等于 `f33e05e`；两者交集为空；其余 235 个路径逐 blob 等于共同祖先；没有 P∪M 之外的新增，也没有删除 |
| PR #4 | **未混入**：`git merge-base --is-ancestor da875485… <final>` 退出码 1；final 祖先链上无 `e367c492`/`da875485`；候选无 `monitor_support/` 目录；`app.py` 的 `code_fingerprint` 文件元组仍含 `pattern_observer.py`/`pattern_runtime.py`/`pattern_validation.py` |
| 候选指纹 | 按候选自身的 `runtime_utils.code_fingerprint` 算法对 12 个文件本地计算 = `710415e47faec72b`（与线上 `/api/health` 报告值相同）。这是**对候选文件**的本地计算，**不是**对任何镜像的断言，也不构成"镜像内容等于候选"的结论 |
| 候选 `app.py` | sha256 `6917203632c36dc1e599087f95c9eaf67fd85bed6925ea29f6d7a9a1298123bb`；`app.py` 属于 current 栏已比对的 50 个根目录 `.py` 之一，因此该哈希相同落在**已比对范围**内 |
| 语义保留 | 三 pattern 模块、`/api/patterns`、形态观察前端、`OPERATIONS.txt` 前置条件、main 的 `research_projects/chan3_v1/*` 与 `ARCHIVE_INDEX.md` 与 `tests/test_chan3_archive_integrity.py` 与 `tests/test_t28_*` 全部保留；`execution_mode` 仍为 `research_only`；PR #3 未触及 `config.py`、`position_manager.py`、`strategy.py`、`paper_universe.py`、`strategy_universe.py`、`monitor_faults.py`、`binance_strategy_bot.py` |
| 通知幂等 | 新增 `tests/test_release_notification_idempotency.py`：崩溃窗口（journal 已写 batch、checkpoint 仍列该轮）重启后不再发送恢复提醒；`observation-round:<id>` / `observation:<id>:<symbol>` / `alert:<key>` / `sha256(key)[:24]` 与去重存储键空间被固定；重启不重复入队 |
| 前置检查 | 新增 `scripts/release_preflight.py`（离线、只读、dry-run）与 `deploy/release-manifest.template.json`，测试 `tests/test_release_preflight.py` |
| 状态一致性 | 新增 `docs/STATE_CONSISTENCY_BOUNDARIES.md`（仅方案，未执行任何备份或停写） |
| 未构建 | 本机无 `docker` CLI，**未**执行 `docker build` 与 `scripts/image_smoke.py`；见下方"本轮未做" |

---

## 三、必须落实的纠偏（按 v2 证据边界，不得超出现有证据）

1. **已核对范围只有四项，不得写"整个镜像 = c47a242""全量逐文件一致""运行镜像内容完全等于 c47a242"。**
   已核对范围 = 镜像**标签声明**的 `revision=c47a242…`（标签声明，非内容证明）+ 容器 `/app` **根目录 50 个 `.py`**
   + **抽查的 14 个非 `.py`** + `/api/health` 的 `code_fingerprint=710415e47faec72b`（其 12 个输入文件都在上述范围内）。
   **未核对边界**必须写明：`tests/`、`scripts/`、`sites/` 源码、`jindan_live/`、`locks/validation-*`、
   `public/site` 构建产物（构建产物无法与 git 字节比对，仅有 `index.html` mtime 2026-11-18 13:01 UTC）；
   构建上下文来源、构建主机、构建日志不可取得。

2. **当前镜像事实按原样记录，不做推断。**
   镜像 ID `sha256:1ef575f4673ec9fa29c479ec729e346431a231025e92f282ed08cd5857194f59`；
   label `c47a2423d1dd933139ae498e85254fb5dc1a6770`（**标签声明，非内容证明**）；关键指纹 `710415e47faec72b`；
   `RepoDigests` **缺失**；`Created 2026-11-18T21:01:32+08:00`。

3. **构建参数只记"不可取得"。**
   `docker history` 未显示 ARG **只记为"不可取得"**，**不得**写成"没有使用过 build args"。
   构建上下文来源、构建主机、构建日志同样不可取得。

4. **可变标签：只写机制，不写成已发生的事故。**
   容器**已绑定镜像 ID**（`ImageID=sha256:1ef575f4673e…`），`restart: unless-stopped` 与宿主重启
   **不会**因标签改指向而换镜像；风险只发生在**重建 / 重新 create / `compose up` 重新解析标签**时。
   标签名含日期 `20261029`、与镜像 `Created 2026-11-18` 不符，**只能说明名称不能作为版本依据**；
   **不得**写"标签被复指已导致静默换版（已发生一次）"，也不得把它写成已发生的事实。

5. **`RepoDigests` 为空不是本地镜像损坏的证明。**
   它只说明该镜像没有仓库摘要可引用。**image ID + 离线产物**可以作为恢复标识；
   在取得离线产物之前，"无离线恢复产物"是发布阻断项，不是损坏结论。

6. **宿主 `/opt/crypto-project` 源副本本轮不更新，前置检查必须阻止把它当已核验增量上下文。**
   其 `.codex-source-revision.json` 仍声明 `76a11693c24544e20fff3ce5ec4b5963db1e8cd9`。
   `scripts/release_preflight.py` 的 `build_context_revision_mismatch` 会同时报出声明值与要求值。
   是否更新宿主副本属于线上变更，留给主人决定。

7. **不得用抽样结果推出全量结论；证据不足就写"未验证"。**

---

## 四、本轮未做（不得写成已完成）

- 未 push、未 fetch/pull、未改 remote、未开/改/合并 PR、未用 `gh` 写。
- 未访问 VPS/SSH，未部署、未重建、未重启、未停服务、未写线上元数据、未备份线上状态、未触发通知或交易。
- 未读取或复制 `.env`/`.env.*`、密钥、真实持仓、通知配置；未跑研究/回测/调参；未打开 holdout；
  未改策略、风控、`execution_mode`。
- 未运行 `legacy_okx_drain.py`，未运行整套部署脚本，未执行任何线上命令。
- 未安装/重启 Docker 或任何全局服务；未改全局 Python 环境（仅在工作区内建 `.venv-ci`）。
- 未执行 `docker build` 与 `docker run --rm --network none … scripts/image_smoke.py`（本机无 docker CLI）。
- 未做任何状态备份、停写窗口或线上快照。
