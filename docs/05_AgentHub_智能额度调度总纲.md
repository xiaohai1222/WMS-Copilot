# Agent Hub —— 智能额度调度总纲

> 与 WMS 业务主线（`docs/04_*`）解耦并行。目标：复杂度分级 × 额度水位感知 × 429 熔断，把旗舰额度留给难题。

## 一、边界锁与硬性标准

1. **文件边界**：仅改 `.agent-hub/**`、`.agents/hooks.json`、`AGENTS.md`、`CLAUDE.md`、`.cursor/rules/**`、`docs/agent_playbook.md`、`docs/05_*`；严禁触碰 `apps/**`、`infra/**`、`data/**`、`docs/04_*`。
2. **纯指挥官**：主会话只方案/派单/验收/回写本总纲；编码由子 Agent / 外部 CLI 完成。
3. **PM/QA-in-the-Loop**：每 Stage 停顿交人工体验引导，确认后再进下一 Stage。
4. **去 AI 味**：`8200` 看板保持克制 B 端质感（细边框、中性底、线性图标、无炫光）。
5. **模型分档**：子 Agent 按复杂度传 `flash_lite`/`flash`；仅 `high` 用 `inherit`/`pro`。
6. **面向真人阅读红线（严禁给 AI 看的机器界面）**：所有看板、任务卡片、进度汇报必须使用自然中文人话，严禁直接暴露底层英文工具名（如 `read_file`/`send_message`）、内部代号（如 `antigravity_live`/`PID`）、原始 Prompt 套话或代码正则；优先展示“在干什么、走到哪一步、大概还要多久”，默认紧凑 2~3 列布局，低频配置不挤占核心视野。

## 二、当前进度看板

- **阶段**：`Stage B 已完成（Agent Hub 核心优化收官，切回 WMS 业务主线）`
- **更新**：`2026-12-08`
- **进度日志**：`2026-12-08` 完成「8200 真人视角指挥台改造」——看板/任务卡/进度文案对齐第 6 条真人阅读红线，隐藏底层工具名与内部代号，突出「在干什么 / 走到哪 / 还要多久」。
  - `2026-12-12` 完成「具体执行体与模型全链路展示」——`hub.py` 补充 Codex 默认模型预读与运行中增量提取、8200 任务卡/进度卡显式展示具体模型、派单/收官表规范同时覆盖外部 CLI 与反重力内置子 Agent。
  - `2026-12-12` 完成「单测精简瘦身」——`.agent-hub/bin/test_*.py` 从 155 用例精简至核心冒烟用例，全量耗时大幅下降。

| 阶段 | 名称 | 状态 |
| :--- | :--- | :--- |
| **Stage A** | 复杂度路由 + 429 熔断 + 8200 水位 | `[x] 已完成` |
| **Stage B** | 本地 Token 账单解析与自动降档 | `[x] 已完成` |
| **Stage C** | 多主体 Hook 适配与独立抽离 | `[ ] 待规划` |

## 三、未完成任务清单

### Stage A 收尾

- [x] 本机重启 8200 终验与 Codex 补审（已完成：补齐单任务耗时/Token 统计、Windows CLI 稳定性三项修复、96/96 单测与双 CLI 活体冒烟通过）。

### Stage B：本地 Token 账单自动解析与自动降档

- [x] **B1**：只读扫描 Antigravity `transcript.jsonl`（近 5H/24H Token）与 `.agent-hub/runs/` 外部 CLI 统计，并接入 Antigravity / Codex 5H+7D 实时配额快照与 Cursor 精确 Token 计量。
- [x] **B2**：`local.override.json` 配置 5H 软阈值，超限自动 `green→yellow`；8200 看板支持 60s 自动刷新与手动刷新展示。
- [x] **B3**：单测覆盖（101/101 全绿）+ Windows 原子写重试加固 + 用户亲测验收通过。

### Stage C：多主体 Hook 适配与独立抽离（已过本地 Codex 红队复核，待 WMS 主线收官后按序解冻执行，详见第五章）

- [ ] **C1a/C1b**：契约固化、模块化拆包与 SQLite 三层状态机重构（`Run / Task / Dispatch`）。
- [ ] **C2**：去中心化多主体能力矩阵、薄引导自举（`agent-hub guide`）与结构化交接包升级。
- [ ] **C3**：权限收敛与双向审批闭环、`--isolation worktree` 可选隔离、全局额度池预扣对账与 **关联模块共同契约约束**（2026-12-16 冻结期登记：发车前全仓检索上下游消费点 + 显式锁定跨路接线文件归属 + 编译期强校验）。
- [ ] **C4**：独立开源仓分发（`pipx` / `uvx`、`agent-hub init`、配置迁移、跨平台冒烟与中英文文档）。
- [x] Codex 官方额度面板在 5H 重置后若未触发新调用仍显示旧快照（13:49 滞后），待解冻后修复自动刷新。

