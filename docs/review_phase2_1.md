# Phase 2.1 独立安全与质量审查

**结论：暂缓放行。** 发现 4 项 P0、8 项 P1、4 项 P2。无归属会话和首次创建并发都能破坏账号隔离。公开部署还存在默认管理员凭证与迁移文件缺失问题。

审查基线为 2026-12-04 本地工作树，基于 `c428c4d`，包含 Phase 2.1 尚未提交的实现。按任务描述实际列出的五组内容完成审查，契约部分同时核对 HTTP 与 SSE。以下路径均相对于仓库根目录。

## P0 · 放行阻塞

| 编号 | 影响与代码证据 | 修复验收标准 |
| --- | --- | --- |
| P0-01 | **历史会话缺少可信归属。** `api/app.py:314–327` 的匿名列表枚举 Checkpointer 后仅排除 `user_id IS NOT NULL` 的行。查状态、对话、恢复审批分别在 `app.py:329–365、370–399、579–628` 调用 `routes_v2.py:136–166` 的共享校验，该校验允许缺少元数据及 `user_id=NULL` 的会话进入 Checkpointer。状态接口可返回历史消息和审批数据。登录用户也可续聊或尝试恢复历史审批，只有提案范围校验。旧 Checkpointer 无元数据时，登录对话还会把旧线程登记到当前账号。失效、停用的凭证在 `auth.py:90–120、146–188` 可降级为兼容主体。兼容分支只有在内部门禁令牌已配置时才校验身份头，空租户名单按现行逻辑表示不限租户。 | 对外会话与审批要求有效登录及可信归属。有凭证但失效返回 401。隔离历史线程，只接受有依据的管理员迁移。评测兼容流量使用独立、受认证入口与独立会话命名空间。 |
| P0-02 | **首次创建线程的归属检查有竞态。** `api/app.py:375–399` 先读取元数据，`routes_v2.py:191–219` 再 UPSERT。不同账号并发请求同一尚未登记的线程 ID 时，双方可通过前置检查，冲突分支仍能更新已有行，且调用方不使用 UPSERT 结果确认归属。Graph 以同一线程 ID 读写 Checkpointer。匿名兼容请求也可能在只读检查后跨过其他请求的归属提交。并发删除后，更新摘要和已启动流仍可继续触及该线程（`routes_v2.py:222–244、425–434`）。 | 原子认领线程，冲突更新必须限定所有者且会话未删除，失败时在进入 Graph 前返回明确错误。将 Checkpointer 键绑定到可信所有者和线程，明确删除与运行中的读写如何同步。 |
| P0-03 | **公开部署默认生成已知口令的活跃管理员。** `migrations.py:23–56、141–164、223` 在启动自动迁移中无条件补齐缺失的演示用户，含活跃管理员。另有 `security.py:78–90` 的空 JWT 密钥行为，按数据库连接串派生签名密钥。默认连接配置可预测时，签名密钥也可预测。只有日志提醒，常规启动没有强密钥门槛。 | 演示种子仅在显式启用的隔离环境创建。公开部署启动强制要求独立强随机 JWT 密钥与安全管理员初始化。既有演示管理员应停用或轮换凭证，轮换旧签名密钥并清理既有会话。 |
| P0-04 | **现有生产 Compose 无法从 V1 库完成自动升级。** `apps/agent/Dockerfile:8–16` 的构建上下文只有 Agent，`infra/docker-compose.prod.yml:69–89` 没有挂载迁移目录。容器内默认查找 `/app/infra/migrations`，缺目录时 `migrations.py:177–223` 静默跳过 SQL，随后仍尝试种子查询。V1 数据卷及当前首次初始化脚本缺少 V2 表，`api/app.py:121–140` 会因迁移失败终止启动。 | 将迁移文件纳入镜像或只读挂载，缺失必需版本时清晰报错。用未升级 V1 数据卷和空卷各验证启动、迁移重跑与健康检查。 |

表中 `api/*`、`migrations.py`、`security.py` 位于 `apps/agent/src/wms_agent/`。

