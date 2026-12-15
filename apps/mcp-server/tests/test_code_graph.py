"""代码图谱集成测试，仅使用临时仓库、临时 SQLite 和模拟的工作区查询。"""

import asyncio
import sqlite3
from contextlib import closing
from textwrap import dedent
from unittest.mock import AsyncMock

import pytest

from wms_mcp.config import settings
from wms_mcp.db import db
from wms_mcp.tools import code_graph as graph
from wms_mcp.tools.code_graph import store

IDS = dict(workspace_id=7, repo_id=42)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.setattr(settings, "code_graph_dir", str(tmp_path / "graphs"))
    monkeypatch.setattr(db, "fetch_one", AsyncMock(return_value={"id": 42, "root_path": str(root)}))
    return root


def write(root, name, source):
    (root / name).write_text(dedent(source).strip() + "\n", encoding="utf-8")


def build(repo):
    result = asyncio.run(graph.build_repo_code_graph(**IDS, root_path=str(repo)))
    assert result["ok"], result
    directory = settings.get_code_graph_dir()
    pointer, = directory.rglob("*.current")
    version, = directory.rglob("*.v*.sqlite")
    assert pointer.read_text(encoding="utf-8").strip() == version.name
    return pointer, version


def rows(version, sql):
    with closing(sqlite3.connect(version.as_uri() + "?mode=ro", uri=True)) as conn:
        return conn.execute(sql).fetchall()


def test_java_symbols_and_dispatch(repo):
    write(repo, "OrderService.java", """
        package demo;
        interface OrderService {
            void save();
        }
    """)
    write(repo, "OrderServiceImpl.java", """
        package demo;
        class OrderServiceImpl implements OrderService {
            public void save() {}
        }
    """)
    write(repo, "Controller.java", """
        package demo;
        class Controller {
            OrderService service;
            @PostMapping("/orders")
            void submit() {
                service.save();
            }
        }
    """)
    write(repo, "Timer.java", """
        package demo;
        class Timer {
            OrderService service;
            @Scheduled(fixedDelay = 1000)
            void tick() { service.save(); }
        }
    """)
    _, version = build(repo)
    symbols = {name: (kind, start, end, annotations)
               for name, kind, start, end, annotations in rows(
                   version, "SELECT fq_name, kind, start_line, end_line, annotations FROM symbols"
               )}
    assert symbols["demo.OrderService"][:3] == ("interface", 2, 4)
    assert symbols["demo.OrderService.save"][1:3] == (3, 3)
    assert symbols["demo.OrderServiceImpl.save"][1:3] == (3, 3)
    for name, kind, end, annotation in [
        ("demo.Controller.submit", "http_endpoint", 7, "@PostMapping"),
        ("demo.Timer.tick", "scheduled_task", 5, "@Scheduled"),
    ]:
        assert symbols[name][:3] == (kind, 4, end)
        assert annotation in symbols[name][3]

    edges = rows(version, "SELECT caller_fq, callee_fq_hint, line_no, confidence FROM call_edges")
    for caller, line in [("demo.Controller.submit", 6), ("demo.Timer.tick", 5)]:
        assert (caller, "OrderService.save", line, "exact") in edges
        assert (caller, "demo.OrderServiceImpl.save", line, "interface_impl") in edges


def test_mybatis_include_cte_and_table_lines(repo):
    write(repo, "OrderMapper.xml", """
        <mapper namespace="demo.OrderMapper">
          <sql id="cols">id FROM tb_item</sql>
          <insert id="save">
            /* FROM China JOIN Hong */
            WITH cte AS (
              SELECT <include refid="cols"/>
              WHERE country IN ('China', 'Hong') AND state = 'succeeded'
            )
            INSERT INTO tb_task_order0 (id) SELECT id FROM cte
          </insert>
        </mapper>
    """)
    _, version = build(repo)
    assert rows(version, """
        SELECT logical_table, rw_mode, line_no FROM table_refs ORDER BY logical_table
    """) == [("tb_item", "read", 3), ("tb_task_order", "write", 3)]


