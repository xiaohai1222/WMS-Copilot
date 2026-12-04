# WMS-Copilot 评测

黄金集保存在 `data/eval_dataset.jsonl`。40 题包括六个种子场景各 4 题、规则题 8 道、组合查询 4 道和防幻觉边界 4 道。每题记录参考答案、证据定位、预期只读工具和参数、禁止的工具或业务断言。规则题以 `data/kb_docs/` 的脱敏条款为准。种子问题以固定快照为准，例如物流停滞 8 天及库存 710 件差额，不随运行日期推算。没有可引用的统一仓储费率时，参考答案要求说明证据缺口。

## 离线验证

使用 Python 3.11 或 3.12。从仓库根目录运行以下命令。第一条只需要 Python 标准库，第二条需要 `httpx`。

```powershell
python -B evals/run_eval.py
python -B -m unittest discover -s evals -p "test_*.py" -v
```

## 联机运行

在独立虚构数据环境运行，建议在网关侧禁用写工具。客户端会在审批或禁止的工具事件出现时关闭流，发现写工具调用会立即结束整轮并保留已采集结果。客户端关闭流的时点无法阻止网关已经执行的动作。运行器从不调用审批恢复接口。

在仓库根目录用 Agent 虚拟环境运行全量 A/B。脚本从根目录 `.env` 读取评分配置，先探测本地网关和 Judge，再使用相同题集按顺序跑两组。虚拟环境未安装 Ragas 时使用 Judge。

```powershell
& .\apps\agent\.venv\Scripts\python.exe -B .\evals\run_ab.py
```

两组分别发送 `{"message":"题目","mode":"vector_only"}` 和 `{"message":"题目","mode":"hybrid_rerank"}` 到 `POST http://127.0.0.1:8100/api/chat/stream`。每题使用独立会话。本文的 A/B 仅切换检索模式。原始报告和摘要输出到 `evals/reports/`，Markdown 表格输出到 `docs/review_eval_ab.md`。重跑前请归档现有两份原始报告。

使用 `--scorers judge` 固定只跑 Judge，或在安装 `evals/requirements.txt` 的独立评测环境中使用 `--scorers judge ragas`。Judge 要求服务支持 JSON 对象响应。Answer Relevancy 使用 `.env` 的 `EMBEDDING_MODEL`，并可使用独立的 `EMBEDDING_BASE_URL` 和 `EMBEDDING_API_KEY`。直接使用 `run_eval.py` 时，设置对应的 `WMS_EVAL_*` 环境变量。评分服务会接收虚构题目、回答、评分参考或运行时证据。

已有两份原始报告时可单独生成摘要。

```powershell
python -B evals/compare_ab.py evals/reports/ab_vector_only.json evals/reports/ab_hybrid_rerank.json --json evals/reports/ab_summary.json --markdown docs/review_eval_ab.md
```

## 指标口径

- **Tool Call Accuracy** 计算预期工具及其关键参数的命中比例，只接受有有效结束事件的调用。业务查无记录可以是成功查询，工具报错或只有开始事件不会命中。规则题预期不调用业务工具。允许诊断题调用额外只读工具，调用轨迹会保留在报告中。
- **Faithfulness** 使用网关实际返回的引用片段和已完成工具的结果摘要。**Context Recall** 用于规则题，以参考答案为归因目标，网关未返回引用时该项记 0。SSE 引用省略的文档无法纳入评分。**Answer Relevancy** 需配置评分使用的向量模型。[Ragas 0.2.14 指标参考](https://docs.ragas.io/en/v0.2.14/references/metrics/)
- **Judge** 按事实、答案完整性、禁止断言和证据边界输出 0、0.5 或 1，并保留评分理由。40 题均以只读结论为期望，出现审批或写工具调用标为失败。
- 报告保留每题状态、引用、工具、Trace ID、可用的 Token 用量及评分错误。均值带有效样本数，缺失指标不补零。P95 只统计收到有效 `done` 的问答耗时。命令退出码为 1 表示有执行、审批、写入边界或评分服务错误，退出码为 2 表示参数、依赖或数据校验失败。退出码 0 仅表示评测流程完成，模型得分须查看报告。
