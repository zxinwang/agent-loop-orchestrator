<p align="center">
  <img src="./assets/cover.png" alt="Agent Loop Orchestrator Cover" width="100%" />
</p>

<h1 align="center">Agent Loop Orchestrator</h1>

<p align="center">
  <strong>让一个智能体充当监工，指挥外部 CLI 智能体（如 Codex）自动执行实验、独立验收并闭环迭代。</strong>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/Dependencies-Zero%20(Stdlib)-0D9488?style=flat-square" alt="Zero Dependencies" />
  <img src="https://img.shields.io/badge/Platform-Windows%20Verified-0078D6?style=flat-square" alt="Windows Verified" />
  <img src="https://img.shields.io/badge/Version-V2.1--Git-6366F1?style=flat-square" alt="V2.1-Git" />
  <img src="https://img.shields.io/badge/License-MIT-10B981?style=flat-square" alt="MIT License" />
</p>

---

## 为什么不用单 Agent 自己循环？

让同一个 Agent 既写代码又自己写测试验收，常常会出现**“边修代码边放宽测试”**，或者只看一个笼统指标就自信宣布“全部通过”。
**Agent Loop Orchestrator** 把“出题验收”和“写代码干活”彻底拆开：主 Agent（监工）先把验收脚本和真值冻结在独立控制区，再通过纯 Python 确定性控制面（`loop_runner.py`）指挥外部 Codex 在隔离 Git Worktree 里一轮轮干活。
每轮结束由独立 Verifier 说真话——没达标就保留证据打回或一键 `rollback` 换路线，直到客观指标全部过关才放行。

### 真实实跑对比：2 轮从失败打回到精准通过

下面是一个真实调用本 Skill（监工指挥 Codex，在隔离 Git Worktree 中完成）的 **2D 轨迹去噪** 2 轮闭环记录（原始带噪观测 `RMSE = 4.336`，含 5% 明显脉冲跳变与 3 处急转弯）：

<p align="center">
  <img src="./assets/case_comparison.png" alt="Real 2-Round Closed Loop Comparison" width="100%" />
</p>

| 轮次 | Codex 实现方案 | 客观验收 (`exec_status`) | 监工裁决 (`verdict`) | 整体 RMSE（降幅） | 拐角最大误差 (`<= 1.80`) | 全局最大误差 (`<= 3.00`) | 闭环动作 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **Round 1** | 居中滑动平均 (`window = 19`) | `VERIFIER_FAILED` | `FAIL_REPAIRABLE` | `1.375` (`-68.3%`) | **`5.112` ✗** | **`5.112` ✗** | 留存补丁与旧输出，执行 `rollback --to baseline` |
| **Round 2** | 鲁棒脉冲剔除 + 保边分段回归 | `VERIFIER_PASSED` | **`PASS`** | **`0.123` (`-97.2%`)** | **`0.194` ✓** | **`0.194` ✓** | Guard 零违规，保留实验分支交人类审查 |

> 如果只看 Round 1 的整体 RMSE 降幅（`-68.3%`），单 Agent 很容易误判通过；但冻结在控制区的独立 Verifier 直接揪出了拐角被抹圆（误差 `5.112`），触发回滚并在 Round 2 精准修复。

---

## 3 分钟快速开始

### 第 1 步：安装为全局 Skill

把仓库复制到你的全局 Agent Skills 目录（以支持 `~/.agents/skills/` 的宿主为例，无需 `pip install`）：

```powershell
git clone https://github.com/zxinwang/agent-loop-orchestrator.git "$env:USERPROFILE\.agents\skills\agent-loop-orchestrator"
```

> 前置条件：本机已安装 Python 3.11+、Git，以及可执行非交互命令的 `codex` CLI（已登录可用）。

### 第 2 步：直接用一句话让主 Agent 指挥 Codex 干活

安装完成后，在对话中直接这样说即可启动双 Agent 闭环（监工会自动冻结验收脚本、初始化隔离 Worktree 并按轮推进）：

> **对话示例（直接复制改改就能用）**：
>
> “请使用 `agent-loop-orchestrator` 闭环推进一个实验：工作目录 `<WORK_DIR>`，控制区 `<CONTROL_DIR>`，最多 3 轮。请先帮我冻结独立验收脚本（要求整体 RMSE 至少降低 65%、急转弯局部最大误差不超过 1.8、且不得修改 `data/**`），然后指挥 Codex 在隔离环境里实现 `src/denoise.py` 并自动迭代验收，不达标就根据误差打回或回滚重做，完成后给我每轮指标对比和最终分支名。”