## P1 · 建议立即修复

| 编号 | 影响与代码证据 | 修复验收标准 |
| --- | --- | --- |
| P1-01 | **令牌撤销和传输边界不完整。** `routes_v2.py:311–330、548–598` 的 Cookie 为 HttpOnly、SameSite=Lax、Path=/，缺 Secure，登出只清 Cookie，改密未撤销既有 JWT。停用可阻止下一次严格鉴权请求，已打开的 SSE 不复核，重新启用可使原未到期 JWT 生效（`auth.py:90–131`）。前端又将相同令牌写入 `localStorage`（`apps/web/lib/auth.ts:43–52`），仓库生产 Nginx 仅配置 HTTP 监听（`infra/nginx.conf:9–11`）。 | 公网全链路启用 HTTPS 和 Secure Cookie，收敛浏览器持久化凭证。引入可撤销会话或令牌版本，覆盖退出、改密、停用、重新启用和运行中审批的权限边界。 |
| P1-02 | **最后一个活跃管理员保护只覆盖串行请求。** `routes_v2.py:493–598` 禁止自停用或自降级，但目标状态和其他活跃管理员计数在更新事务之外。两个活跃管理员并发相互停用或降级时，均可使用过时计数通过校验，导致管理后台无人可用。 | 同一事务串行化管理员资格变更，锁内复核操作者角色及活跃管理员不变量，并只写请求显式提供的字段。 |
| P1-03 | **迁移串行可重跑，并发启动无互斥。** `infra/migrations/001_v2_auth_threads.sql:7–62` 使用 `IF NOT EXISTS`。执行器在独立事务读版本，再执行每个版本，最后才插入版本记录（`migrations.py:177–223`）。并发首次 DDL 可能互相竞争，版本记录的 `ON CONFLICT` 无法保护前面的 DDL 或后续版本的数据变更。种子有唯一键去重，但默认工作区修复也在迁移锁之外。 | 在初始化版本表前获取同库互斥锁，锁内重读版本并覆盖种子步骤。以两个独立进程启动同一空库验证，包含其中一进程中途失败后的恢复。 |
| P1-04 | **KB 文件边界只保护部分入口，生产写入也不可用。** `routes_v2.py:247–264、790–818` 的单层文件名白名单和规范化后父目录检查，能阻止常规 `..`、反斜杠、编码后的分隔符及现存指向目录外的符号链接直接通过 GET/PUT。列表在 `routes_v2.py:774–785` 跟随链接读取标题和元数据，重建在 `routes_v2.py:822–828` 与 `rag/ingest.py:117` 遍历 Markdown 并进入实际文件读取（`rag/chunker.py:90–92`）。存在本地目录可写或同步文件可引入链接时，目录外文件可能被列表读取或进入知识库。逐文件校验与打开间也有竞态。此外，生产 KB 路径为只读挂载（`infra/docker-compose.prod.yml:88–89`），正常 PUT 会写入失败。 | 对列表、读取、写入、重建共用文件安全策略，拒绝链接和 Windows 重解析点，处理检查到打开的竞态，限制文件大小。提供有明确写权限的持久卷，或在只读部署显式禁用编辑并返回明确状态。 |
| P1-05 | **历史审批卡无法在刷新后恢复。** `app.py:349–364` 返回 `awaiting_approval`、`interrupts`、`pending_action`，而 `apps/web/hooks/use-workbench.ts:114–149、181–193、381–414` 仅恢复文本、标题和工作区。列表会自动指定一个会话，但自动选中路径没调用历史加载。刷新后选中的历史会话可能先显示空白，挂起审批即使点开也没有按钮。 | 自动选中与点击使用同一历史加载流程，恢复并展示权威审批卡、消息与状态。刷新后由会话所有者批准或驳回，状态保持一致。 |
| P1-06 | **认证失效处理在 REST、SSE 与登录之间不一致。** REST 401 调用全局退出回调（`apps/web/lib/auth.ts:77–85`），SSE 401 只删存储令牌（`apps/web/lib/sse/client.ts:102–122`），React 中的用户和令牌状态仍可能留存。后端兼容入口可返回 403 或继续匿名处理。登录后 `/me` 失败时，`apps/web/components/providers/auth-provider.tsx:135–148` 仍用旧登录结果与模拟工作区进入首页。SSE 403/409 可读顶层消息，但把后端错误码替换成 HTTP 状态码。 | 统一 401 更新认证状态并跳转。403 保留有效账号并显示拒绝原因。409 保留审批业务错误码。Real 登录以 `/me` 成功为准，异步响应须绑定发起请求时的账号。 |
| P1-07 | **真实会话状态可能写入 Mock 的共享存储。** `apps/web/hooks/use-workbench.ts:204–238` 切换 Mock 时异步恢复模拟会话，同时在同轮模式变更的持久化 effect 里使用旧 `sessions` 与已为真的 `hydrated`，因此会将刚才的 Real 会话状态写入共享 localStorage，随后通常被模拟数据覆盖。工作台 Provider 在根布局（`apps/web/app/layout.tsx:29–37`），加载新作用域列表前也保留旧会话状态。 | 按模式、账号和工作区隔离状态。切换时先清理并中止旧请求，等待当前作用域完成加载后才允许显示和持久化，确保 Mock 存储从未收到真实会话。 |
| P1-08 | **工作区绑定与默认工作区并发语义不明确。** `app.py:386–398` 对已有线程随请求验证传入的工作区，冲突分支却保留原工作区（`routes_v2.py:195–208`），因此有效但不一致的工作区被静默忽略。工作区 ID 也未进入 Graph 配置（`app.py:428–452`）。当前是会话分类模型，所有登录用户均可列出工作区。后台创建、切换与删除缺少统一串行化及默认唯一索引（`routes_v2.py:618–731`、`001_v2_auth_threads.sql:28–36`）。 | 明确本阶段工作区只是分类，拒绝线程与工作区不一致的请求。默认切换和删除放在同一事务规则内并保护唯一默认工作区。后续引入私有工作区时再增加成员授权和执行上下文隔离。 |

