---
name: agent-loop-orchestrator
description: >-
  由主 Agent（监工/审查者）通过确定性 Python 控制面（loop_runner.py）指挥外部 CLI Agent（默认 Codex）执行实验与开发任务，采用“物理双区 + Git Worktree 隔离（Git 项目自动启用、非 Git 平滑降级）+ 四级 Guard + 独立 Verifier + 两层状态分离 + 定向快照/显式回滚”闭环自动迭代，直到满足验收标准或触发熔断。适用于需要严格隔离指挥与执行、按轮次自动调试/跑实验并独立核查产物的场景。
---

# Agent Loop Orchestrator（V2.1-Git 双 Agent 闭环实验协议）

> **版本范围说明**：当前为 **V2.1-Git**（在 V2.0-Core 基础上为 Git 项目增量提供独立 Worktree 隔离、定向快照与 Patch、显式 `rollback`、安全 `cleanup` 及 Core 收尾加固；非 Git 目录 100% 保持 V2.0-Core 行为）。本阶段继续保持纯 Fresh Session（不实现 `codex exec resume`）、零主动 Token 监控、无异步轮询平台。

## 1. 三方职责与严格隔离

| 角色 | 职责 | 硬性禁止 |
| :--- | :--- | :--- |
| **Orchestrator（监工）** | 拆解目标、冻结 `spec.md` 与独立 Verifier、编写每轮 `task.md`、调用 `loop_runner.py`、语义审查并下达 `verdict`、决策“继续局部修复 / `rollback` 换路线 / 终止”与最终总结 | **严禁直接修改任何实验/业务代码**；严禁为凑 `PASS` 篡改冻结 Verifier；严禁统计/汇报 Token 用量或轮询日志；严禁自动合并实验分支回用户主分支 |
| **Python Runner（[loop_runner.py](./scripts/loop_runner.py)）** | 纯标准库确定性单轮控制面：双区/Worktree 预检、Worktree 身份核验门禁、锁管理、超时与进程树清理、Worker 前后双次 Guard + 控制区哈希审计、独立缓存前缀 Verifier、定向暂存/Patch/快照、`rollback`、`cleanup` | 不调用任何大模型；不做静默中断恢复；严禁 `git add -A`；严禁全仓库 `git worktree prune`；严禁对 Git 初始化失败做静默降级 |
| **Worker（默认 Codex CLI）** | 在隔离工作区（Git 项目为独立 Worktree）以 Fresh Session 读取 `task.md`、修改允许范围内的代码、跑实验并输出 `report.md` | 严禁扫描/读写工作区外目录；严禁修改 `task.md` 或受保护数据；**不负责且严禁执行任何 Git 写操作**（`commit`/`checkout`/`reset`/`clean`/`stash`/`merge`/`branch`/`worktree`） |

## 2. 物理双区与 Git Worktree 边界（如实声明）

配置示例见 [config.example.json](./resources/config.example.json)，架构速览与完整命令示例见 [README.md](./README.md)。

* **非 Git 目录（`git.enabled = false`）**：沿用 V2.0-Core 双区结构（`<WORK_DIR>` 与外部 `<CONTROL_DIR>`）。
* **Git 项目（`git.enabled = true`，`--git-mode auto` 默认自动识别）**：形成互不重叠的三区布局：
  1. **用户原始仓库（`<WORK_DIR>` / `source_repo_root`）**：只读基线来源。**绝对红线**：严禁修改原仓库工作区文件、暂存区（index）、原有分支引用或用户 Git 配置；严禁在原仓库执行 `reset`/`clean`/`checkout`/`stash`。若原仓库存在未提交改动，`init` 仅只读记录并在总结中告知：Worktree 基于 `HEAD` 创建，不包含未提交改动。
  2. **隔离 Worktree（默认 `~/.agent_loop_worktrees/<run_id>`，分支 `agent-loop/<run_id>`）**：Worker 与 Verifier 的执行工作区，仅包含最小化 `.agent_loop_handoff/round_<N>/{task.md, report.md}`。
  3. **可信控制区（`<CONTROL_DIR>`，默认 `~/.agent_loop_control/<run_id>`，必须在工作区与系统临时目录之外）**：存放冻结的 `spec.md`、`verifier/`、`config.json`、`state.json`、`run.lock`、`archived_outputs/`、`summary.md` 与 `rounds/round_<N>/{worker.log, codex_last_msg.md, guard_report.json, verifier.log, outputs_manifest.json, round_<N>.patch, violation.patch, result.json, verdict.md}`。

