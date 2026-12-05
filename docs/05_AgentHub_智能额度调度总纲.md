# Agent Hub —— 智能额度调度与多主体协同总纲（独立分支手册）

> **定位说明**：本文件是 `.agent-hub/` 研发调度系统的**独立演进分支总纲**，与 WMS-Copilot 仓储业务主线（`docs/04_V2_AI执行大纲与阶段任务清单.md`）解耦并行。  
> **核心目标**：在不降低开发与并发效率的前提下，通过「**任务复杂度分级 × 多工具额度水位感知 × 429 自动熔断**」，把高价值旗舰额度留给核心难题，简单/常规任务自动分流至高速低耗模型与外部在线 CLI，显著降低 5H/7D 额度消耗。

---

## 一、边界锁与执行铁律（与仓储主线并发零冲突）

1. **严格文件边界锁**：
   - 本分支所有开发仅允许修改：`.agent-hub/**`、`.agents/hooks.json`、`AGENTS.md`、`docs/05_AgentHub_智能额度调度总纲.md`。
   - **严禁触碰**：`apps/agent/**`、`apps/mcp-server/**`、`apps/web/**`、`infra/**`、`data/**`、`docs/04_*`，确保与 WMS-Copilot 业务开发会话同时推进互不干扰。
2. **沿用项目铁律**：
   - 严格遵守 `.agent-hub/PROTOCOL.md` 纯指挥官原则（主会话只负责方案、派单、验收与回写本总纲；编码由子 Agent / 外部 CLI 并发完成）。
   - **PM/QA-in-the-Loop**：每完成一个 Stage 必须停下来交出 3–5 步《人工体验引导》，待用户亲测确认后再进入下一 Stage。
   - **去 AI 味**：`8200` 调度看板新增界面必须保持克制企业级 B 端质感（1px 细边框、中性灰底、线性图标、无炫光渐变、无空洞装饰）。

---

## 二、现状基线（已具备能力）

- **动态调度内核（`.agent-hub/bin/hub.py`）**：支持探测本机在线 CLI（`antigravity` / `codex` / `claude` / `cursor`）、DAG 依赖与 `owned_files` 文件互斥锁、并发槽位负载均衡、Auto-Failover。
- **Web 调度看板（`.agent-hub/bin/ui_server.py` + `.agent-hub/ui/index.html`）**：监听 `127.0.0.1:8200`，支持角色能力勾选、并发槽位配置与实时任务泳道监控。
- **Antigravity 原生硬门禁（`.agents/hooks.json` + `.agent-hub/bin/agy_hook.py`）**：`SessionStart` 自动加载路由、`PreToolUse` 动态目录锁 + 主会话纯监督硬拦截、`PreInvocation` 长对话防漂移心跳（17/17 单测通过）。

---

## 三、核心设计：三层混合额度感知 × 任务复杂度分级路由

### 1. 三层混合额度感知（零脆弱外部 API 依赖）

1. **自动记账（本地实测统计）**：
   - Stage A 先统计 `.agent-hub/runs/` 中各外部 CLI 派单次数与耗时；
   - Stage B 扩展只读解析本地 Antigravity `transcript.jsonl`，按模型分类汇总近 5H / 24H 真实 Token 消耗。
2. **限流自动熔断（429 / Quota Failover）**：
   - 外部 CLI 执行返回 `429`、`rate limit`、`quota` 等限流错误时，调度器立即将其标记为**冷却中（默认 30 分钟）**并写入本机状态，当场自动 Failover 至同能力池下一可用节点。
3. **8200 看板人工水位校准（5 秒生效）**：
   - 在 `8200` 看板为每个 Agent 提供极简 **水位灯（`green` 充裕 / `yellow` 偏紧 / `red` 告急）**，写入 `.gitignore` 保护的 `.agent-hub/local.override.json`，修改后 1 秒生效。

### 2. 任务复杂度分级路由矩阵（`low` / `medium` / `high`）

| 复杂度 | 典型任务 | 智能路由与模型分档策略 | 核心收益 |
| :--- | :--- | :--- | :--- |
| **`low`** | 改文案、查文件、加字段校验、补常规单测、整理文档 | 优先派给 **Antigravity `flash_lite` / `flash` 子 Agent**，或水位为 `green` 的外部 CLI；严禁动用高耗旗舰 | 速度提升 2–3 倍，额度消耗降低 80%+ |
| **`medium`** | 常规页面组件、标准 CRUD 接口、普通 Bug 修复 | 按角色路由 + 同能力池**优先 `green` 水位**；若首选工具水位为 `yellow`，自动将并发溢出分流至其他可用 Agent | 多家额度均匀分摊，并发效率不降 |
| **`high`** | 架构设计、LangGraph 状态机、跨仓深排障、安全审计 | **锁定高智商旗舰**（主模型 `inherit`/`pro`、Claude、Codex）；`yellow` 仍优先保障，仅 `red`/冷却才降级 | 避免弱模型一次写错、反复返工更费额度 |

