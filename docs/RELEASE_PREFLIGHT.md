# 发布前置检查（离线 dry-run）与可审查发布清单

本文件说明候选内新增的**离线**发布前置检查，以及发布清单模板的填写规则。
检查器本身不连接宿主、不连接镜像仓库、不调用 Docker、不发送通知、不写任何文件；
它只把"声明的发布意图"与"本地可离线核实的事实"对比，任何不符都失败并给出诊断。
失败是停止条件：必须先查清原因，**不得**用"重建就好"或覆盖源来绕过。

## 入口

```sh
python scripts/release_preflight.py --intent <release-intent.json> --repo-root .
```

退出码 0 表示全部通过；非 0 表示至少一项失败，标准输出逐条列出 `[code] message`。

## 意图文件字段

| 字段 | 必填 | 含义 |
|---|---|---|
| `schema_version` | 是 | 必须为 `1` |
| `source_commit` | 是 | 输入源码**完整** 40 位小写 SHA，且必须存在于候选仓库 |
| `build_context.path` | 是 | 构建上下文目录（绝对路径或相对 `--repo-root`） |
| `build_context.mode` | 是 | `incremental_web`（`deploy/jindan-v1/Dockerfile.web`）或 `full`（根 `Dockerfile`） |
| `dependency_lock.path` / `.sha256` | 是 | 依赖锁文件及其 SHA-256，必须与上下文内实际文件一致 |
| `override.path` / `.sha256` | 是 | Compose override 文件及其 SHA-256 |
| `compose.project` / `compose.service` | 是 | 必须分别是 `crypto-project` / `crypto-project` |
| `compose.files` | 是 | 参与本次发布的 compose 文件（相对构建上下文） |
| `compose.expected_volumes` | 建议 | 期望的持久卷集合，必须与服务实际声明一致 |
| `expected_baseline` | 是 | 预期现行基线，至少给出 `image_id` 或 `code_fingerprint` 之一 |
| `observed_baseline` | 是 | 操作者**实际观测**到的现行基线，必须与预期逐字段相等 |
| `candidate.image_id` | 是 | 待发布镜像 ID，必须是 `sha256:<64 hex>` 且不等于现行基线 |
| `manifest.path` | 否 | 已填写的发布清单；其 `source_commit`、`current_baseline` 必须与意图一致 |

## 检查项与失败码

- `source_commit_not_full_sha` / `source_commit_not_in_repo`：拒绝缩写 SHA，拒绝候选仓库里不存在的提交。
- `build_context_missing` / `build_context_missing_entry` / `build_context_dockerignore_excludes_required_entry`：
  `incremental_web` 上下文必须含 `app.py`、`jindan_web.py`、`public/site`；`full` 上下文必须含
  `Dockerfile`、`sites/lianqi/package.json`、`sites/lianqi/pnpm-lock.yaml`。
  上下文自带的 `.dockerignore` 若排除了上述任一条目即失败——这正是
  `deploy/jindan-v1/OPERATIONS.txt` 要求的"必须包含已构建的 `public/site/`，且不得被 `.dockerignore` 排除"。
  注意：候选仓库根目录的 `.dockerignore` 本身就排除 `public/site/`，因此**仓库检出不能直接当增量构建上下文**。
- `build_context_provenance_unverified` / `build_context_revision_mismatch` / `build_context_revision_unreadable`：
  上下文必须能离线证明它就是该源码版本：要么带 `.codex-source-revision.json` 且其 `commit` 等于
  `source_commit`，要么是 HEAD 等于 `source_commit` 的 git 检出。声明了别的提交（例如宿主
  `/opt/crypto-project` 现存副本声明的 `76a11693c24544e20fff3ce5ec4b5963db1e8cd9`）一律失败，
  诊断里同时给出两个 SHA。
- `dependency_lock_missing` / `dependency_lock_sha256_invalid` / `dependency_lock_sha256_mismatch`，
  `override_missing` / `override_sha256_invalid` / `override_sha256_mismatch`。
- `compose_project_not_allowed` / `compose_service_not_allowed` / `compose_file_forbidden` /
  `compose_collector_service_declared`：发布操作只限 compose 项目 `crypto-project` 的 `crypto-project` 服务；
  collector `jindan-v1` 是独立项目，其 `deploy/jindan-v1/compose.yml` 与 `jindan-collector` 服务一律拒绝。
- `compose_service_not_declared` / `compose_volumes_mismatch` / `compose_source_mount_forbidden`：
  服务声明的卷必须与期望集合一致，且除 `/app/.env`、`/app/runtime`、`/app/reports` 之外不得把任何路径挂进
  `/app`（源码不挂载是现行运行事实，不允许用宿主源覆盖镜像内容）。
- `baseline_missing` / `baseline_field_invalid` / `baseline_mismatch`：预期基线必须至少声明一项；
  观测值与预期值不一致即停止（现行基线漂移）。
- `candidate_image_id_invalid` / `candidate_equals_baseline`。
- `manifest_missing` / `manifest_unreadable` / `manifest_source_mismatch` / `manifest_baseline_mismatch`。
- `missing_field` / `field_invalid` / `schema_version_unsupported` / `intent_invalid` / `repo_root_missing`。

