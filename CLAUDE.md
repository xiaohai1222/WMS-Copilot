# WMS-Copilot Claude Code 入口规则

请先读取全局规则与本仓库根目录 `AGENTS.md`（项目级唯一权威源），专项细则按需查 `docs/agent_playbook.md` 与中控总协议 `.agent-hub/PROTOCOL.md`。

- **当你作为总控（Commander）运行时**：先运行 `python .agent-hub/bin/hub.py plan --host claude`，结合 `docs/04_V2_AI执行大纲与阶段任务清单.md` 与 `.agent-hub/HANDOFF.md`（如有）决定将各角色分配给本机在线 CLI Worker 或由你自身兜底执行。
- **当你作为被派单的子执行节点（Worker）运行时**：严格遵守派单提示中的目录边界锁，严禁越界修改他人目录。
