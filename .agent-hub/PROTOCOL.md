# .agent-hub 多智能体去中心化中控协议（CLI 调度与文件锁机制）

> **权威定位声明**：本文仅定义 `.agent-hub` CLI 调度、DAG 分片与文件互斥锁机制；审批授权、两类执行分级、双审闭环与派单/结算表格式，一律以根目录 `AGENTS.md` 与 `docs/agent_playbook.md` 为唯一权威。
> **核心原则**：本协议不属于任何单一 AI 厂商。无论用户当前在公司电脑、家里电脑还是全新机器上打开了 **Antigravity（反重力）、Codex、Claude Code 或 Cursor**，**当前与用户对话的 AI 就是总控（Commander / Host）**，本机其余可用的 Agent CLI 自动作为执行节点（Workers）。

---

## 一、总控上岗 4 步曲（每次新会话 / 换电脑接班必做）

1. **读进度与架构**：
   - 先读 `docs/04_V2_AI执行大纲与阶段任务清单.md`（确认当前 Phase）与 `.agent-hub/HANDOFF.md`（如存在，读取上一台电脑留下的交接上下文）。
   - 核对 `docs/architecture.md` 保持前后端分离接口契约一致。
2. **探测本机实时在线员工（1 秒）**：
   - 运行：`python .agent-hub/bin/hub.py plan --host <你的工具ID>`（如 `antigravity`、`codex`、`claude`、`cursor`）。
   - 该命令会自动综合 `registry.json`、`routing.json`、本机已安装 CLI 状态及 `local.override.json` 个人开关，输出每个角色（`backend` / `frontend` / `reviewer`）今天应该派给谁，以及没装对应工具时的**自动降级落点**。
3. **先定分工，确认再派单**：
   - 向用户简短汇报“本机检测到哪些 Agent 可用 + 本轮各角色分工（谁干后端、谁干前端、谁做审查）”，征得同意后再并行派发。
   - **严格目录锁**：不同角色严禁修改彼此负责的目录（见 `routing.json` 的 `scope` 约束）。
4. **派活、收口与交接**：
   - 路由到 **外部 CLI Worker**（如 `codex` / `claude` / `cursor`）时，通过 `python .agent-hub/bin/hub.py dispatch --role <role> --host <host> --prompt-file <file>` 调用，结果与日志自动落盘到 `.agent-hub/runs/` 并返回结构化 JSON。
   - **路由到 `self`（总控自身）** 时：按根目录 `AGENTS.md` 的两类执行分级（普通改动 / 高风险改动）决定——普通改动获批后由主控直改；高风险改动或多路协作按真实依赖自然分工（强耦合不强拆），可由主控直改或拉起内置子 Agent / 外部 CLI 协同，并严格走完前置审与交付终审闭环。
   - 全部完成后，由总控统一验收、按需更新 `docs/04_V2_AI执行大纲与阶段任务清单.md`，并用极简大白话向用户做唯一总汇报。

---

## 二、切换总控主体与换电脑无缝衔接规范

- **公司电脑 → 家里电脑**：
  1. 下班前在公司运行 `python .agent-hub/bin/hub.py handoff --note "今天完成了什么，晚上回家接着做什么"`（写入 `.agent-hub/HANDOFF.md`）并 `git commit && git push`。
  2. 回家后 `git pull`，随便打开家里有的任意 AI（如反重力或 Codex），说一句 **`继续`** → 新总控读 `HANDOFF.md` + 跑 `hub.py plan`，发现家里没有 Cursor 自动把前端降级给自己，无缝接力！
- **新增未来智能体（如 Gemini CLI / Qwen Code / Aider）**：
  - 只需在 `.agent-hub/registry.json` 新增一段工具定义，并在 `.agent-hub/routing.json` 里把它排进对应角色的 `prefer` 列表即可，**零 Python 代码改动**。
- **单机个性化配置（不污染 Git）**：
  - 使用 `python .agent-hub/bin/hub.py config ...` 修改当前电脑的启用/禁用开关、并发槽位上限（`set-concurrency`）或角色首选，自动写入被 `.gitignore` 忽略的 `.agent-hub/local.override.json`。

---

## 三、动态 DAG 分片并行协作规范（多任务提速与防冲突）

当需求可拆分为多个相对独立的子任务（无论全后端、全前端还是跨栈）时，总控不再按固定工具硬绑角色，而是使用动态 DAG 并发调度内核提速交付：