compose 合并是**保守的离线合并**（按 `compose.files` 顺序覆盖同名标量键、收集卷并集）。
权威合并是 `docker compose config`，本工具不执行它，因为本轮不允许调用 Docker。

## 证据边界（采用监工 v2，措辞以此为准）

证据来源：`/Users/meta-lin/.orca/bots/bot-2/reports/crypto-monitor-20261205/verification-report-20261205-v2.md`
（188 行，sha256 `365b35916db7545e381660113525bebd4d5adf829c0a8d1ce5d988ec735383d9`）。
v1 报告 `verification-report-20261205.md` 仅保留为历史对照，本文件与清单模板**不采用** v1 的
"整镜像等同"与"重启随 tag 换版"表述。

**已比对（唯一可用的对应关系证据）**：镜像**标签声明**的 `revision=c47a242…`（标签声明，非内容证明）；
容器 `/app` **根目录 50 个 `.py`**；**抽查的 14 个非 `.py`**；`/api/health` 的
`code_fingerprint=710415e47faec72b`（其 12 个输入文件都在上述范围内）。

**未比对 / 未验证**：`tests/`、`scripts/`、`sites/` 源码、`jindan_live/`、`locks/validation-*`、
`public/site` 构建产物（构建产物无法与 git 字节比对，仅有 `index.html` mtime 2026-11-18 13:01 UTC）；
构建上下文来源、构建主机、构建日志不可取得；`docker history` 未显示 ARG **只记为"不可取得"**，
**不作为"没有使用过 build args"的证明**。

因此：

- **不得写**"整个镜像 = c47a242""全量逐文件一致""运行镜像内容完全等于 c47a242"。
- **不得**用抽样结果推出全量结论；证据不足就写"未验证"。
- 可变标签：容器**已绑定镜像 ID**（`ImageID=sha256:1ef575f4…`），`restart: unless-stopped` 与宿主重启
  **不会**因标签改指向而换镜像；风险只发生在**重建 / 重新 create / `compose up` 重新解析标签**时。
  **不得**写"标签被复指已导致静默换版（已发生一次）"，也不得把它写成已发生的事实。
  标签名含日期 `20261029` 与镜像 `Created 2026-11-18` 不符，**只能说明名称不能作为版本依据**。
- `RepoDigests` 为空**不是**本地镜像损坏的证明；image ID + 离线产物可作为恢复标识。
- 宿主 `/opt/crypto-project` 源副本 `.codex-source-revision.json` 仍 `76a1169…`，本轮不更新；
  前置检查必须拒绝把它当作已核验增量上下文（`build_context_revision_mismatch`）。

## 发布清单模板

`deploy/release-manifest.template.json` 是可审查发布清单模板，字段包括：源码完整 SHA 与 tree、
镜像 ID 与 RepoDigests、镜像标签与 label、构建时间与构建环境、依赖锁路径与 SHA-256、依赖版本、
compose 项目/服务/文件与 config hash、override 路径与 SHA-256、配置与状态 schema 版本、
关键文件指纹、`verified_scope` 与 `unverified_scope`、`history`。

填写规则（写在模板的 `fill_rule` 里）：

1. 只填**观测到且可复核**的值；不得从标签名、label、文件名或记忆推断 SHA、digest、hash 或时间戳。
2. 无法证明的字段保持 `null`，并在 `unverified_scope` 里写明原因和"什么证据能解决它"。
3. 旧记录保留在 `history`，不覆盖、不改写、不补填。模板里已保留一条 2026-12-05 只读观测到的历史记录，
   它描述的是当时线上运行的版本，**不是**本候选，也**不是**本轮任何部署的结果。
4. 镜像固定方式：记录 **镜像 ID** 与**不可复用标签**；`RepoDigests` 为空要如实记为缺失。
5. `verified_scope` 只写**实际比对过**的内容；抽样或标签声明**不得**推出全镜像结论。
   标签声明的 revision 必须注明"标签声明，非内容证明"。

## 当前限制（必须如实记录，不得当作已解决）

- `deploy_vps.sh` **没有**内置的前置检查闸门：它的 overlay 路径仍按 `VPS_OVERLAY_*` 环境变量校验，
  传统路径仍是整树 `rsync --delete` 后 `up -d --build`。本轮没有改动该脚本的行为，以免破坏
  `tests/test_deploy_overlay.py` 已验证的失败关闭语义。因此**在候选内，前置检查是流程性门禁**：
  任何发布前必须先运行 `scripts/release_preflight.py` 并把报告附在发布记录里。
  把闸门内置进部署脚本属于后续改动，需要单独批准与回归。
- 前置检查**不**验证镜像内容与源码的对应关系。已比对范围只有上面"证据边界"列出的四项；
  全镜像逐文件哈希与 `public/site` 构建产物来源仍**未验证**，需要独立的镜像哈希清单。
- 前置检查不验证完整构建来源（构建上下文来源、构建主机、构建日志、是否使用过 build args 均不可取得）。
- 前置检查不验证状态文件的一致性；见 `docs/STATE_CONSISTENCY_BOUNDARIES.md`。