def test_failed_rebuild_preserves_current(repo, monkeypatch):
    write(repo, "Old.java", "class Old { void keep() {} }")
    pointer, version = build(repo)
    previous = pointer.read_bytes()
    write(repo, "Old.java", "class Old { void changed() {} }")
    monkeypatch.setattr(store, "parse_java_file", lambda *args, **kwargs: {
        "ok": False, "rel_path": "Old.java", "error": "模拟解析失败",
    })
    result = asyncio.run(graph.build_repo_code_graph(**IDS, root_path=repo))
    assert result["ok"] is False and result["preserved_previous"] is True
    assert result["parsed_ratio"] == 0
    assert pointer.read_bytes() == previous
    assert rows(version, "PRAGMA quick_check") == [("ok",)]
    assert rows(version, "SELECT fq_name FROM symbols WHERE kind = 'method'") == [("Old.keep",)]
    assert "Old.keep" in asyncio.run(
        graph.query_call_graph(**IDS, symbol_name="keep")
    )["nodes"]


def test_reverse_lineage_and_cycle_limits(repo):
    write(repo, "Controller.java", """
        class Controller {
            ServiceA a;
            @PostMapping("/orders")
            void submit() { a.prepare(); }
        }
    """)
    write(repo, "ServiceA.java", """
        class ServiceA {
            ServiceB b;
            void prepare() { b.persist(); }
        }
    """)
    write(repo, "ServiceB.java", """
        class ServiceB {
            ServiceA a;
            Mapper mapper;
            boolean retry;
            void persist() {
                if (retry) a.prepare();
                mapper.save();
            }
        }
    """)
    write(repo, "Mapper.java", "interface Mapper { void save(); }")
    write(repo, "Mapper.xml", """
        <mapper namespace="Mapper">
          <insert id="save">INSERT INTO tb_task_order (id) VALUES (1)</insert>
        </mapper>
    """)
    build(repo)
    result = asyncio.run(graph.trace_table_code_lineage(
        **IDS, table_name="tb_task_order", rw_mode="write", max_depth=4,
    ))
    chain = ["Controller.submit", "ServiceA.prepare", "ServiceB.persist", "Mapper.save"]
    assert result["ok"] and result["paths"] == [chain]

    def nodes(depth, limit):
        answer = asyncio.run(graph.query_call_graph(
            **IDS, symbol_name="ServiceA.prepare", direction="both",
            max_depth=depth, max_nodes=limit,
        ))
        assert answer["ok"]
        found = answer["nodes"]
        assert len(found) == len(set(found)) <= limit
        return set(found)

    assert nodes(1, 10) == set(chain[:3])
    assert nodes(4, 10) == set(chain)
    assert len(nodes(4, 2)) == 2


def test_workspace_access_and_missing_graph(repo):
    queries = [
        (graph.trace_table_code_lineage, {"table_name": "tb_task_order"}, "paths"),
        (graph.query_call_graph, {"symbol_name": "save"}, "nodes"),
    ]
    db.fetch_one.return_value = None
    denied = asyncio.run(graph.build_repo_code_graph(**IDS))
    assert denied["ok"] is False and denied["error_code"] == "REPO_UNAVAILABLE"
    for query, kwargs, _ in queries:
        denied = asyncio.run(query(**IDS, **kwargs))
        assert denied["ok"] is False and denied["error_code"] == "REPO_UNAVAILABLE"
    assert db.fetch_one.await_count == 3
    for call in db.fetch_one.await_args_list:
        assert call.args[1] == (7, 42)

    db.fetch_one.return_value = {"id": 42, "root_path": str(repo)}
    for query, kwargs, key in queries:
        result = asyncio.run(query(**IDS, **kwargs))
        assert result["ok"] is True and result["graph_status"] == "not_built"
        assert result[key] == []