1. **DAG 拆片与文件级互斥锁（`owned_files`）**：
   - 每个子任务在计划 JSON 中显式声明 `id`、`capability`、`depends_on` 与独占修改范围 `owned_files`（支持精确文件、目录前缀 `dir/` 或 `dir/**`、通配符）。
   - 先执行 `python .agent-hub/bin/hub.py schedule --plan-file <plan.json> --host <host>` 预演：若同波次内两个任务存在 `owned_files` 重叠，调度器会**自动串行延后**并记录 `auto_serialized_conflicts`；存在循环依赖则直接拦截。
2. **动态能力选将、并发槽位与 Auto-Failover**：
   - 调度器彻底解耦工具与角色：凡未禁用且在线具备对应 `capability`（如在网页或 `config set-caps` 给 Cursor 勾上 `backend`）的 Agent 均纳入候选池，并按 `max_concurrency`（默认 Antigravity 3、其余 2，可用 `config set-concurrency` 调整至 1~8）自动负载均衡溢出。
   - 执行 `python .agent-hub/bin/hub.py run-plan --plan-file <plan.json> --host <host>`：波次内 `dispatch_cli` 任务多线程并行派发，任一 CLI 失败自动 Failover 至下一可用 CLI，全失败则降级给总控兜底；`host_self` 任务登记为 `pending_host`，由总控拉起内部子 Agent 同步并行。
3. **波次越界核查与 Fan-in 统一构建验收**：
   - 每个波次结束后，调度器对比波次前后 `git status --porcelain`，若出现超出本波次 `owned_files` 的变动文件即输出 `boundary_violations` 告警。
   - 全部波次收口后，必须由总控执行 **Fan-in 统一构建、静态检查与端到端/单测验收**，确认无跨文件契约断裂后再统一回写大纲并向用户汇报。
4. **大任务拆片与显式 `--owned-files` 铁律**：
   - 单次改动涉及 >= 3 个独立文件或 >= 2 个独立子功能时，禁止打包塞给单个 CLI 串行执行，必须**按本机实时并发池动态拆片（大 Wave 拆成 3~5 路同回合并发，禁止按角色打包成 2 路）**，并按互不重叠的文件边界充分利用各 Agent 的 `max_concurrency` 并发槽位。
   - **同角色允许多路并行**：拆片维度是“互不重叠的文件边界”而非角色数量，例如前端 2 路 `cursor` 分写两个独立页面；后端 `codex` + 反重力（`antigravity`）子 Agent 分写核心护栏与 API/单测。
   - **`external_first=ON` 协同规则**：按实时水位与任务性质三方灵活混排——外部 CLI（`cursor`/`codex`/`claude` 等）担大头，同时为 `antigravity` 内置子 Agent（`flash` / `flash_lite` 档位）保留 1–2 路协同分担，某方抖动自动补位。
   - 使用 `hub.py dispatch` 并发派发多路任务时，**必须显式传入 `--owned-files`**（仅列出本任务允许修改的文件），避免调度器从提示词正文自动提取时把“禁止修改 XXX”中的文件名误纳入文件锁，引发误撞锁导致并发退化为串行。
   - **共享文件前置波次防撞**：公共契约（如 `apps/web/lib/types.ts`、`apps/web/lib/api.ts`）、导航/入口（如 `admin-shell.tsx`）等多路都可能触碰的共享文件，先用一个小前置波次单独落盘，再让后续多路在互不重叠的 `--owned-files` 下并行，杜绝同文件并发写冲突。
5. **空闲槽位流水线补位（Rolling Backfill）**：发车前区分首波并发与待办补位池（超槽位分片或局部依赖任务）；任意一路提前收工即检查待办池，有前置已完且 `--owned-files` 无冲突任务立刻补派（遵循 `external_first`），若仅剩全员收齐后的联调验收则等待，严禁半路抢占在跑路的文件。
6. **收口闭环验收**：全部波次收口后，统一按根目录 `AGENTS.md` 的串行闭环顺序（`全路完工 → 主控初审（含越界核验）→ 定向/集成验收 → Codex 终审（附代码改动与测试实测证据）→ 按需重启探活 → 真机端到端实测 → 全部工作结束后跑日志取证出 4 列实测表 → 回写活跃大纲`）集中验收，不再单独执行旧版并发二次审核。

---

## 四、派单与结算透明化格式

每次高风险改动或多路并发派发子 Agent / 外部 CLI 时，必须严格遵循根目录 `AGENTS.md` 与 `docs/agent_playbook.md` 规定的：
1. **开工前 4 列人话分工表**（`做什么 / 谁负责 / 预估耗时 / 怎么验收`），高风险改动连同技术方案过本机 Codex 前置审。
2. **完工后 4 列紧凑实测结算表 + 收尾检查清单**（`做了什么 / 执行者与模型 / 耗时 · Token / 结果`），全部工作结束后必跑 `hub.py agy-stats` / `hub.py summary` 取证填报，严禁不查日志填未知或照抄规划模型。
