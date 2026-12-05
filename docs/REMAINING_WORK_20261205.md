# crypto monitor 剩余工作与上传计划（2026-12-05）

- 状态：阶段一（上传与远端 CI）随本分支一起提交，作为剩余工作的可审查清单；本文件只追加文档，不修改已验收代码。
- 基线：`b6c6dc477b752379bf42e3b6817e5ecdbb455f17` / tree `72ce83c1b1c57ff5d799dc23dfce3095dd0ba78e`（本地实现评审与独立事实复核通过；**不含** GitHub CI 结论）。
- 边界：本文件与所在草稿 PR 均不是发布授权；不合并、不部署、不改线上。

## 已完成（本地证据边界）

- 以 GitHub main `f33e05e` 与发布侧 `c47a242` 的真实双亲合并，保留合并历史；PR #4 未混入。
- 线上已有发布修复保留；通知幂等有定向回归；新增离线部署前置检查与可审查发布清单模板；新增多文件状态一致性操作单。
- 本地验证（macOS ARM / Python 3.12）：ruff、compileall、mypy、unittest 1003、coverage 67%、trend 14、前端 103 用例与 build/lint（未改动源码上的历史记录）。**这些不是 GitHub CI、Docker 或 Linux/Python 3.11 的通过证明。**

## 阶段二：主分支与 PR 入口收敛（本阶段不做）

- 依赖：最终候选全部必需 CI 通过、与最新 main 关系明确、实现阻断关闭。
- 审查本草稿 PR 与 PR #3 的包含关系（PR #3 的三个发布提交已包含在本分支）；PR #4 继续独立。
- PR #3 何时关闭或标记被替代、以哪个入口合并，均需主人后续明确授权；不强推、不回退旧发布分支。
- 验收：授权后合入，记录 merge SHA 并核对 main 包含发布修复与预检修复。

## 阶段三：发布可恢复性与流程补齐（先离线准备，线上操作另行授权）

1. 将离线前置检查接入实际部署入口的失败关闭流程（独立审查与隔离验证；本轮不顺便改部署脚本）。
2. 源码 / 构建输入 / 生成产物 / 镜像对应关系：区分已核对的核心源码与完整构建输入；不补造缺失的历史构建日志。
3. 处理宿主旧源码副本与旧版本元数据的方案；更新宿主属于线上写入，只列具体待执行步骤。
4. 当前镜像以 image ID / digest（存在时）与离线可恢复产物保全；多文件 JSON/JSONL 状态按一致性边界备份，记录路径、校验与保管责任人，并在隔离环境演练恢复。停写/快照/`docker save` 等线上操作都需后续明确批准。
5. 核对状态 schema 与旧产物读取兼容性，研究 legacy drain 脚本与 `research_only` 的关系；禁止执行该脚本或读取/上传真实凭据。

## 阶段四：受控发布（未授权）

- 依赖阶段二/三通过、主人单独批准发布、协调部署者与自动化冻结窗口。
- 仅针对 `crypto-project` 指定服务，保持 collector 独立；发布与回滚命令必须指向确定产物；观察窗口与回滚触发需先约定。
- 默认不恢复旧账本 / checkpoint / 队列；不把 API 接收等同客户端已读。

## 独立后续事项（不阻塞本阶段）

- 双孕线等研究证据的持久归档（保留负结果与数据边界；不重新调参、不使用未曝光数据）。
- 本地同盘备份的异盘/异地保全；PR #1/#2/#4 的处置；长期 SLO 优化。

## CI 归因与证据边界（评审/总监补充）

- 本仓库 CI（`.github/workflows/ci.yml`）只做：Linux runner + Python 3.11 + `locks/validation-py311-linux-x86_64.txt` 安装、ruff、compileall、mypy、unittest+coverage、`research_projects/trend_portfolio_v1` 测试、`docker build`、`--network none` 的 `scripts/image_smoke.py`，以及产物上传；**没有 deploy job**。
- **`ci.yml` 没有前端 job**：前端 103 用例、`build:vps` 与 lint 只是本地历史证据，不能称为 GitHub CI 或远端前端通过。
- 所有远端结论只按本次实际 run 的日志与绑定 SHA 归因；新 SHA 不得沿用旧绿（本地或旧 run 的绿色都不迁移）。
- 必需检查名为 `test`；不绕过分支保护（工作流文件不得改名以规避）。
- PR #3 的三个发布提交已包含在本分支；在主人另行授权前，本 PR 不应作为与 PR #3 竞争的合并入口；旧 PR 处置属阶段二（只在新 PR 说明，不修改旧 PR）。
- PR #4 不包含在本分支：其提交不是本分支祖先，无 `monitor_support/` 模块，`code_fingerprint` 仍覆盖三个 pattern 模块。

## 未验证边界（不得据此发布）

- GitHub CI 结论以远端运行日志为准；Docker build 与 `--network none` image_smoke 由 CI 补齐，上传前未在本地验证。
- 完整构建来源、离线镜像产物、一致状态备份、状态 schema 兼容性、legacy drain 关系均未完成；发布与远程 main 入口仍受限，本 PR 不宣称已解决远程 main 分叉或可直接发布。