## P2 · 可优化项

| 编号 | 影响与代码证据 | 修复验收标准 |
| --- | --- | --- |
| P2-01 | **设置字段基本有明确边界，返回 URL 与 UI 校验有余量。** `schemas.py:151–159` 限制温度 0–2、模型超时 5–300 秒、请求超时 10–600 秒，检索模式是三值枚举。`runtime_settings.py:18–26、39–55` 无专门的明文 Key 字段，只有 `api_key_configured`，但原样返回 `llm_base_url`，若部署把机密放在 URL 凭证、查询或路径中，值会随设置返回。页面两个超时的最小值都是 1，未设置最大值，编辑还会把小数转成整数（`apps/web/components/admin/settings-panel.tsx:132–157`）。 | 返回经过脱敏的服务地址，前端对齐后端上下限与数值精度。明确处理空白模型名和 422 字段错误。 |
| P2-02 | **跨机同步依赖检查和数据库探活不够可靠。** `scripts/sync-env.ps1:34–52、113–125` 的空键列表会被 PowerShell 枚举成 `$null`，文件存在却为空或全注释时，`$localKeys.Contains()` 会失败。依赖目录已存在时不核对 Web 锁文件（173–188）。固定探测 5435 的 TCP，未核对实际数据库配置或 PostgreSQL 查询就绪，且 Docker 启动命令退出码未直接判断（195–226）。 | 保留空键集合类型，按目标数据库配置探活，检查 Compose 状态并等待数据库可查询，按锁文件变更同步 Web 依赖。 |
| P2-03 | **口令哈希和登录入口还有资源防护余量。** `security.py:18–22、27–66` 使用 16 字节随机盐及常量时间比较，scrypt 参数为 N=16384、r=8、p=1。验密用存量哈希内的参数，未限制参数及摘要长度，且登录在 async 路由中同步验密。不存在的用户名会跳过 scrypt，耗时也可能不同（`routes_v2.py:287–309`）。本路由未见频率限制。 | 根据部署承载能力定标 scrypt 并兼容旧哈希，限定可接受的存量哈希格式，将验密放入受限工作线程，对登录施加频控并平衡不存在账号的验证耗时。 |
| P2-04 | **会话列表和乐观更新存在边界差异。** 前端默认含归档、请求 50 条，无后续翻页。后端默认排除归档，最多 200 条（`apps/web/lib/api.ts:48–67`、`app.py:285–312`）。重命名、置顶、归档、删除失败后未回滚（`use-workbench.ts:416–491`）。PATCH 基于事务外快照回填其他字段，并发更新可能相互覆盖，与删除冲突时可能因空结果断言返回 500（`routes_v2.py:357–405`）。 | 明确分页和归档语义，持久化失败时回滚或刷新，后端只更新显式字段并返回稳定的冲突状态。 |

