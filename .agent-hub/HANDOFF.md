# WMS-Copilot 会话交接快照（2026-12-22 22:35）

- **当前分支**：`feat/rca-engine-refactor`（已推送至 `origin/feat/rca-engine-refactor`）
- **本地服务状态**：`:8100`（agent）、`:8101`（mcp）、`:3001`（web）仍运行旧代码，尚未重启。
- **护栏状态**：**暂未封箱**。明天在公司最终确认无误后再一键封箱，然后新开会话推进主线。

---

## 一、本次已完成：安全隔离与方案 B 门禁体系

1. **阶段 2A~2D、波次 1~2 已落地**：
   - Cursor 动态选模、Worktree 物理隔离与防漂移/越界合并门禁、HMAC 哈希链防回滚授权引擎（`grant_engine.py`）、策略引擎（`hook_policy.py`）、生命周期钩子（`agy_hook.py`）。
   - 上下文膨胀预警改为按模型窗口 `70% / 85% / 95%` + 5% 迟滞防抖；主会话 `Stop` 不再误关维护态。
2. **方案 B 与 3 项收尾 Bug**：
   - **日常零打扰**：仓内业务文件写入、仓库根目录只读（Bug 1）、可信测试/检查/构建/重启/合规隔离派单、纯业务文件 `merge_worktree` 均免 PowerShell 票据直放。
   - **底线硬锁**：永久禁区（`.env*`/`.git`/状态库/锚点）硬拒；治理路径（`.agent-hub/`、`.agents/`、`AGENTS.md`、`docs/agent_playbook.md`）直接写入或合回都必须双条件维护态 + 有效票据（独立于 `require_grant` 开关）；破坏性 Git、工作流、非常规脚本需人工确认；关闭长参数缩写，跟踪 `cd` 工作目录，拦截测试输出参数写入治理目录/仓外。
   - **Bug 2**：`PostToolUse` 不再误吊销正常/分类命令的票据（只在 `hard_deny` 时吊销）。
   - **Bug 3**：`hub.py` 中 `_record_host_task` / `_finish_failed_task` 两处 `run_id` 未定义已修复。
3. **验证结果**：`test_grant_engine.py` 13/13、`test_agy_hook.py` 36/36、`test_hub_scheduler.py` 定向门禁与防缩写 2/2，全部通过。
4. **独立审查**：Codex 方案前置审 2 轮 + 交付终审 2 轮，指出的阻塞已全部修复并补了对抗单测；第 3 轮终审因 Codex 额度耗尽中断（未检出新阻塞），**Codex 第 3 轮未完成（原因：额度耗尽）**。

---

## 二、明天公司首要事项（先把这一套收完并封箱，再推进主线）

1. **可选复核**：Codex 额度恢复后，可补跑 1 次只读终审确认（重点核对 `hook_policy.py` 的可信入口与输出参数拦截）。
2. **公司机亲测**：`git pull` 后简单体验——改业务文件、跑测试是否零弹窗；尝试改 `.agent-hub/` 是否被拦。如有规则微调一并收口。
3. **公司机首次使用注意**：`.agent-hub/local.override.json` 与 state 目录不入 Git，公司机按 `local.override.example.json` 本地生成即可；授权锚点在仓外（`LOCALAPPDATA`），首次使用会自动初始化。
4. **一键封箱命令（确认满意后在项目根目录 PowerShell 执行）**：
   ```powershell
   python .agent-hub/bin/hub.py grant revoke --all --reason "方案B收尾封箱"; python .agent-hub/bin/hub.py maintenance disable --reason "方案B收尾封箱"; python -c "import json; from pathlib import Path; p=Path('.agent-hub/local.override.json'); d=json.loads(p.read_text(encoding='utf-8')); d['maintenance_unlock_allowed']=False; p.write_text(json.dumps(d, ensure_ascii=False, indent=2)+'\n', encoding='utf-8'); print('SEALED OK')"
   ```
   > 封箱后**新开一个会话**，切回 WMS-Copilot 主线。

---

## 三、WMS-Copilot 主线进度与下一步

- **总体进度**：Phase 2.1 / 2.2 已验收结项；Phase 2.3（多工程读码引擎 + Safe Multi-DB MCP）与 Phase 2.4（双视角输出与研发定位浮框）核心代码已落地；当前停在 **Step 2.3 收尾（研发判定与排障早停改造）**，82 项定向单测曾全绿，待真机实测收官。
- **8 个业务文件**（已作为独立 `wip` 提交推送，内容未做任何改动）：
  - `apps/agent/src/wms_agent/graph/{guards,nodes,prompts}.py` + `apps/agent/tests/test_role_views_and_tenant_guard.py`：全表扫描硬拦截（禁继承历史租户绕过）、纯机制提问放行、80 字长追问收口、连续探表 2 轮引导 / 4 轮强制早停、四级终止状态汉化；
  - `apps/mcp-server/src/wms_mcp/tools/code_explorer.py` + `apps/mcp-server/tests/test_code_explorer.py`：读码与索引边界加固；
  - `apps/web/components/chat/{activity-capsule,tool-call-card}.tsx`：活动胶囊与工具卡片状态展示优化。
- **封箱后主线 4 步待办（按顺序）**：
  1. 修复 `demo_workspace` 测试夹具，跑通 `apps/agent/.venv/Scripts/pytest.exe apps/agent/tests/test_role_views_and_tenant_guard.py` 与 `apps/mcp-server/.venv/Scripts/pytest.exe apps/mcp-server/tests/test_code_explorer.py`；
  2. 加固 `guards.py` 的 JSON / 冒号格式脱敏边界（属于脱敏护栏，高风险，需走 Codex 前置审 + 终审）；
  3. 修复 `apps/web` 中 `dev-handoff-card.tsx:157` 重复 key，并跑 `cd apps/web; npx tsc --noEmit; npm run lint`；
  4. 按顺序重启探活（`node dev-control/manager.cjs restart mcp` → `agent` → `web`），执行 **S5 真机 5 题流式实测**（覆盖正常 / 异常 / 越权 / 多轮追问，校验首包与增量、防瞬时泄露、终稿与历史回放）及研发/客服双角色亲测；通过后回写 `docs/04_V2_AI执行大纲与阶段任务清单.md`，并整理面试复盘到 `docs/interview_qa.md`。
