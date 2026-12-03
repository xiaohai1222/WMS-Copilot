"""Phase 2 企业级 Hybrid RAG + Rerank 引擎端到端集成测试与 A/B 召回对比。"""

from __future__ import annotations

import pytest

from wms_agent.config import settings
from wms_agent.db import db
from wms_agent.rag.chunker import (
    build_parent_child_chunks,
    parse_markdown_file,
    tokenize_for_bm25,
)
from wms_agent.rag.ingest import ingest_directory
from wms_agent.rag.retriever import HybridRetriever
from wms_agent.rag.store import get_chunk_detail


def test_chunker_offset_and_code_tokenization() -> None:
    """验证 6 篇规则文档的父子分块、精确字符偏移及中英混合业务编码分词。"""
    md_files = sorted(settings.kb_docs_dir.glob("*.md"))
    assert len(md_files) == 6, f"预期 6 篇知识库文档，实际 {len(md_files)} 篇"

    total_chunks = 0
    for path in md_files:
        doc = parse_markdown_file(path)
        chunks = build_parent_child_chunks(
            doc,
            child_max_chars=settings.rag_child_max_chars,
            child_overlap_chars=settings.rag_child_overlap_chars,
        )
        assert len(chunks) >= 3, f"文档 {doc.doc_key} 分块数量过少"
        for c in chunks:
            assert doc.raw_content[c.char_start : c.char_end] == c.child_content
            assert c.child_content in c.parent_content
            assert c.fts_tokens.strip()
        total_chunks += len(chunks)

    assert total_chunks >= 20

    # 验证业务编码不被切碎
    tokens = tokenize_for_bm25("订单使用 BOX-M 包材且 SKU-WH-9001 触发 BILLING_ADJUST 走 4PX 渠道")
    assert "box-m" in tokens
    assert "sku-wh-9001" in tokens
    assert "billing_adjust" in tokens
    assert "4px" in tokens


@pytest.mark.asyncio
async def test_ingest_idempotent_and_db_verification() -> None:
    """验证真实调用 text-embedding-v4(1024维) 幂等入库到 PostgreSQL kb_documents / kb_chunks。"""
    summary = await ingest_directory()
    assert summary.docs_processed == 6
    assert summary.chunks_written >= 30

    doc_count_row = await db.fetch_one("SELECT COUNT(*) AS cnt FROM kb_documents")
    chunk_count_row = await db.fetch_one(
        "SELECT COUNT(*) AS cnt FROM kb_chunks WHERE embedding IS NOT NULL"
    )
    assert doc_count_row is not None and int(doc_count_row["cnt"]) == 6
    assert chunk_count_row is not None and int(chunk_count_row["cnt"]) == summary.chunks_written


@pytest.mark.asyncio
async def test_hybrid_rerank_vs_vector_only_ab_comparison() -> None:
    """实测 5 组典型业务查询在 vector_only vs hybrid_rerank 下的召回质量与 Rerank 真实生效。"""
    test_cases = [
        {
            "query": "云途全球专线挂号标快连续几天无扫描可以赔付？单票最高赔付上限是多少？",
            "expected_doc": "01_logistics_claim_rules",
            "expected_keyword": "300.00",
        },
        {
            "query": "客户自带原厂彩盒标记 SELF_PACKAGED 的包材费例外条款是什么？BOX-M 包材多少钱？",
            "expected_doc": "02_billing_packaging_mes_sop",
            "expected_keyword": "SELF_PACKAGED",
        },
        {
            "query": "同一个订单包材费重复扣款同时 MES_PROCESS 贴标加工费漏扣，应该怎么发起调账工单？",
            "expected_doc": "02_billing_packaging_mes_sop",
            "expected_keyword": "BILLING_ADJUST",
        },
        {
            "query": "raw_bin_detail 字段出现 [TRUNCATED] 截断导致仓位快照偏差，怎么补数和核销？",
            "expected_doc": "04_inventory_snapshot_audit_sop",
            "expected_keyword": "INVENTORY_REPAIR",
        },
        {
            "query": "已完成超过6个月的订单热表查不到去哪里查？线上单笔工单风控金额上限是多少？",
            "expected_doc": "05_order_archive_and_refund_sop",
            "expected_keyword": "orders_archive",
        },
        {
            "query": "云仓的规则审单、面单压缩打印和异步称重扣费分别归后台哪个服务模块 wms-api wms-exe wms-run 负责？",
            "expected_doc": "06_wms_workflow_and_code_troubleshooting",
            "expected_keyword": "wms-exe",
        },
    ]

    local_retriever = HybridRetriever()
    comparison_lines: list[str] = []

    for idx, case in enumerate(test_cases, start=1):
        vec_hits = await local_retriever.search(
            query=case["query"], mode="vector_only", top_n=3
        )
        hyb_hits = await local_retriever.search(
            query=case["query"], mode="hybrid_rerank", top_n=3
        )

        assert len(vec_hits) >= 1
        assert len(hyb_hits) >= 1

        # 确认真实调用了 qwen3.7-text-rerank（未发生静默降级）
        assert hyb_hits[0].rerank_applied is True
        assert hyb_hits[0].rerank_score is not None

        # Top-3 必须精准命中目标文档与核心条款关键词
        top3_docs = [h.doc_key for h in hyb_hits]
        top3_parent_text = "\n".join(h.parent_content for h in hyb_hits)
        assert case["expected_doc"] in top3_docs, (
            f"Query#{idx} 未命中目标文档 {case['expected_doc']}，实际: {top3_docs}"
        )
        assert case["expected_keyword"] in top3_parent_text, (
            f"Query#{idx} Top-3 父上下文未包含关键词 {case['expected_keyword']}"
        )

        # 验证第一条命中结果的原文高亮溯源接口完全精确
        detail = await get_chunk_detail(hyb_hits[0].chunk_uid)
        assert detail is not None
        assert detail["highlight_verified"] is True

        comparison_lines.append(
            f"[Q{idx}] {case['query']}\n"
            f"  - vector_only   Top1: {vec_hits[0].chunk_uid} ({vec_hits[0].section_title}) vec={vec_hits[0].vector_score}\n"
            f"  - hybrid_rerank Top1: {hyb_hits[0].chunk_uid} ({hyb_hits[0].section_title}) "
            f"rrf={hyb_hits[0].rrf_score} rerank={hyb_hits[0].rerank_score}"
        )

    print("\n===== A/B 召回对比结果 =====\n" + "\n".join(comparison_lines))
