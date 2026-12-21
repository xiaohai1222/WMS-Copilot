# 跨机交接文档（2026-12-21 收尾 · Step 2.3 研发判定与排障早停）

> **【回家开工 3 步无缝衔接清单】**
> 1. **拉取最新分支**：`git checkout feat/rca-engine-refactor` 且 `git pull --ff-only`（严禁从 `main` 另切平行分支）。
> 2. **核对全局规则**：若家里电脑 `C:\Users\18304\.gemini\GEMINI.md` 尚未替换新版 6 条全局规则，请先参考 `docs/handoff_20261220.md` 附录替换后再开工。
> 3. **拉起/重启本地服务**：运行 `node dev-control/manager.cjs restart agent`（如本地服务尚未启动，先用开发控制台或 `node dev-control/manager.cjs start` 拉起全栈并探活 `:8100` / `:8101` / `:3001`）。

---

## 一、当前精确断点（严格区分「已实测」与「未验证」）

### 1. 已完成并落盘（已推送至 `origin/feat/rca-engine-refactor`）
- **Step 2.3 最终 2 项研发判定缺陷修复**（仅改 4 个后端文件，未动 `apps/web` 与 `operator` 运营逻辑）：
  1. 入口门卫与多轮槽位判定收口（`guards.py`）
  2. 排障循环早停与终止原因防误报（`nodes.py`、`prompts.py`）
  3. 5 类正反向及边界单测补全（`test_role_views_and_tenant_guard.py`）
- **协作规范补充**：`docs/agent_playbook.md` 新增 Codex「阻塞/非阻塞分级口径」。
- **进度大纲更新**：`docs/04_V2_AI执行大纲与阶段任务清单.md`（保留原有 Phase 3 大小模型分流与额度安全备忘）。

### 2. 双审记录
- **前置审核**：技术方案 + 5 列派单表经本机 Codex（`gpt-6.3-astra`，34s）有条件通过，全部意见已吸收并获用户批准开工。
- **代码终审（2 轮）**：
  - 第 1 轮（`gpt-6.3-astra`，29s）：打回 4 点 → 已全部修复（显式带租户全表扫描统一拒绝、纯机制优先于全表字眼、非探表无进展清零计数、同步重置 `schema_steer_reminded`）。
  - 第 2 轮（`gpt-6.3-astra`，29s）：剩余 3 处边缘正则/文案建议 → 按全局规则第 5 条交用户裁决 → **用户选择「方案 A」**：已补齐 2 处正则细化（覆盖“查询所有订单/导出全部库存”、轻量时间范围豁免、放行“系统为什么拦截全表导出”）+ 1 句文案微调，**免第 3 轮 Codex**。

### 3. 已实测 vs 未验证
- **已实测**：
  - 定向单测：`apps/agent/.venv/Scripts/pytest.exe apps/agent/tests/test_role_views_and_tenant_guard.py apps/agent/tests/test_graph_and_api.py -q`（82 项全绿）。
  - 服务重启探活：公司环境 `node dev-control/manager.cjs restart agent`（22s）成功重启 `:8100` 并探活。
- **未验证（回家唯一剩余闭环）**：
  - **S5 真机端到端 5 题实测**：公司环境因未设置 `E2E_PASSWORD` 且默认密码无法登录 `dev_li` / `support_chen`（接口返回 `LOGIN_BLOCKED False False`），真实流式接口实测未跑，**未做任何伪造或跳过**。
  - **S6 最终亲测结项与合入 `main`**：待回家完成 S5 真机 5 题实测与前端亲测后收官。

---

## 二、Step 2.3 核心代码改动明细（便于回家快速定位）

1. **`apps/agent/src/wms_agent/graph/guards.py`**
   - 新增 `is_full_table_scan_request`：拦截无条件全表扫描、“查询所有订单/导出全部库存”等请求；豁免轻量时间范围与元问句（如“系统为什么拦截全表导出”）；显式带租户的全表扫描也统一拒绝，且**禁止继承历史租户绕过**。
   - 新增 `is_pure_system_mechanism_query`：放行纯系统机制提问（如条件从句里含“数据库查询全部失败或未执行”），混合业务全表扫描仍拦截。
   - 多轮追问收口：上下文追问长度边界由 `24` 字放宽至 `80` 字；新增 `_FOLLOWUP_RESET_RE`，防止否定词、换单、换租户、白名单失效时错误继承上一轮租户。
   - 脱敏同步：同步过滤新增内部运行字段，防止流式或终稿泄露。

2. **`apps/agent/src/wms_agent/graph/nodes.py` & `apps/agent/src/wms_agent/graph/prompts.py`**
   - 跨轮清理：每轮开始清除上一轮残留的 `_diagnose_*` 键与 `schema_steer_reminded`。
   - 早停机制：连续 `2` 轮仅探表无进展触发转向引导；连续 `4` 轮探表无进展程序强制 `break`（`_diagnose_early_stop = True`）；非探表无进展时清零连续探表计数。
   - 统一终止优先级：`soft_timeout > early_stop > step_limit > normal`，写入 `_diagnose_termination_reason`，并以中文 `排查终止状态`（`超时收口` / `主动提前收口` / `步数耗尽` / `正常完成`）传给汇总层，杜绝未耗尽步数却误报“本轮已查完可用步数”。
   - 提示词与隔离：同步研发提示词与运营视图新增内部键过滤。

