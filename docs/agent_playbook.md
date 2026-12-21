# WMS-Copilot Agent 专项执行手册（按需读取）

本手册承接 `AGENTS.md` 中的低频操作细则，仅在执行对应任务（多路并发派单、Codex 审查调用、长耗时脚本开发、前端 UI 开发或服务重启）时按需读取。

## 1. 目录边界、混排参数与两张透明表规范
- **目录边界隔离**：
  - `backend`：`apps/agent/**`、`apps/mcp-server/**`、`data/kb_docs/**`、`infra/**`
  - `frontend`：`apps/web/**`
  - `reviewer`：`evals/**`、`data/eval_dataset.jsonl`、`docs/review_*.md`
  - `tooling`：`.agent-hub/**`、`dev-control/**`、`scripts/**`、`docs/05_*`
- **派单参数约定**：
  - 大头开发 `backend` 优先 `antigravity` + `cursor`，`frontend` 优先 `cursor` + `antigravity`；
  - 独立验收 `reviewer` 优先 `--agent codex`；少量前后端小任务均可派 `--agent codex` 补位；
  - 含代码/引号的长 Prompt 一律用 `--prompt-file`。
- **5 列派单明细表（按主规则分级适用，非代码杂活豁免）**：
  - 列：`编号 / 执行体 / 具体模型 / 预估耗时 / 独占职责`
  - 预估耗时须贴近执行体真实基线（如 `cursor`/`codex` 常规多文件或大文件按 `2–3m` 估），并与 `--eta-seconds` 一致。
- **子 Agent 模型与命名建议**：读文件/文档/小脚本用 `flash_lite`，常规开发用 `flash`，核心架构/深排障/审计用 `inherit` 或 `pro`；调用 `invoke_subagent` 时用 6–14 字中文动宾任务标题，避免泛化角色名。
- **空槽补位与局部先验**：多路并发时先收工的路可立即做局部校验或补派无文件冲突的待办任务，严禁抢占在跑路文件。
- **收官结算表（按主规则分级适用，非代码杂活豁免）**：
  - 列：`编号 / 执行体 / 具体模型 / 实测耗时 / Token / 结果 / 说明`
  - 涉及外部 CLI 时同步执行 `python .agent-hub/bin/hub.py summary --last <N>`；
  - 必须逐路写明具体执行体与具体模型（如 `antigravity_executor` + 执行模型、`codex` + `gpt-6.3-astra`、`cursor` + `Auto`、`antigravity_subagent` + `flash`/`flash_lite`/`inherit(主控同模型)`）；无法直接观测的实测耗时或 Token 必须填 `未知` 或 `—`，严禁估算。

## 2. 长耗时脚本（预估 >1 分钟）并发规范
派单指令必须写死以下 4 项要求：
1. Python CPU/文本解析密集用多进程（禁多线程撞 GIL），I/O 密集用异步或多连接；
2. 超大单文件/海量分表采用「1 读 + N 写」表级/分片级哈希分流并发；
3. 并发度按本机 CPU 核数动态匹配，读写优先落固态/原生卷（避开机械盘与 WSL2 跨系统目录挂载）；
4. 强制每 15~30 秒输出实时进度/速率/ETA，并支持分片断点续跑或幂等补跑。

## 3. Windows 下 Codex 可靠调用与防挂起规范
- 通过 UTF-8 stdin 管道调用 `codex exec -s read-only -`；
- 由主控主动将必要源码片段、`git diff` 与上下文写入 Prompt，并显式要求“不要运行任何 shell 命令”；
- 限定输出三段：「事实纠偏 / 遗漏边界 / 精简修订建议」（≤ 450 字）；
- 默认超时 90s；若 Codex 不可用、配额耗尽或超时，允许降级继续，但必须向用户显式标注「Codex 未审（原因）」，严禁伪装通过。

## 4. 本地托管服务自动重启映射与钩子护栏
- **重启命令**：`node dev-control/manager.cjs restart <target>`（仅以下 4 个托管服务支持自动重启并探活）：
  - `.agent-hub/bin/ui_server.py` -> `hub` (`:8200`)
  - `apps/agent/**` -> `agent` (`:8100`)
  - `apps/mcp-server/**` -> `mcp` (`:8101`)
  - `apps/web/**` -> `web` (`:3001`)
  - 注：`dev-control/**`（控制台 `:17332`）不在 `manager.cjs` 托管列表内，不可通过该命令重启自身，改动后需提示用户或独立重启控制台进程。
- **轻量钩子护栏（`.agents/hooks.json` + `.agent-hub/bin/agy_hook.py`）**：
  - 开局注入仅输出 4–5 行紧凑动态状态与权威入口锚点；
  - 保留数据库写操作安全红线、并发文件租约防撞车锁；
  - 保留 `150K/220K/300K` 上下文压缩预警（当单会话已压缩 `≥ 2` 次且再次触达 150K 时，自动提醒直接开新会话，不再继续 `/compact`）；
  - 每 12 步注入 2 行防漂移心跳（第 1 行为实时水位摘要，第 2 行为核心红线提醒）。

## 5. 「去 AI 味」UI / 交互 / 文案验收细则
派单前端 Worker 或子 Agent 开发 UI 时，必须显式附带以下细则作为验收项：
- **视觉克制**：禁用紫蓝/彩虹炫光渐变、霓虹发光边框、无意义的玻璃拟态与重阴影套娃卡片；坚持低饱和中性底色 + 1 个主品牌强调色 + 清晰 `1px` 细边框与对齐栅格（参考 Linear / Vercel / 真实 WMS 后台）。
- **组件与文案克制**：禁止标题/按钮/标签乱贴 Emoji 图标（统一用线性矢量图标如 Lucide）；禁止编造空洞的 AI 宣传口号、装饰性统计假卡片或冗余引导语；表单、表格、操作按钮直给高效、信息密度适中。
- **Agent 业务回复克制**：禁用“好的，很高兴为您服务 / 综上所述 / 希望以上内容对您有所帮助”等机器套话，结论先行、短句分点、直接给可执行动作。
- **面向真人阅读红线**：所有 UI 与看板开发必须站在真人使用者视角，使用自然中文人话，严禁直接暴露底层英文工具名（如 `read_file`/`send_message`）、内部代号（如 `antigravity_live`/PID）、原始 Prompt 套话或代码正则；优先展示“在干什么、走到哪一步、大概还要多久”。

> **跨机全局规则基线**：全局 `GEMINI.md`（仓库外）统一使用 `v2026-12-20` 6 条精简终稿（默认只读授权锁 + Codex 双审），换机拉代码后顺手核对一致。