> [!IMPORTANT]
> **安全边界如实说明（不夸大）**：
> 1. **Windows 沙盒边界**：实测 Windows 环境下 Codex CLI 的 `-s workspace-write` 未必能在 OS 权限层阻止写入用户主目录下其他文件夹，因此控制区完整性依靠 Runner 前后 SHA-256 快照比对强行审计并拦截。
> 2. **Git Worktree 边界**：Git Worktree 与原仓库共享底层 `.git` 元数据，它提供的是**代码工作区与分支隔离**，**不等同于安全沙盒**。
> 3. **大型受版本管理文件**：若 `HEAD` 本身已纳入大型数据文件，`init` 会提前通过 `git ls-tree -r -l HEAD` 识别并告警——`git worktree add` 会检出这些已跟踪文件，不得声称 Worktree 必然不复制大型数据。大型外部科研数据集应作为工作区外只读输入路径。
> 4. **Git 初始化失败绝不静默降级**：只要目标属于 Git 仓库但 Worktree 创建失败，Runner 立即报 `INFRA_ERROR (GIT_INIT_FAILED)` 并中止，绝不退回原仓库直接修改代码。

## 3. 两层状态分离与不可篡改加固

### 3.1 Runner 客观状态（`exec_status`）与 Core 硬约束
* `VERIFIER_PASSED` / `VERIFIER_FAILED` / `GUARD_VIOLATION` / `TIMEOUT` / `INFRA_ERROR`。
* **Verifier 前后双次 Guard**：Worker 结束后查一次 Guard；Verifier 执行后再复查一次 Guard 与控制区完整性（任一环节违规则判 `GUARD_VIOLATION` 并立即将运行置为 **`quarantined` 隔离态**，保留违规现场与 `violation.patch`，不自动销毁、不自动合并）。
* **Verifier Python 缓存隔离**：Runner 每次执行 Verifier 均创建独立空目录并通过 `PYTHONPYCACHEPREFIX` + `PYTHONDONTWRITEBYTECODE=1` 彻底阻止读取旧 `.pyc` 缓存。
* **硬性不可覆盖规则**：
  * `VERIFIER_FAILED` / `GUARD_VIOLATION` / `TIMEOUT` / `INFRA_ERROR` **严禁**被 `record-verdict` 改写为 `PASS`；
  * 已落盘的正式轮次结果与 `verdict` 不可静默覆盖；
  * 已终结（`final_verdict` 已落盘）、已熔断（`circuit_breaker_tripped`）或已隔离（`quarantined`）的任务不可继续启动新轮次。

### 3.2 监工语义裁决（`verdict`）与科研诚信红线
* 可选值：`PASS`、`FAIL_REPAIRABLE`、`GUARD_VIOLATION`、`BLOCKED`、`TIMEOUT`、`HYPOTHESIS_REJECTED`、`INCONCLUSIVE`。
* 若实验实现有效但结果未达预期，必须判 `HYPOTHESIS_REJECTED` 或 `INCONCLUSIVE`，严禁篡改冻结 Verifier 凑 `PASS`。

## 4. 四级 Guard 规则与定向快照

1. **Guard 优先级（由高到低）**：`protected`（含受保护数据、当前 `task.md`、历史轮次交接文件、整个控制区）> `allow_modify`（含当前 `report.md`）> `allow_outputs`（仅允许新增/更新，禁删）> `ignore_noise`（`__pycache__`、`*.pyc`、`.pytest_cache` 等）> 默认拒绝。
2. **定向暂存与每轮 Patch（严禁 `git add -A`）**：
   * 仅将通过 Guard 的 `allow_modify` 源码/配置变更定向 `git add -- <path>` / `git rm --cached`；自动排除 `allow_outputs`、交接目录、噪音缓存、日志、敏感配置（`.env` / `*secret*` / `*.pem` / `*.key` 等）、模型权重及超过阈值的超大型文件。
   * 相对于本轮 `start_commit` 生成 `round_<N>.patch` 存入控制区，并在实验分支上以临时作者信息（不修改用户 Git 配置）生成可追溯 `snapshot_commit`。
   * 实验产物与排除的非 Git 文件统一记录在 `outputs_manifest.json`（路径、大小、轮次与完整性指纹）。

## 5. 标准工作流与决策约定（继续修复 vs 回滚 vs 手动合并）

