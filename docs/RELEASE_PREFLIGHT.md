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
| `build_context.provenance.kind` | 是 | `git_checkout` 或 `export_directory`；**自填声明不再单独过关** |
| `build_context.provenance.generated` | 否 | 生成产物允许清单，见"生成产物契约" |
| `build_context.provenance.declared_files` | 否 | 未跟踪但属于构建输入的文件：`{相对路径: sha256}`，逐项核对 |
| `build_context.provenance.content_manifest` | `export_directory` 必填 | `{"path": "<上下文内相对路径>"}`，指向内容清单 |
| `dependency_lock.path` / `.sha256` | 是 | 依赖锁文件及其 SHA-256，必须与上下文内实际文件一致 |
| `override.path` / `.sha256` | 是 | Compose override 文件及其 SHA-256 |
| `compose.project` / `compose.service` | 是 | 必须分别是 `crypto-project` / `crypto-project` |
| `compose.files` | 是 | **非空 `list[str]`**；字符串、dict、null、空 list、含非字符串元素都失败 |
| `compose.expected_volumes` | 是 | **必需**、非空 `list[str]`；缺省或类型错误都失败，不得假通过 |
| `expected_baseline` | 是 | 预期现行基线，至少给出 `image_id` 或 `code_fingerprint` 之一 |
| `observed_baseline` | 是 | 操作者**实际观测**到的现行基线，必须与预期逐字段相等 |
| `candidate.image_id` | 是 | 待发布镜像 ID，必须是 `sha256:<64 hex>` 且不等于现行基线 |
| `manifest.path` | 否 | 已填写的**候选记录**清单；模板/占位记录会被拒绝 |

**检查顺序**：`compose.files` / `compose.expected_volumes` 的类型错误**不会**提前 `return`。
检查器会继续跑完所有还能做的检查（项目/服务白名单、收集到的字符串条目、卷集合、源码挂载）并汇总报告。

## 检查项与失败码

- `source_commit_not_full_sha` / `source_commit_not_in_repo`：拒绝缩写 SHA，拒绝候选仓库里不存在的提交。
- `build_context_missing` / `build_context_missing_entry` / `build_context_dockerignore_excludes_required_entry`：
  `incremental_web` 上下文必须含 `app.py`、`jindan_web.py`、`public/site`；`full` 上下文必须含
  `Dockerfile`、`sites/lianqi/package.json`、`sites/lianqi/pnpm-lock.yaml`。
  上下文自带的 `.dockerignore` 若排除了上述任一条目即失败——这正是
  `deploy/jindan-v1/OPERATIONS.txt` 要求的"必须包含已构建的 `public/site/`，且不得被 `.dockerignore` 排除"。
  注意：候选仓库根目录的 `.dockerignore` 本身就排除 `public/site/`，因此**仓库检出不能直接当增量构建上下文**。
- 哈希文件包含性：`dependency_lock_*` / `override_*`（`_missing`、`_sha256_invalid`、`_sha256_mismatch`），
  以及**符号链接逃逸**：
  - `{label}_symlink_forbidden`：被哈希文件本身是符号链接 → 拒绝（即使哈希匹配）。
  - `{label}_outside_build_context`：`resolve()` 后不在 `build_context.resolve()` 之内 → 拒绝
    （父目录 symlink、`..` 相对逃逸、绝对外部路径都覆盖）。**拒绝发生在读文件之前**，不会读到上下文之外。
- compose 声明严格性：
  - `compose_files_not_a_list` / `compose_files_empty` / `compose_files_entry_not_string`；
  - `compose_expected_volumes_missing` / `compose_expected_volumes_not_a_list` /
    `compose_expected_volumes_empty` / `compose_expected_volumes_entry_not_string`。
- `compose_project_not_allowed` / `compose_service_not_allowed` / `compose_file_forbidden` /
  `compose_collector_service_declared`：发布操作只限 compose 项目 `crypto-project` 的 `crypto-project` 服务；
  collector `jindan-v1` 是独立项目，其 `deploy/jindan-v1/compose.yml` 与 `jindan-collector` 服务一律拒绝。
- `compose_service_not_declared` / `compose_volumes_mismatch` / `compose_source_mount_forbidden`：
  服务声明的卷必须与期望集合一致，且除 `/app/.env`、`/app/runtime`、`/app/reports` 之外不得把任何路径挂进
  `/app`（源码不挂载是现行运行事实，不允许用宿主源覆盖镜像内容）。
- `baseline_missing` / `baseline_field_invalid` / `baseline_mismatch`：预期基线必须至少声明一项；
  观测值与预期值不一致即停止（现行基线漂移）。
- `candidate_image_id_invalid` / `candidate_equals_baseline`。
- 清单证据状态：`manifest_missing` / `manifest_unreadable` / `manifest_source_mismatch` /
  `manifest_baseline_mismatch` / `manifest_record_status_missing` / `manifest_template_not_evidence` /
  `manifest_required_field_null`（见"清单状态"）。