### 第 3 步：工作原理一览

```mermaid
flowchart LR
    O["监工 Agent<br/>定标准 · 写任务 · 裁决"] -->|"init / run-round / rollback"| R["loop_runner.py<br/>纯标准库控制面"]
    R -->|"Fresh Session"| W["Codex Worker<br/>仅改白名单代码"]
    W <--> WT["隔离 Worktree<br/>(原仓库只读不动)"]
    R -->|"四级 Guard + 独立缓存验收"| V["冻结 Verifier<br/>(独立控制区)"]
    V -->|"客观 JSON 结果"| O
    O -.->|"未达标：保存 Patch → 打回或回滚"| R
```

---

## 进阶参考（按需展开）

<details>
<summary><strong>🛠️ 完整底层 CLI 命令参考（覆盖全部 6 个子命令，与 <code>--help</code> 100% 一致）</strong></summary>

所有子命令均由 `scripts/loop_runner.py` 提供（通用配置模板见 [resources/config.example.json](./resources/config.example.json)）：

#### 1. 初始化双区与隔离 Worktree（`init`）
```powershell
# Git 仓库默认自动创建隔离 Worktree（--git-mode auto）；非 Git 目录自动平滑降级
python scripts/loop_runner.py init `
  --run-id 'exp-demo-01' `
  --work-dir '<WORK_DIR>' `
  --control-dir '<CONTROL_DIR>' `
  --git-mode auto `
  --max-rounds 3 `
  --worker-timeout 300 `
  --verifier-timeout 120 `
  --protected 'data/**' `
  --allow-modify 'src/**' `
  --allow-outputs 'outputs/**' `
  --verifier-arg 'python' `
  --verifier-arg '{control_dir}/verifier/verify.py' `
  --verifier-arg '{work_dir}'
```
> 其他可选参数：`--worktree-dir`、`--branch`、`--large-file-mb`、`--snapshot-exclude`、`--config`、`--handoff-rel`、`--verifier-argv-json`、`--worker-arg`、`--worker-argv-json`、`--ignore-noise`、`--force`。

#### 2. 同步执行单轮闭环（`run-round`）
```powershell
python scripts/loop_runner.py run-round `
  --control-dir '<CONTROL_DIR>' `
  --round 1 `
  --task-file '<TASK_MD_PATH>'
```
> 其他可选参数：`--worker-timeout`、`--verifier-timeout`、`--allow-exceed-max`、`--override-breaker`。

#### 3. 落盘监工语义裁决（`record-verdict`）
```powershell
# 可选 verdict：PASS | FAIL_REPAIRABLE | GUARD_VIOLATION | BLOCKED | TIMEOUT | HYPOTHESIS_REJECTED | INCONCLUSIVE
python scripts/loop_runner.py record-verdict `
  --control-dir '<CONTROL_DIR>' `
  --round 1 `
  --verdict FAIL_REPAIRABLE `
  --reason '拐角误差 5.112 超标，回滚基线切换鲁棒保边方案。'
```

#### 4. 查看运行状态与锁信息（`status`）
```powershell
python scripts/loop_runner.py status --control-dir '<CONTROL_DIR>'
```

#### 5. 显式回滚隔离 Worktree（`rollback`，仅 Git 模式）
```powershell
# 回滚到基线（--to baseline）或指定轮次快照（--to round_1）
# 隔离态（quarantined）须在人工审计后显式附加 --allow-quarantined
python scripts/loop_runner.py rollback `
  --control-dir '<CONTROL_DIR>' `
  --to baseline
```

#### 6. 安全清理（`cleanup`）
```powershell
# 默认仅清理残留进程与 run.lock（不删 Worktree、不删分支、不删控制区）
python scripts/loop_runner.py cleanup --control-dir '<CONTROL_DIR>'

# 显式移除当前任务的隔离 Worktree（默认仍保留实验分支与控制区；绝不执行全仓库 git worktree prune）
python scripts/loop_runner.py cleanup `
  --control-dir '<CONTROL_DIR>' `
  --remove-worktree

# 仅人工确认后才可附加：--force-dirty | --allow-quarantined | --delete-branch
```