## 会话隔离判定

| 接口 | 已归属且已完成登记的 A 会话 | 无元数据或 `user_id=NULL` | 软删除 |
| --- | --- | --- | --- |
| GET `/api/threads` | B 的登录列表按自身 ID 过滤。匿名列表排除已归属 ID | 登录列表不返回。匿名列表可能枚举历史 Checkpointer | 登录列表过滤。匿名列表仍可能列出无归属的已删除线程 |
| GET `/api/threads/{id}/state` | B、匿名 403 | 可查询历史消息和审批状态 | 本人或无归属记录 404。他人 403 |
| PATCH / DELETE `/api/threads/{id}` | B 403。匿名 401 | 缺记录 404。有记录无归属 403 | 本人 404。他人 403。并发边界见 P0-02、P2-04 |
| POST `/api/chat/stream` | B、匿名 403。并发首次创建另见 P0-02 | 可进入 Graph，无元数据时登录请求可登记已有历史 | 已提交删除后本人或无归属记录 404。他人 403 |
| POST `/api/chat/resume` | B、匿名 403 | 可进入审批核验，仍检查挂起状态、租户、订单 | 已提交删除后本人或无归属记录 404。他人 403 |

已归属记录按当前 DB 角色和状态鉴权，管理员也不会自动获得他人的会话访问权。JWT 使用 HS256 固定算法、HMAC 常量时间验签并检查 `exp`，角色以数据库为准。以上结论描述路由静态行为，竞态和历史数据问题见 P0。

## HTTP 与 SSE 契约核对

