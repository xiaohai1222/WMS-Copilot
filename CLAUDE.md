# WMS-Copilot Claude Code 入口规则

请先读取全局规则（`GEMINI.md v2026-12-22.2`）与根目录 `AGENTS.md`（项目级唯一权威；若未自动加载全局规则，直接遵守 `AGENTS.md` 继承的默认只读授权锁、实证不虚报、风险分级双审与已有阻塞禁超时降级底线）。专项细则按 `AGENTS.md` 触发条件必读 `docs/agent_playbook.md`，`.agent-hub/PROTOCOL.md` 仅作多机 CLI 调度机制参考。

- **当你作为总控（Commander）运行时**：先运行 `python .agent-hub/bin/hub.py plan --host claude`，结合 `docs/04_V2_AI执行大纲与阶段任务清单.md` 与 `.agent-hub/HANDOFF.md`（如有）决定将各角色分配给本机在线 CLI Worker 或按 `AGENTS.md` 分级执行。
- **当你作为被派单的子执行节点（Worker）运行时**：严格遵守派单提示中的目录边界锁，严禁越界修改他人目录。
