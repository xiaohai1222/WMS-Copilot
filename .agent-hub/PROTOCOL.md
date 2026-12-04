# .agent-hub 多智能体去中心化总控协议（Vendor-Agnostic Protocol）

> **核心原则**：本协议不属于任何单一 AI 厂商。无论用户当前在公司电脑、家里电脑还是全新机器上打开了 **Antigravity（反重力）、Codex、Claude Code 或 Cursor**，**当前与用户对话的 AI 就是总控（Commander / Host）**，本机其余可用的 Agent CLI 自动作为执行节点（Workers）。

---

## 一、总控上岗 4 步曲（每次新会话 / 换电脑接班必做）

1. **读进度与架构**：
   - 先读 `docs/02_AI执行大纲与阶段任务清单.md`（确认当前 Phase）与 `.agent-hub/HANDOFF.md`（如存在，读取上一台电脑留下的交接上下文）。
   - 核对 `docs/architecture.md` 保持前后端分离接口契约一致。
2. **探测本机实时在线员工（1 秒）**：
   - 运行：`python .agent-hub/bin/hub.py plan --host <你的工具ID>`（如 `antigravity`、`codex`、`claude`、`cursor`）。
   - 该命令会自动综合 `registry.json`、`routing.json`、本机已安装 CLI 状态及 `local.override.json` 个人开关，输出每个角色（`backend` / `frontend` / `reviewer`）今天应该派给谁，以及没装对应工具时的**自动降级落点**。
3. **先定分工，确认再派单**：
   - 向用户简短汇报“本机检测到哪些 Agent 可用 + 本轮各角色分工（谁干后端、谁干前端、谁做审查）”，征得同意后再并行派发。
   - **严格目录锁**：不同角色严禁修改彼此负责的目录（见 `routing.json` 的 `scope` 约束）。
4. **派活、收口与交接**：
   - 路由到 **外部 CLI Worker**（如 `codex` / `claude` / `cursor`）时，通过 `python .agent-hub/bin/hub.py dispatch --role <role> --host <host> --prompt-file <file>` 调用，结果与日志自动落盘到 `.agent-hub/runs/` 并返回结构化 JSON。
   - **路由到 `self`（总控自身）** 时：**与用户对话的主会话仅担任“纯指挥官”（负责拆解派单、监控进度、核查目录锁、验收与回写大纲），严禁在主力对话中直接下场写业务代码**；必须启动独立内置子 Agent（如 `invoke_subagent`）下场执行编码与测试，保持主力上下文干净专注。
   - 全部完成后，由总控统一验收、按需更新 `docs/02_AI执行大纲与阶段任务清单.md`，并用极简大白话向用户做唯一总汇报。

---

## 二、切换总控主体与换电脑无缝衔接规范

- **公司电脑 → 家里电脑**：
  1. 下班前在公司运行 `python .agent-hub/bin/hub.py handoff --note "今天完成了什么，晚上回家接着做什么"`（写入 `.agent-hub/HANDOFF.md`）并 `git commit && git push`。
  2. 回家后 `git pull`，随便打开家里有的任意 AI（如反重力或 Codex），说一句 **`继续`** → 新总控读 `HANDOFF.md` + 跑 `hub.py plan`，发现家里没有 Cursor 自动把前端降级给自己，无缝接力！
- **新增未来智能体（如 Gemini CLI / Qwen Code / Aider）**：
  - 只需在 `.agent-hub/registry.json` 新增一段工具定义，并在 `.agent-hub/routing.json` 里把它排进对应角色的 `prefer` 列表即可，**零 Python 代码改动**。
- **单机个性化配置（不污染 Git）**：
  - 使用 `python .agent-hub/bin/hub.py config ...` 修改当前电脑的启用/禁用开关或角色首选，自动写入被 `.gitignore` 忽略的 `.agent-hub/local.override.json`。
