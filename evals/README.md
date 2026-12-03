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

使用独立虚拟环境安装依赖。网关尚未就绪时可以先运行上面的离线检查。

```powershell
python -m pip install -r evals/requirements.txt
python evals/run_eval.py --live --case WMS-001 --output 'D:\agent\ChatGpt\wms-eval-smoke.json'
```

默认请求 `POST http://127.0.0.1:8100/api/chat/stream`，使用 `{"message":"题目"}`。架构给出 SSE 响应契约，请求字段仍需联调确认，可用 `--question-field` 修改。运行按题单独请求，不传入上题的会话状态。配置了 `--mode-field` 时，才把 `--mode` 的值写入请求。否则 `--mode` 仅作为报告标签，A/B 组需在各自的网关实例上配置检索模式和提示词。报告要求写入新文件，避免覆盖先前结果。

启用 `--scorers judge ragas` 前，设置 `WMS_EVAL_API_KEY`、`WMS_EVAL_MODEL`，兼容服务可另设 `WMS_EVAL_BASE_URL`。Judge 要求服务支持 JSON 对象响应。可用 `WMS_EVAL_EMBEDDING_MODEL` 和可选的 `WMS_EVAL_EMBEDDING_BASE_URL` 启用 Answer Relevancy。模型服务会接收虚构题目、回答、评分参考或运行时证据，凭证通过环境变量提供。

```powershell
python evals/run_eval.py --live --mode vector_only --scorers judge ragas --output 'D:\agent\ChatGpt\wms-vector-only.json'
python evals/run_eval.py --live --mode hybrid_rerank --scorers judge ragas --output 'D:\agent\ChatGpt\wms-hybrid-rerank.json'
```

## 指标口径

- **Tool Call Accuracy** 计算预期工具及其关键参数的命中比例，只接受有有效结束事件的调用。业务查无记录可以是成功查询，工具报错或只有开始事件不会命中。规则题预期不调用业务工具。允许诊断题调用额外只读工具，调用轨迹会保留在报告中。
- **Faithfulness** 使用网关实际返回的引用片段和已完成工具的结果摘要。**Context Recall** 用于规则题，以参考答案为归因目标，网关未返回引用时该项记 0。SSE 引用省略的文档无法纳入评分。**Answer Relevancy** 需配置评分使用的向量模型。[Ragas 0.2.14 指标参考](https://docs.ragas.io/en/v0.2.14/references/metrics/)
- **Judge** 按事实、答案完整性、禁止断言和证据边界输出 0、0.5 或 1，并保留评分理由。40 题均以只读结论为期望，出现审批或写工具调用标为失败。
- 报告保留每题状态、引用、工具、Trace ID、可用的 Token 用量及评分错误。均值带有效样本数，缺失指标不补零。P95 只统计收到有效 `done` 的问答耗时。命令退出码为 1 表示有执行、审批、写入边界或评分服务错误，退出码为 2 表示参数、依赖或数据校验失败。退出码 0 仅表示评测流程完成，模型得分须查看报告。