- export 的 source-commit 证明：`build_context_source_commit_unavailable`（`repo_root` 无法验证
  `source_commit` 对象，**直接失败，不退回自报来源**）、`build_context_content_not_in_source_commit`
  （声明文件不在该 commit 树里）、`build_context_content_mismatch`（字节与 `git show <commit>:<path>` 不同）。
- `missing_field` / `field_invalid` / `schema_version_unsupported` / `intent_invalid` / `repo_root_missing`。

## provenance 两种契约（自填声明不再单独过关）

`build_context.provenance.kind` 必填，只有两种：

### `git_checkout`

1. 上下文必须在 git 工作树内（否则 `build_context_provenance_unverified`）。
2. `git rev-parse HEAD` 必须等于 `source_commit`（否则 `build_context_revision_mismatch`）。
3. `git status --porcelain -uall` 必须为空，**除了**：
   - 落在 `provenance.generated` 声明前缀下的生成产物；
   - 列在 `provenance.declared_files` 里并逐项核对 sha256 的未跟踪输入。
   其余任何 staged / unstaged / 未跟踪路径 → `build_context_dirty`（同时列出生效路径）。
4. **实际内容比对**：对每个"内容已核验路径"（该 mode 的必需入口 + `dependency_lock.path` +
   `override.path` + `compose.files` 条目，排除生成产物），把上下文里的实际字节与
   `git show <source_commit>:<path>` 的 blob 逐字节比较：
   - 路径不在 `source_commit` 树里 → `build_context_undeclared_input`；
   - 字节不同 → `build_context_content_mismatch`；
   - 读不到 → `build_context_content_unreadable`。
5. `declared_files` 逐项核对 sha256，不符 → `build_context_declared_file_mismatch`。

`git status` 使用 `--no-optional-locks`，保证检查器**不写**索引文件（只读）。

### `export_directory`

上下文不是 git 检出时，`.codex-source-revision.json` 的 `commit` 声明**不能单独过关**，
**自填内容清单与磁盘自洽也不能单独过关**。必须同时满足两层证明：

**第一层：`repo_root` 必须能验证完整 `source_commit` 对象**

- `git -C <repo_root> rev-parse --verify <source_commit>^{commit}` 必须成功**且**返回的 40 位 SHA
  等于声明值；否则 `build_context_source_commit_unavailable`，**直接失败**，
  **禁止**退回"自报来源成功"。
  这覆盖：`repo_root` 不是仓库、commit 不存在、对象取不到/损坏。

**第二层：每个声明文件必须与 `source_commit` 树逐字节一致**

必须提供 `provenance.content_manifest.path`，指向上下文内的一个 JSON 内容清单：

```json
{"source_commit": "<40 hex>", "files": {"app.py": "<sha256>", "...": "..."}}
```

- 清单本身也走符号链接包含性检查（`build_context_content_manifest_symlink_forbidden` /
  `_missing` / `_outside_build_context` / `_unreadable`）。
- `source_commit` 必须等于意图（否则 `build_context_content_manifest_source_mismatch`）。
- `files` 必须是非空 `path -> 64 位 sha256` 映射（否则 `build_context_content_manifest_invalid`）。
- 必须覆盖每个内容已核验路径（否则 `build_context_content_manifest_incomplete`，列出缺失项）。
- 逐项核对实际文件哈希，不符或文件不存在 → `build_context_content_manifest_mismatch`。
- **并且**对清单里**每个**声明文件做 source-commit 证明：
  `git -C <repo_root> show <source_commit>:<path>` 的 blob 字节必须等于上下文实际文件字节。
  - 该 path 不在 `source_commit` 树里 → `build_context_content_not_in_source_commit`；
  - 字节不同 → `build_context_content_mismatch`。
  因此**"改脏文件 + 把新哈希写进清单 + 自填同一 commit"必然失败**：
  清单与磁盘自洽无法证明文件来自候选源码。

`.codex-source-revision.json` 仍然会被交叉核对（声明不符 → `build_context_revision_mismatch`），
但它**只是声明，不是内容证明**。

### 两个不同结论的边界（不得混写）

- **export 自洽**（清单 vs 磁盘）与 **source-commit 证明**（磁盘 vs `git show <commit>:<path>`）
  是两个不同结论；只有两者都通过，路径才进入 `content-verified paths`。
- **已比对范围 ≠ 全量构建证明**：报告输出写明"对哪个 commit 比对了哪些文件"，
  并明确"the compared set is not a proof that every build input is verified"。
- **`generated/excluded` 路径仍不在已验证范围**（上一轮已认可的实现与措辞，本轮未改）。

### 未跟踪 / 生成产物策略

- **构建输入里的未跟踪文件必须被声明并校验哈希**（`declared_files`），或者被声明为生成产物（`generated`）。
- **不得**把"只检查了 HEAD"说成"全部构建输入已验证"。报告输出把
  `content-verified paths (byte-compared with <commit>)` 与
  `generated/excluded paths (NOT content-verified)` 分成两行。
- **preflight 通过 ≠ 构建输入全部已验证**：生成产物路径的字节默认不在已验证范围内。

## 生成产物契约（`public/site` 等 ignored 构建产物）