#### 运行自带 20 项自动化测试
```powershell
python -B -m unittest discover -s tests -v
```

</details>

<details>
<summary><strong>⚙️ 非 Git vs Git 模式行为、四方职责与已验证环境</strong></summary>

### 非 Git 项目 vs Git 项目

| 能力 | 非 Git 目录（`git.enabled = false`） | Git 仓库（`git.enabled = true`，默认 `auto`） |
| :--- | :--- | :--- |
| 执行目录 | 直接在 `<WORK_DIR>` 执行（受四级 Guard 保护） | 在外部 `<WORKTREE_DIR>` 与 `agent-loop/<run_id>` 分支执行 |
| 留证产物 | `outputs_manifest.json` + `guard_report.json` | 额外定向暂存授权源码（禁 `git add -A`），生成 `round_<N>.patch` 与 `snapshot_commit` |
| 显式回滚 | 不适用 | 支持 `rollback --to baseline\|round_<N>`，清理后续未跟踪源码并归档旧输出 |
| Git 初始化失败 | — | 直接报 `GIT_INIT_FAILED` 安全中止，**绝不静默降级到原仓库执行** |

### 四方严格分工

* **Orchestrator（监工）**：定规格、冻结 Verifier、写 `task.md`、语义裁决与决定续修/回滚；**严禁改业务代码**。
* **Worker（默认 Codex CLI）**：每轮以 Fresh Session（`--ephemeral`）修改白名单代码并写 `report.md`；**严禁执行任何 Git 写操作**。
* **Runner（`scripts/loop_runner.py`）**：纯标准库确定性控制面（零大模型调用、零主动 Token 监控）；负责 Worktree 身份校验、进程树超时强杀、Worker 与 Verifier 前后双次 Guard、独立 `PYTHONPYCACHEPREFIX` 缓存隔离、定向快照、`rollback` 与 `cleanup`。
* **Verifier（独立验收脚本）**：冻结在 `<CONTROL_DIR>/verifier/` 中，按客观指标判真伪。

### 已验证运行环境（如实说明）

* **已端到端实测通过**：Windows 11 + Windows PowerShell 5.1 + Python 3.11+ 标准库（同时兼容 Python 3.9）+ Codex CLI + Git for Windows 2.55。
* **尚未端到端实测**：Linux / macOS 与 Codex 之外的其他 Worker CLI（已预留 `--worker-arg` 与 POSIX 兼容分支，但尚未实测验证）。

</details>

<details>
<summary><strong>🛡️ 安全与操作边界（使用前必读）</strong></summary>

1. **Git Worktree 不是安全沙盒**：Worktree 与原仓库共享底层 `.git` 元数据，它提供的是代码工作区与分支隔离，不能替代 OS/容器级安全沙盒；控制区防篡改依靠 Runner 前后双次 SHA-256 哈希核查与四级 Guard 拦截。
2. **永不自动合并实验分支**：所有代码修改只落在 `agent-loop/<run_id>` 分支上，**必须由人类审查 diff / patch 后自行决定是否合并**。
3. **原仓库未提交修改不会进入新 Worktree**：Worktree 严格基于 `HEAD` 创建；原仓库中的 staged / unstaged / untracked 改动既不会带入实验环境，也绝不会被 Runner 改动或清理。
4. **大型数据集应使用独立只读路径**：不要将大型数据集复制到 Worktree，也不要纳入 Git 快照；若基线 `HEAD` 本身已跟踪超大文件，`init` 会提前识别并告警。
5. **`cleanup` 默认保留实验分支与控制区**：默认 `cleanup` 只清锁与残留进程；即使加 `--remove-worktree` 也不删实验分支和控制区，且**绝不执行全仓库 `git worktree prune`**（不影响同仓库其他 Worktree）。
6. **硬性不可篡改与科研诚信**：失败轮次（`VERIFIER_FAILED` / `GUARD_VIOLATION` / `TIMEOUT`）不可被改写为 `PASS`，已记录轮次与裁决不可静默覆盖，回滚不重置轮次计数；实验有效但效果未达预期时应如实判 `HYPOTHESIS_REJECTED` 或 `INCONCLUSIVE`。

</details>

---

## 许可证

本项目基于 [MIT License](./LICENSE) 开源。
