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


ORDER_PAGE = """
    <template>
      <el-table-column>
        <template slot-scope="scope">
          <el-button @click.stop="submit(scope.row)">修改订单状态</el-button>
        </template>
        <el-button @click="reset">重置</el-button>
      </el-table-column>
    </template>
    <script>
    import API_ORDER from '@/api/order'
    export default {
      methods: {
        submit(row) { this.save(row) },
        save(row) { return API_ORDER.modifyOrderStatus(row) },
        reset() {}
      }
    }
    </script>
"""
ORDER_API = """
    export function modifyOrderStatus(params) {
      return API.POST('modifyOrderStatus', params)
    }
    export function dynamicRequest(path, params) {
      return API.POST('modifyOrderStatus/' + path, params)
    }
"""


def parse_frontend(repo, name, source):
    from wms_mcp.tools.code_graph.vue_js_parser import parse_vue_js_file

    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    write(repo, name, source)
    result = parse_vue_js_file(repo / name, name)
    assert result["ok"], result
    return result


def test_vue_nested_slot_click_and_method_lines(repo):
    result = parse_frontend(repo, "Order.vue", ORDER_PAGE)
    actions = {s["start_line"]: s for s in result["symbols"] if s["kind"] == "template_action"}
    assert set(actions) == {4, 6}
    assert "修改订单状态" in str(actions[4]["annotations"])
    page = "vue:Order.vue"
    calls = {(e["caller_fq"], e["callee_fq_hint"], e["line_no"]) for e in result["call_edges"]}
    assert (actions[4]["fq_name"], f"{page}#submit", 4) in calls
    assert (actions[6]["fq_name"], f"{page}#reset", 6) in calls
    assert (f"{page}#submit", f"{page}#save", 13) in calls
    assert (f"{page}#save", "js:src/api/order.js#modifyOrderStatus", 14) in calls


def test_js_http_only_static_url(repo):
    result = parse_frontend(repo, "order.js", ORDER_API)
    assert any(s["symbol_name"] == "dynamicRequest" for s in result["symbols"])
    assert [
        (e["caller_fq"], e["callee_fq_hint"]) for e in result["call_edges"]
        if e["edge_kind"] == "http_call" or e["callee_fq_hint"].startswith("http:")
    ] == [("js:order.js#modifyOrderStatus", "http:POST:/modifyOrderStatus")]


def test_nested_route_lazy_page(repo):
    result = parse_frontend(repo, "router/index.js", """
        const routes = [{
          path: '/orders',
          children: [
            { path: 'edit', component: () => import('@/views/Order.vue') }
          ]
        }]
        export default routes
    """)
    entry, = [s for s in result["symbols"]
              if s["kind"] == "route_entry" and s["symbol_name"] == "/orders/edit"]
    assert any(
        e["edge_kind"] == "route_to_page" and e["caller_fq"] == entry["fq_name"]
        and e["callee_fq_hint"] == "vue:src/views/Order.vue"
        for e in result["call_edges"]
    )


@pytest.fixture
def http_trace(repo, monkeypatch):
    backend = repo.parent / "backend"
    backend.mkdir()
    write(repo, "order.js", ORDER_API)
    write(backend, "OrderController.java", """
        @RestController
        class OrderController {
            @PostMapping("/modifyOrderStatus")
            void update() {}
            @GetMapping("/modifyOrderStatus")
            void read() {}
        }
    """)
    roots = {42: repo, 43: backend}
    monkeypatch.setattr(db, "fetch_all", AsyncMock(return_value=[{"id": rid} for rid in roots]))
    for rid, root in roots.items():
        db.fetch_one.return_value = {"id": rid, "root_path": str(root)}
        result = asyncio.run(graph.build_repo_code_graph(workspace_id=7, repo_id=rid, root_path=root))
        assert result["ok"], result

    def trace(symbol, direction, rid=None):
        if rid is not None:
            db.fetch_one.return_value = {"id": rid, "root_path": str(roots[rid])}
        answer = asyncio.run(graph.query_call_graph(
            workspace_id=7, repo_id=rid, symbol_name=symbol, direction=direction, max_depth=3,
        ))
        assert answer["ok"] and answer["graph_status"] == "ready", answer
        if rid is not None:
            assert all(edge["repo_id"] == rid for edge in answer["edges"])
        return set(answer["nodes"])

    return trace


ORDER_CLIENT = "js:order.js#modifyOrderStatus"


def test_http_bridge_forward_matches_method(http_trace):
    forward = http_trace(ORDER_CLIENT, "out")
    assert "OrderController.update" in forward
    assert "OrderController.read" not in forward


def test_http_bridge_reverse_matches_method(http_trace):
    assert ORDER_CLIENT not in http_trace("OrderController.read", "in")
    assert ORDER_CLIENT in http_trace("OrderController.update", "in")


def test_http_bridge_respects_repo_scope(http_trace):
    assert "OrderController.update" not in http_trace(ORDER_CLIENT, "out", 42)
    assert ORDER_CLIENT not in http_trace("OrderController.update", "in", 43)
    db.fetch_all.assert_not_awaited()


def test_low_js_ratio_preserves_previous_graph(repo, monkeypatch):
    write(repo, "Old.java", "class Old { void keep() {} }")
    pointer, version = build(repo)
    previous = pointer.read_bytes()
    for i in range(10):
        write(repo, f"api{i}.js", f"export function send{i}() {{}}")
    for i in range(9):
        write(repo, f"Order{i}.java", f"class Order{i} {{}}")
    parse = store._parse_single_file
    failed = {f"api{i}.js" for i in range(4)}

    def parse_with_failures(task):
        if task[1] in failed:
            return {"ok": False, "rel_path": task[1], "error": "模拟 JS 解析失败"}
        return parse(task)

    monkeypatch.setattr(store, "_parse_single_file", parse_with_failures)
    result = asyncio.run(graph.build_repo_code_graph(**IDS, root_path=repo))
    assert result["parsed_ratio"] == 0.8
    assert result["lang_stats"]["js"]["ratio"] == 0.6
    assert result["ok"] is False and result["preserved_previous"] is True
    assert pointer.read_bytes() == previous
    assert rows(version, "SELECT fq_name FROM symbols WHERE kind = 'method'") == [("Old.keep",)]


def test_query_template_action_by_chinese_label(repo):
    write(repo, "Order.vue", ORDER_PAGE)
    build(repo)
    result = asyncio.run(graph.query_symbol_from_graph(**IDS, symbol_name="修改订单状态"))
    assert result["ok"], result
    assert len(result["definitions"]) == 1, result
    action, = result["definitions"]
    assert action["kind"] == "template_action"
    assert (action["repo_id"], action["rel_path"], action["start_line"]) == (42, "Order.vue", 4)