`public/site/` 是 `.gitignore` 排出的构建产物；**Git 干净 ≠ 整个构建上下文纯净**。
允许清单用 `provenance.generated` 声明，每项：

```json
{"path": "public/site", "policy": "hashed", "files": {"index.html": "<sha256>", "...": "..."}}
{"path": "sites/lianqi/dist", "policy": "rebuilt_from_verified_source",
 "build_command": "pnpm run build:vps", "unverified": "every byte under sites/lianqi/dist"}
```

- `path` 必须是非空字符串；`policy` 必须是 `hashed` 或 `rebuilt_from_verified_source`；否则
  `build_context_generated_invalid`。路径存在但不是目录同样失败。
- `policy: hashed`：`files` 必须是非空 `path -> 64 位 sha256`。
  产物目录里**每个文件都必须被声明**（多出未声明文件 → `build_context_generated_undeclared_file`；
  声明了但不存在 → `build_context_generated_missing_file`；哈希不符 → `build_context_generated_sha256_mismatch`）。
  产物内容变化而未更新声明 → 必然失败。
- `policy: rebuilt_from_verified_source`：必须同时给出非空 `build_command` 与非空 `unverified`
  （写清**哪些字节未验证**）。该路径进入 `generated/excluded paths`，**不**进入 `content-verified paths`。
- **声明了但不存在的生成产物不导致失败**（例如 `full` 模式下 `sites/lianqi/dist` 没构建）。
- 不要求操作者先删除产物；也不删除任何现有产物或证据。

## 清单状态（模板 vs 可用候选记录）

`manifest.path` 指向的清单只有是**已观测的候选记录**时才能当证据：

- `record_status` 必须存在且非空（否则 `manifest_record_status_missing`）。
- `record_status` 为 `TEMPLATE_UNFILLED` / `TEMPLATE` / `PLACEHOLDER` → `manifest_template_not_evidence`。
- 顶层证据字段为 `null`/空 → `manifest_required_field_null`，并**列出字段名**：
  `source_commit`、`image_id`、`image_created`、`code_fingerprint`、`dependency_lock_path`、
  `dependency_lock_sha256`、`compose_project`、`compose_service`、`compose_config_hash`、
  `override_path`、`override_sha256`。
- **不要**为了模板里未知的历史字段补造数据；历史记录保留在 `history`，不参与 `--intent` 校验。
- 仓库自带的 `deploy/release-manifest.template.json` 保持 `record_status: TEMPLATE_UNFILLED` 且上述字段全为 `null`，
  因此它**自身不能作为证据**（有测试固定这一点）。

## 通过不等于授权

报告在成功与失败两种情况下都会输出：

```
content-verified paths (byte-compared with <source_commit>): [...]
generated/excluded paths (NOT content-verified): [...]
NOTE: the compared set is not a proof that every build input is verified;
      generated/excluded paths are outside the compared set.
NOTE: a passing preflight is not release authorization; deploy_vps.sh has no built-in gate,
      so the release gate is still procedural and remains a release blocker.
```

**preflight 通过不是发布授权**；`deploy_vps.sh` 目前**没有内置闸门**，仍是流程性门禁与发布阻断项。

## 候选仓 push 已禁用（残余边界）

候选克隆体（及其工作区共享的 `.git`）唯一 remote 是 `backup`，其 `url` 直接指向真实备份裸库。
本轮已设置哨兵 `remote.backup.pushurl = disabled://no-push-allowed`：

- 任何经该 remote 的 push 会以"协议不支持/无法访问"失败；**原 `url` 与 `remote.backup.fetch` 未改**，fetch 仍只读。
- 没有其他可写 remote；未新增 remote。
- 验证方式是读回配置（`git config --get remote.backup.pushurl`、`git remote -v`、
  `git config --list` 前后 diff 只多出一行），**没有实际 push 来测试**。
- **残余边界**：直接 `git push <路径>`（不经过 remote 名）**无法**由配置阻止；这只降低误推风险，不是安全边界。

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

## 清理与归档（本轮不清理、不删除）

- 本轮**没有**清理或删除任何候选、克隆体、证据或旧 SHA 记录；`verification/` 下的旧 SHA 证据
  （`A4-pr4-exclusion-at-final.txt`、`FINAL-freeze.txt`、`G-final-*` 等）全部保留为历史。
- 候选工作区是 linked worktree，其对象库在
  `/Users/meta-lin/Documents/crypto-monitor-candidate-20261205/.git`。
  **不得**对该目录或任何候选克隆体执行 `rm -rf`：删掉对象库会直接破坏工作区。
  `orca repo hide` 只是隐藏，不是删除登记。
- 如需归档，安全流程是：
  1. 先把冻结分支导出：`git bundle create`（或 `git clone --no-local`）；
  2. 在隔离副本上验证可恢复（refs / 完整 SHA / `git fsck`）；
  3. 保存全部证据（`verification/`、报告、日志）；
  4. 由主人批准后，按 Orca 流程移除 worktree；
  5. 最后才处理独立的克隆体目录。
- 在上述步骤完成并经主人批准之前，**不做任何删除**。