| 接口组 | 请求字段 → 响应字段 | 判定 |
| --- | --- | --- |
| `/api/auth/login`、`/logout`、`/me` | `username,password` → `access_token,token_type,user`。退出无 Body → `ok`。me 无 Body → `user,workspaces`。`UserOut` 含 `id,username,display_name,role,is_active,allowed_tenants,created_at` | 字段对齐。失效回调与 Real 的模拟回退见 P1-06 |
| `/api/workspaces` | 无 Query → `workspaces`，条目 `id,slug,name,description,is_default,created_at` | 字段对齐，均为已登录可读取 |
| `/api/threads` | Query 为 `workspace_id,include_archived,limit` → `threads,count`。条目为 `thread_id,workspace_id,title,is_pinned,is_archived,last_message_preview,created_at,updated_at` | Real 读取条目，忽略 `count`。两种认证分支的响应语义与安全边界不同 |
| `/api/threads/{id}/state`、PATCH、DELETE | 路径参数经编码。State 返回 `thread_id,exists,title,workspace_id,messages,next_nodes,awaiting_approval,interrupts,route_intent,wants_ticket_action,pending_action,execution_result,citations_count,usage`。PATCH 传 `title,is_pinned,is_archived` 的子集，返回线程元数据。DELETE 无 Body，返回 `ok,thread_id` | 状态类型未声明 `title/workspace_id` 的 null，工作台只恢复部分字段。PATCH/DELETE 请求字段匹配 |
| `/api/chat/stream` | JSON 为 `message,thread_id,workspace_id?`，评测可额外传 `mode/retrieval_mode`。有本地令牌时发 Bearer，`Accept: text/event-stream` | 请求字段与 SSE 入口匹配。工作区绑定及未认证分支见 P0、P1 |
| `/api/chat/resume` | `thread_id,decision,payload`，决策为 `approve/reject/edit`，有效载荷接受 `order_no,tenant_code,ticket_type,amount,reason,rule_citation`。前端携带 Bearer，不发送 `workspace_id`，依赖线程归属。冗余 `payload.approved_by` 被忽略，由服务端注入 | 字段基本对齐。历史审批恢复和状态码处理有缺口 |
| SSE 响应 | `node_status,tool_start,tool_end,citations,token,interrupt_approval,done,error` 由前端解析器识别。HTTP 异常有顶层 `message/code` 和 `detail`（`app.py:229–243`）。Pydantic 422 保留字段错误数组 | SSE 页面保留提示文案，丢失具体业务错误码和 422 字段级反馈 |
| `/api/admin/users` | GET → `users`。POST 为 `username,display_name,password,role,allowed_tenants?`。PATCH 为 `display_name,role,is_active,password,allowed_tenants` 的子集。两种写入均返回 `UserOut`，不返回密码或哈希 | 客户端字段对齐。账号操作并发保护见 P1-02 |
| `/api/admin/workspaces` | GET → `workspaces`。POST 为 `slug,name,description?,is_default?`。PATCH 为 `name,description,is_default` 的子集。写入返回 `WorkspaceOut`，DELETE 返回 `ok` | API 字段对齐，页面只提供重命名编辑，创建可设置默认 |
| `/api/admin/settings` | PATCH 可写 `llm_model,llm_temperature,llm_enable_thinking,default_retrieval_mode,llm_timeout_seconds,request_timeout_seconds`。GET/PATCH 响应额外提供 `llm_base_url,embedding_model,rerank_model,api_key_configured` | 字段对齐。输入 UI 和响应机密边界见 P2-01 |
| `/api/admin/kb/docs`、`/docs/{filename}`、`/reindex` | 列表返回 `docs`，成员为 `filename,title,size_bytes,updated_at,chunk_count`。单文件 GET 返回 `filename,content`。PUT 传 `content`，返回 `ok,filename,size_bytes`。重建返回 `ok,doc_count,chunk_count` | 请求及响应字段对齐。文件系统与部署边界见 P1-04 |

通过路由登记与依赖逐一核对，发现的 13 个 `/api/admin/**` 处理函数都依赖 `require_admin_user`。未登录、凭证失效或已停用返回 401，活跃的非管理员返回 403。后台前端路由守卫不影响服务端判定。

## 实测与放行条件

- **通过** · 纯函数和请求模型检查使用虚构数据，覆盖 scrypt 随机盐与正误口令、常规 JWT 签发验签、精确到期边界、无效 JWT 格式、设置超时范围和非法检索模式、对话工作区字段与金额解析。
- **通过** · 在 Web 目录运行 `tsc --noEmit --incremental false`，退出码 0。PowerShell 5.1 解析 `sync-env.ps1` 无错误，脚本有 UTF-8 BOM。
- **实测发现** · 单独加载 `Parse-EnvKeys` 函数，空键结果确实为 `$null`。
- **验证范围** · 现有 `test_v2_auth_admin.py` 直接运行迁移及数据库写入，并写入 KB 目录。本轮仅获准写审计文档，未执行该套集成测试、双进程迁移、完整同步脚本、浏览器或容器联调。安全结论来自代码审查，功能检查的通过结果仅覆盖上述实测范围。

**放行决定：先修复 P0-01 至 P0-04，收口 P1 的会话撤销、管理员保护、迁移互斥、KB 文件安全、前端会话边界和工作区绑定，再安排用户亲测。** 验收依次检查 A/B 分账号与停用、会话软删除及历史审批、管理员和 KB 操作、V1 数据卷升级与迁移重跑。通过后进入公开部署验收。
