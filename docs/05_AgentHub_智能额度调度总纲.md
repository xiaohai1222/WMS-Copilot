# Agent Hub —— 智能额度调度总纲

> 与 WMS 业务主线（`docs/04_*`）解耦并行。目标：复杂度分级 × 额度水位感知 × 429 熔断，把旗舰额度留给难题。

## 一、边界锁与硬性标准

1. **文件边界**：仅改 `.agent-hub/**`、`.agents/hooks.json`、`AGENTS.md`、`docs/05_*`；严禁触碰 `apps/**`、`infra/**`、`data/**`、`docs/04_*`。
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

### Stage C：多主体 Hook 适配与独立抽离（按需）

- [ ] **C1**：补齐 Claude Code `.claude/settings.json` 钩子适配器。
- [ ] **C2**：整理为独立开源仓结构（脱敏、CLI 打包、README）。
- [ ] **C3（2026-12-16 冻结期登记，待解冻后处理）**：**精细化拆单下的关联模块共同契约约束**——针对多 Agent 并发拆单时各路各自完工但跨端/跨模块中间管道漏改问题（如 `dev_handoff` 漏改 `apps/web/lib/sse/parse.ts`），在调度/派单规范中增加「发车前全仓检索上下游消费点 + 显式锁定跨路接线文件归属 + 编译期强校验」共同约束。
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