### Step 0：初始化（自动检测 Git，或 `--git-mode on|off`）
```powershell
python <SKILL_DIR>/scripts/loop_runner.py init `
  --run-id '<RUN_ID>' `
  --work-dir '<WORK_DIR>' `
  --control-dir '<CONTROL_DIR>' `
  --git-mode auto `
  --max-rounds 3 --worker-timeout 300 --verifier-timeout 120 `
  --protected 'data/**' --allow-modify 'src/**' --allow-outputs 'outputs/**' `
  --verifier-arg 'python' `
  --verifier-arg '{control_dir}/verifier/verify.py' `
  --verifier-arg '{work_dir}'
```
> 注意：`init` 返回的 JSON 中 `work_dir` 即为实际执行目录（Git 模式下指向隔离 Worktree 内的路径）；随后在 `<CONTROL_DIR>/spec.md` 与 `<CONTROL_DIR>/verifier/` 冻结规格与验收脚本，并将每轮 `task.md` 写入执行工作区的 `.agent_loop_handoff/round_<N>/task.md`（或用 `--task-file` 传入）。

### Step 1：同步执行单轮与语义裁决
```powershell
python <SKILL_DIR>/scripts/loop_runner.py run-round `
  --control-dir '<CONTROL_DIR>' --round 1

python <SKILL_DIR>/scripts/loop_runner.py record-verdict `
  --control-dir '<CONTROL_DIR>' --round 1 --verdict FAIL_REPAIRABLE --reason '具体失败原因'
```

### Step 2：继续局部修复 vs 显式 `rollback`
* **何时保留进展继续局部修复**：本轮未触发 `GUARD_VIOLATION`，整体方案方向正确，仅存在局部逻辑/边界缺陷（如缺函数、参数微调）→ 直接基于当前 `snapshot_commit` 下发下一轮 `task.md`。
* **何时调用 `rollback` 回到基线或早期快照**：当前路线引入大面积破坏性改动、陷入死胡同或需要从 `baseline` / `round_<K>` 切换全新实现路线 → 显式执行：
  ```powershell
  python <SKILL_DIR>/scripts/loop_runner.py rollback `
    --control-dir '<CONTROL_DIR>' --to baseline
  # 或回到指定轮次快照：--to round_1
  ```
  * `rollback` 仅操作经身份核验的隔离 Worktree：恢复目标提交源码、清理后续轮次新增的未跟踪源码/噪音文件、将 `allow_outputs` 中的旧实验产物归档至 `<CONTROL_DIR>/archived_outputs/` 并清空工作区旧产物（避免下轮误用旧结果）、**绝不删除受保护文件与历史审计证据**、**绝不重置 `completed_rounds`**（不可借回滚绕过 `max_rounds`）。

### Step 3：安全清理（`cleanup`）与人工审查合并
* **默认清理（仅清进程与运行锁）**：
  ```powershell
  python <SKILL_DIR>/scripts/loop_runner.py cleanup `
    --control-dir '<CONTROL_DIR>'
  ```
* **显式移除隔离 Worktree（默认保留实验分支与控制区，绝不执行全仓库 `git worktree prune`）**：
  ```powershell
  python <SKILL_DIR>/scripts/loop_runner.py cleanup `
    --control-dir '<CONTROL_DIR>' --remove-worktree
  # 如需清理 dirty 或 quarantined Worktree 必须显式加 --force-dirty / --allow-quarantined
  # 如需同时删除实验分支必须显式加 --delete-branch
  ```
* **合并约定**：实验结束后，由用户自行在原仓库审查 `agent-loop/<RUN_ID>` 分支与控制区 `round_<N>.patch`，自主决定是否 `merge` 或 `cherry-pick`；Runner 与 Orchestrator **永不自动合并**。

## 6. 最终汇报格式

闭环结束后向用户输出精简总结（严禁汇报 Token 用量）：
* **最终状态**：`PASS` / `HYPOTHESIS_REJECTED` / `INCONCLUSIVE` / `BLOCKED` / `GUARD_VIOLATION (QUARANTINED)` / `达到最大轮次暂停` / `触发熔断暂停`
* **Git 隔离信息**（Git 模式必填）：原仓库路径与初始脏状态说明、实验分支名、隔离 Worktree 状态、是否执行过回滚、提醒用户手动审查决定是否合并。
* **迭代轨迹表格**：每轮目标、`exec_status`、`verdict`、快照提交与关键结论。
* **关键产物与控制区路径**及下一步建议。