> **Antigravity 内置子 Agent 模型分档铁律**：主对话可选用高阶模型（如 Claude）做大脑监督，但拉起 `invoke_subagent` 时必须按复杂度显式传 `Model="flash_lite"` 或 `"flash"`，仅 `high` 复杂度才传 `inherit` / `pro`。

---

## 四、分阶段总进度看板与任务清单

- **当前所处阶段**：`Stage A 开发与单测完成（待本机重启 8200 终验与 Codex 补审）`
- **最近更新时间**：`2026-12-05`

| 阶段 | 名称 | 核心产出 | 状态 |
| :--- | :--- | :--- | :--- |
| **Stage A** | 立刻止血：复杂度路由 + 429 熔断 + 8200 水位控制 | `hub.py` 水位/冷却/复杂度加权、`agy_hook.py` 分档注入、8200 水位灯 | `[~] 开发与单测完成（待终验）` |
| **Stage B** | 本地 Token 账单解析与自动降档 | 解析 `transcript.jsonl` 5H/24H 消耗、软阈值自动切 `yellow` | `[ ] 待启动` |
| **Stage C** | 多主体 Hook 适配与独立抽离准备 | `.claude/settings.json` 适配器、独立开源仓结构整理 | `[ ] 待规划` |

### Stage A：立刻止血（高性价比路由 + 熔断 + 8200 水位控制）

- **A1. 额度水位与冷却状态底座（`hub.py` + `local.override.json`）**
  - [x] 在 `local.override.json` 支持 `quota_levels`（`green/yellow/red`）与 `cooldowns`（ISO 时间戳/epoch）；
  - [x] 新增 CLI 子命令：`python .agent-hub/bin/hub.py config set-quota --agent <id> --level <green|yellow|red>` 与 `clear-cooldown`。
- **A2. 复杂度 × 水位动态加权路由与 429 熔断（`hub.py`）**
  - [x] `plan.json` 任务节点支持可选字段 `"complexity": "low" | "medium" | "high"`（默认 `"medium"` 向后兼容）；
  - [x] `compute_plan` / `schedule_plan` 选将时综合 `complexity`、水位权重与冷却状态动态排序（跳过冷却中节点，`low` 倾斜低耗池，`high` 保护旗舰）；
  - [x] `execute_dispatch` 捕获 `429 / quota / rate limit` 错误后自动写入冷却状态并触发 Failover。
- **A3. Hook 分档提醒注入（`agy_hook.py`）**
  - [x] `SessionStart` 与 `PreInvocation` 自动注入「子 Agent 复杂度→模型分档铁律」及当前各工具水位摘要。
- **A4. 8200 看板水位控制面板（`ui_server.py` + `ui/index.html`）**
  - [x] 后端新增水位切换与今日派单统计 API；
  - [x] 前端表格增加「额度水位（绿/黄/红一键切换）」「冷却倒计时」「今日派单数」列（严守去 AI 味）。
- **A5. 单测与验收**
  - [x] 补齐 `test_hub_scheduler.py` 与 `test_agy_hook.py` 单元测试并全绿通过（33/33）；
  - [ ] 本机重启 8200 终验与 Codex 补审（今日 Codex 审查触发 429 冷却，待后续补审）。

### Stage B：本地 Token 账单自动解析与自动降档

- [ ] **B1**：只读扫描本机 Antigravity `transcript.jsonl`（按模型汇总近 5H / 24H `input_tokens`、`cache_read_tokens`、`output_tokens`）与 `.agent-hub/runs/` 外部 CLI 消耗统计。
- [ ] **B2**：支持在 `local.override.json` 配置 5H 软阈值，超阈值自动将对应工具水位从 `green` 切为 `yellow`，并在 8200 看板只读展示趋势摘要。
- [ ] **B3**：单测覆盖 + 用户亲测验收。

### Stage C：多主体 Hook 适配与独立抽离准备（按需启动）

- [ ] **C1**：补齐 Claude Code 的 `.claude/settings.json` 钩子适配器（复用 `agy_hook.py` 逻辑）。
- [ ] **C2**：整理为独立开源仓库结构（脱敏、CLI 打包与 README）。

---

## 五、数据契约约定（防跨模块字段不一致）

- **`.agent-hub/local.override.json` 新增字段**：
  ```json
  {
    "quota_levels": {
      "antigravity": "green",
      "cursor": "green",
      "codex": "green",
      "claude": "green"
    },
    "cooldowns": {
      "codex": 0
    },
    "quota_thresholds": {
      "antigravity_5h_tokens": 0
    }
  }
  ```
- **`plan.json` 任务节点可选字段**：
  ```json
  {
    "id": "task-1",
    "capability": "backend",
    "complexity": "low",
    "owned_files": ["apps/agent/tests/**"]
  }
  ```

---

## 六、进度与决策日志

- `2026-12-05`：立项创建本独立分支总纲，明确与 WMS-Copilot 仓储主线解耦并行，优先推进 Stage A 止血省额度。
- `2026-12-05`：完成 Stage A 开发与收口（33/33 单测通过、429 熔断已实测触发、Codex 冷却待补审、`README.md` 已下线公网演示 IP 并同步研发工具截图）。
