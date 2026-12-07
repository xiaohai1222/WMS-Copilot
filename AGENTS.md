# WMS-Copilot 项目 Agent 启动规则

本项目为「跨境云仓智能运维 Copilot（WMS-Copilot）」，代码根目录为 `D:\agent\gemini\product\WMS-Copilot`。

## 每次新会话 / 开工前必须执行

1. **先读总控大纲与进度（仅主会话总控执行，Worker 免读）**：
   - 做 **WMS 业务开发**时，总控只读 `docs/04_V2_AI执行大纲与阶段任务清单.md`；
   - 做 **`.agent-hub/` 调度开发**时，总控只读 `docs/05_AgentHub_智能额度调度总纲.md`；
   - **严禁跨线全读**；`docs/03_V2产品蓝图与体验设计手册.md`（仅用户自阅）与 `docs/archive/**`（历史归档）AI 一律不默认读取；
   - **被派单的 Worker（Codex / Cursor / 子 Agent）免读大纲与 `HANDOFF.md`**，直接按派单 Prompt 操作目标文件并跑测。
2. **先汇报进度与方案再动手**：根据对应活跃大纲的总进度看板，明确告诉用户当前所处 Phase/Stage 和下一步具体计划，征得确认后再进行多文件开发。
3. **严格业务脱敏与安全红线**：所有业务数据、规则文档、订单/物流数据必须为虚构脱敏数据；严禁硬编码真实 API Key、数据库密码或外部敏感信息。
4. **AI 研发 + 用户主责产品体验与测试闭环（PM/QA-in-the-Loop）**：
   - **每步必停、交用户亲测**：每个小功能/阶段只跑必要的基础自动化冒烟，**禁止 AI 一口气连续推进多阶段不让用户上手**；每做完一步必须先给出 3–5 步极简《人工体验引导》（打开哪个地址、点哪里、测哪几个场景、重点观察什么），等用户真实使用并反馈体感与问题。
   - **先讲根因与方案，确认再修**：拿到用户反馈后，结合 AI 观察到的问题，必须先用大白话讲清楚**“为什么会这样（涉及哪项技术/模块）→ 可选修复方案”**，**等用户拍板确认后再派子 Agent/Worker 修复**，帮用户通过亲身参与把业务链路与技术取舍刻进脑子里（面试才能底气十足）。
   - **极简大白话汇报（严禁长篇代码刷屏）**：用户以业务/Java 背景为主、不看 Python 细节。常规完工汇报控制在 200~350 字内，固定只说 3 件事（干完了啥 / 测过没 / 下一步请你怎么测）；仅当涉及核心架构或算法取舍时才顺带补充 1 句，纯样式或小改动严禁硬凑面试点。详细架构题静默追加到 `docs/interview_qa.md`。
5. **实时回写进度**：每次完成阶段或子任务后，立即回写更新对应活跃大纲（`docs/04_V2_AI执行大纲与阶段任务清单.md` 或 `docs/05_AgentHub_智能额度调度总纲.md`）的勾选状态与进度日志。
6. **强制「去 AI 味」体验红线（UI + 交互 + 文案）**：所有新增或改造页面、组件与 Agent 业务输出必须像真实企业级 B 端运维 SaaS（参考 Linear / Vercel / 真实 WMS 后台的克制质感），严禁出现典型 AI 模板味：
   - **视觉克制**：禁用紫蓝/彩虹炫光渐变、霓虹发光边框、无意义的玻璃拟态与重阴影套娃卡片；坚持低饱和中性底色 + 1 个主品牌强调色 + 清晰 `1px` 细边框与对齐栅格。
   - **组件与文案克制**：禁止标题/按钮/标签乱贴 Emoji 图标（统一用线性矢量图标如 Lucide）；禁止编造空洞的 AI 宣传口号、装饰性统计假卡片或冗余引导语；表单、表格、操作按钮直给高效、信息密度适中。
   - **Agent 业务回复克制**：禁用“好的，很高兴为您服务 / 综上所述 / 希望以上内容对您有所帮助”等机器套话，结论先行、短句分点、直接给可执行动作。
   - 每次向前端 Worker（Cursor）或子 Agent 派单开发 UI 时，必须显式附带上述「去 AI 味」约束并作为验收项。

