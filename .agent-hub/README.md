# .agent-hub 多智能体去中心化中控使用速查

本目录独立于业务代码（`apps/`），随 Git 仓库一起同步到 VPS。换任意电脑 `git pull` 后，**你打开哪个 AI 工具（反重力 / Codex / Claude Code / Cursor），谁就是今天的总控**，本机其余可用的 CLI 自动变成执行节点；缺失的工具自动按 `routing.json` 无感降级。

## 常用命令（纯 Python 3，零额外依赖）

```powershell
# 1. 探测当前电脑有哪些可用的 Agent CLI
python .agent-hub/bin/hub.py probe --host antigravity

# 2. 查看当前电脑各角色（backend/frontend/reviewer）会自动路由给谁、如何降级
python .agent-hub/bin/hub.py plan --host antigravity
# 如果你今天改用 Codex 当总控，把 --host 换成 codex 即可：
python .agent-hub/bin/hub.py plan --host codex

# 3. 本机个性化配置（自动写进被 .gitignore 忽略的 local.override.json，不影响另一台电脑）
python .agent-hub/bin/hub.py config set-machine office-laptop
python .agent-hub/bin/hub.py config disable cursor      # 回家或不想用某个工具时临时关掉
python .agent-hub/bin/hub.py config enable cursor       # 重新启用
python .agent-hub/bin/hub.py config set-prefer frontend antigravity,self
python .agent-hub/bin/hub.py config show

# 4. 派单测试（--dry-run 预演不消耗额度）
python .agent-hub/bin/hub.py dispatch --role reviewer --host antigravity --prompt "审查 apps/agent" --dry-run

# 5. 下班前写一句交接快照 → git push → 晚上回家 git pull 秒接班
python .agent-hub/bin/hub.py handoff --host antigravity --note "Phase 2 RAG 已完，回家继续 Phase 3 LangGraph"
```

## 未来新增一个新智能体（例如 Gemini CLI / Qwen Code）

打开 `.agent-hub/registry.json`，照着 `codex` 复制新增一段 JSON（填好 `detect_commands` 和 `dispatch_cmd`），再在 `.agent-hub/routing.json` 把它排进目标角色的 `prefer` 列表即可，不需要改任何 Python 代码。
