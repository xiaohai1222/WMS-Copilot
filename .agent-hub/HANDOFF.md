# WMS-Copilot 会话交接快照（2026-12-22 22:35）

- **当前分支**：`feat/rca-engine-refactor`（已推送至 `origin/feat/rca-engine-refactor`）
- **本地服务状态**：`:8100`（agent）、`:8101`（mcp）、`:3001`（web）仍运行旧代码，尚未重启。
- **护栏状态**：**暂未封箱**。明天在公司最终确认无误后再一键封箱，然后新开会话推进主线。

---

## 一、本次已完成：1A 精简门禁与跨工具治理收敛

1. **1A 精简门禁体系落地**：
   - **日常零打扰**：仓内业务文件写入与常规命令默认免弹窗放行；保留数据库写、破坏性 Git、整目录递归强删、`.env` 敏感文件与命令行改写治理路径硬拒。
   - **治理路径双开关保护**：受保护治理路径（`.agent-hub/`、`.agents/`、`AGENTS.md`、`CLAUDE.md`、`.cursor/rules/`、`docs/agent_playbook.md`）默认冻结，仅当 `.agent-hub/local.override.json` 中 `"governance_write_enabled": true` 时放行；外部 CLI 独立进程靠 `--owned-files` + Worktree + `merge_worktree` 合并门禁兜底。
   - **全链路结算取证**：`AGENTS.md`、`docs/agent_playbook.md` 与 `agy_hook.py` 统一要求全部工作结束后跑 `hub.py agy-stats` / `hub.py summary` 取证出 4 列实测表。

---

## 二、封箱前确认事项

1. **恢复双开关**：确认 `.agents/hooks.json` 中 `"enabled": true`，且 `.agent-hub/local.override.json` 中 `"governance_write_enabled": false`。
2. **真机实测与提交**：实测写业务文件免弹窗、写治理文件硬拒、跑 `agy-stats` 免弹窗通过后，再确认封箱并提交；封箱后**新开一个会话**，切回 WMS-Copilot 主线。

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