## 去中心化多智能体调度与目录边界锁（统一由 `.agent-hub/` 驱动）

本项目内置与业务代码完全解耦的研发调度插件 `.agent-hub/`（当前作为仓内插件服务 WMS-Copilot 主线交付，后续将抽离为独立项目），**不再将固定 AI 工具写死绑定到固定目录**：

- **谁是总控（纯指挥官原则）**：当前与用户直接对话的工具即本次会话的唯一总控（Commander），开工前必须先读 `.agent-hub/PROTOCOL.md` 并运行 `python .agent-hub/bin/hub.py plan --host <antigravity|codex|claude|cursor>`，同时检查 `.agent-hub/HANDOFF.md` 衔接跨电脑进度。**主力对话只负责和用户对齐方案、派单、监督验收与回写大纲，不亲自下场写业务代码**；当某角色路由到总控自身（如 `antigravity` 承担 `[backend]`）时，必须开独立子 Agent 下场编码与跑测，外部角色则通过 `hub.py dispatch` 派给在线 CLI Worker。
- **按角色锁目录（不按工具名写死）**：任务分发统一通过 `hub.py dispatch --role <role>` 按 `.agent-hub/routing.json` 与本机在线 CLI 动态路由（缺失工具自动降级由总控兜底），严格遵守三大角色目录边界锁：
  - `backend`：`apps/agent/**`、`apps/mcp-server/**`、`data/kb_docs/**`、`infra/**`
  - `frontend`：`apps/web/**`（须对齐 `docs/architecture.md` 的 SSE 协议与 Mock/Real 切换）
  - `reviewer`：`evals/**`、`data/eval_dataset.jsonl`、`docs/review_*.md`
  - `tooling`：`.agent-hub/**`、`dev-control/**`、`scripts/**`、`docs/05_*`
- **进度大纲唯一回写权**：仅当前总控（Commander）在验收完成后统一回写 `docs/04_V2_AI执行大纲与阶段任务清单.md` 或 `docs/05_AgentHub_智能额度调度总纲.md`；被派单的子执行节点（Worker）严禁越界修改他人目录或大纲文档。
- **系统级自动化钩子（`.agents/hooks.json` + `.agent-hub/bin/agy_hook.py`）**：本仓库已启用 Antigravity 生命周期硬钩子（`SessionStart` 自动加载本机路由、`PreToolUse` 硬拦截主会话越界直写在线外部 CLI 目录、`PreInvocation` 长对话防漂移心跳），多模块任务必须同回合并发派发外部 CLI 与内置子 Agent。
- **派单透明化必报明细（禁止只写“已派发 X 路”）**：每轮派发子 Agent 或外部 CLI 时，总控必须在发车汇报中固定输出：① 一句话总数统计（如“本轮共派发 3 个执行节点：`antigravity` 内置子 Agent × 2 + `cursor` 外部 CLI × 1”）；② 一张 4 列表格（`编号 | 派给谁（执行体） | 模型 / 渠道 | 负责范围与具体任务`），让用户一眼看清谁在干什么、用了什么模型档位。
- **收官结算表必报**：每轮所有 Worker 收工后，总控通过 `python .agent-hub/bin/hub.py summary --last <N>` 获取真实耗时与 Token 数据，在完工汇报中附带结算表（`编号 | 执行体 | 模型 | 任务 | 耗时 | Token 消耗 | 结果`，估算值带 `~` 前缀，底部附合计）。
- **改完代码后自动重启对应本地进程（执行铁律）**：凡修改了本地常驻服务或看板代码且测试通过后，必须由总控直接通过 `node dev-control/manager.cjs restart <target>`（或重启对应进程）自动重启并做健康探活，不再让用户手动去控制台点重启。服务映射如下：
  - `.agent-hub/bin/ui_server.py` -> `hub` (`:8200`)
  - `apps/agent/**` -> `agent` (`:8100`)
  - `apps/mcp-server/**` -> `mcp` (`:8101`)
  - `apps/web/**` -> `web` (`:3001`)
  - `dev-control/**` -> 控制台对应进程 (`:17332`)