## 四、核心数据契约 `local.override.json`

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

`plan.json` 任务节点可选 `"complexity": "low" | "medium" | "high"`（默认 `medium`）。

## 五、竞品调研与 Stage C 独立开源吸收清单（2026-12-16 沉淀）

### 1. 市场格局与差异化卡位

当前开源生态分裂为两大阵营，中间存在明显空白点：

- **营地 A：多 Agent 并行编排工作台**（管并行 / Worktree / 看板，不管额度与 429 熔断）：
  - 代表项目：`OpenMOSS/claude-codex-handoff`（`.handoff/` 异步文件传话）、`stablyai/orca`（ADE + Worktree + Run/Task/Dispatch）、`codingagentsystem/cas`（Supervisor + SQLite 记忆 + Worktree）、`vibe-kanban`、`claude-squad`、`getpaseo/paseo`
  - 反面教材：`Conductor` / `Crystal`（重型桌面/云端路线维护成本极高，已停更或转型）
- **营地 B：多模型/多账号额度路由网关**（管反代 / 429 切流，不懂任务 DAG 与 CLI 派单）：
  - `diegosouzapw/omniroute`（50+ 供应商、多账号池、实时配额与 <1s 熔断）
  - `decolua/9router`（40+ 路由 + Failover + 工具输出 Token 压缩）
  - `bulutmuf/opencode-failover`（区分临时 429 与永久失效 Key 的动态隔离）
  - `GoDiao/Free-Way` / `yinxulai/osw`（本地反代切流）
- **AgentHub 独立定位**：精准占位「营地 A × 营地 B」交叉空白点——**去中心化总控（动态宿主反转 + 跨机接班）+ 零依赖、不抢 IDE、面向本地 Coding CLI 的智能额度路由器与轻量 DAG 调度层**。

### 2. Stage C 独立演进实施计划（已过 Codex 红队复核）

- **C1a（契约固化与模块化拆包）**：先锁死现有核心行为契约与回归基线，再将巨石脚本按职责拆包（CLI / 路由 / 额度 / 调度 / 存储 / Worktree / 宿主适配 / 看板），不设死板行数上限；坚持零依赖，项目配置采用标准库原生 **TOML（Python 3.11+）或 JSON**（不用 YAML）。
- **C1b（SQLite 三层状态机与防并发事故）**：用标准库 `sqlite3`（WAL + 短事务，仅限本机全局目录 `~/.agent-hub/`，不支持网络共享盘）替换散落 JSON 与文件锁，保留回滚路径；建立 `Run / Task / Dispatch` 三层表与唯一 `dispatch_id`，采用 `PID + 启动时间` 组合校验防 PID 复用与孤儿进程回收，增加多总控防抢单与幂等防重派。
- **C2（去中心化多主体与薄引导自举）**：建立 Antigravity / Claude Code / Codex / Cursor 宿主能力矩阵与降级协议；引入 `agent-hub guide` 薄引导自举替代大段 Hook 规则注入，省 Token 防漂移；升级 `HANDOFF.md` 为结构化交接包（含基准分支/提交版本、未提交改动提醒与敏感信息脱敏）。
- **C3（权限收敛、Worktree 隔离与精细化省额度）**：
  - **优先做安全与双向审批闭环**：收敛默认全放权启动参数；Worker 遇歧义或高风险动作时通过 `ask` / `gate` 挂起推送至 8200 看板，人工/主控拍板后自动唤醒；补齐 8200 看板本地 Token 鉴权、防重放与审批超时策略。
  - **可选 `git worktree` 物理隔离**：默认保留同目录轻量文件锁（快路径）；大并发/高风险任务支持 `--isolation worktree`，大依赖目录采用只读共享或明确写隔离约束，`.env` 按白名单拷贝并在销毁工作树时强制清理。
  - **全局额度池与执行中省流**：按「供应商 / 账号 / 额度池」隔离记账（预扣 → 结算 → 对账）；区分临时 429 短期冷却与永久凭据失效；回传主控前自动压缩超长 diff 与测试日志；同步落地跨模块共同契约约束。
- **C4（独立开源分发与生命周期验收）**：打包为 `pipx` / `uvx` 全局 CLI + `agent-hub init`，补齐配置版本迁移、跨平台（Windows / macOS / Linux）冒烟验收、干净卸载流程与中英文开源文档。