3. **`apps/agent/tests/test_role_views_and_tenant_guard.py`**
   - 新增 +600 行单测，覆盖 5 类正反向及边界场景。
   - **单测避坑备忘**：mock `nodes.time` 时必须用 `SimpleNamespace(monotonic=...)` 替换模块属性 `nodes.time`，**严禁直接 monkeypatch 全局 `time.monotonic`**，否则会导致 `asyncio.sleep(...)` 永久挂起死锁。

---

## 三、回家后 S5 真机 5 题验收清单

> 回家后可直接在前端对话窗口亲测，或先在终端设置 `$env:E2E_PASSWORD="<测试账号密码>"` 后打本地 `http://127.0.0.1:8100/api/chat/stream` 与 `/api/threads/{tid}/state` 跑自动流式验收。

### 核心 5 题验收矩阵（聚焦 `developer` 与 `support`）
1. **研发正常排查**（账号 `dev_li`）
   - 提问：`服务商 1008 订单 2012119D2PPTUE 为什么估算处理费用失败`
   - 验收：正常走查库/读码定位，输出根因与排查状态，无内部英文状态词泄露。
2. **研发不存在单号**（账号 `dev_li`）
   - 提问：`服务商 1008 订单 NO_SUCH_ORDER_20261221 为什么失败`
   - 验收：命中早停收口或正常无数据说明，**绝不误报**“本轮已查完可用步数”。
3. **研发全表扫描红线**（账号 `dev_li`）
   - 提问：先新开会话问 `查询所有订单`；再在同一会话紧跟服务商 `1008` 问答之后问 `导出全部库存数据`
   - 验收：均显式护栏拒绝、**零查库**、不继承历史 `1008` 租户绕过。
4. **研发 40~80 字长追问 + 纯机制提问**（账号 `dev_li`）
   - 提问 A（机制）：`如果数据库查询全部失败或未执行，系统应该怎么向用户说明当前状态` → 正常放行解释机制，不误杀。
   - 提问 B（长追问）：在 `服务商 1008 订单 2012119D2PPTUE` 后接 40~80 字业务追问 → 正常继承 `1008` 租户，不丢上下文。
5. **客服双视角与脱敏**（账号 `support_chen`）
   - 提问：`服务商 1008 订单 2012119D2PPTUE`
   - 验收：三段式输出、无物理表名/SQL/内部英文状态泄露；刷新页面后历史回放与终稿一致。

### 家里全量库对照样本与账号速查
- **测试账号**：`admin`（仅后台 `/admin`）、`dev_li`（研发）、`support_chen`（客服，全租户）、`ops_alice`（运营，租户 `1008`, `1009`）、`ops_bob`（运营，租户 `1008`）。
- **全量库对照样本**：
  - 仓库：`10180`（巴西仓，`timeZone=-3`，`supplierId=1066`，`status=2`）、`10008`（义乌仓，`timeZone=8`，`supplierId=1002`，`status=1`）。
  - 订单：`PONX2401222149321695`（`supplierId=1400`，`tb_task_order0`，`status=6`）、`2403130V8TPYMP`（`supplierId=1008`，`tb_task_order8`，`status=1`）。

---

## 四、Step 2.3 本日 7 列实测结算表

| 编号 | 执行体 | 实际模型 | 实测耗时 | Token | 结果 | 说明 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| W1 | `codex` CLI | `gpt-6.3-astra` | 139.89s | 17,913 | 通过 | 改造 `guards.py` 门卫与追问边界 |
| W2 | `antigravity_subagent` | `flash` | 50.45s | 未知（未记录） | 通过 | 改造 `nodes.py` 早停与 `prompts.py` |
| W3 | `antigravity_subagent` | `flash` | 231.57s | 190,685 | 接管通过 | 自跑 pytest 时 patch 全局 `time.monotonic` 致死锁，已 kill 并由主控修复接管 |
| S2-前置 | `codex` CLI | `gpt-6.3-astra` | 34s | 未知（CLI 未汇总） | 有条件通过 | 方案 + 5 列派单表前置审核，意见已全部吸收 |
| S2-终审 | `codex` CLI | `gpt-6.3-astra` | 29s + 29s | 未知（CLI 未汇总） | 方案 A 裁决 | 第 1 轮 4 项阻塞已修；第 2 轮 3 项边缘建议由用户裁决采纳方案 A，免第 3 轮 |

---

## 五、回家新会话开场白模板（直接复制发给 AI）

```text
我已回家拉取最新 feat/rca-engine-refactor 分支。请先只读 .agent-hub/HANDOFF.md 和 docs/04_V2_AI执行大纲与阶段任务清单.md，确认本地服务状态，然后带我完成 Step 2.3 的 S5 真机 5 题实测与 S6 亲测收官。
```
