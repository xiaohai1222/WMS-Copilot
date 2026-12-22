"""Code Explorer MCP 工具与脱敏沙箱仓库单测。

纯内存/临时目录测试：通过 monkeypatch 替身替代真实 PostgreSQL 连接，零数据库污染。
"""

from __future__ import annotations

import asyncio
import hmac
import json
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from wms_mcp.config import settings
from wms_mcp.server import create_mcp_server
from wms_mcp.tools import code_explorer

REPO_ROOT = Path(__file__).resolve().parents[3]
DEMO_EXE_DIR = REPO_ROOT / "data" / "demo_sandbox_repos" / "wms-exe-demo"
DEMO_WMS_DIR = REPO_ROOT / "data" / "demo_sandbox_repos" / "wms-wms-demo"


def _make_repo(repo_id: int, name: str, root_path: Path, **overrides: Any) -> dict[str, Any]:
    base = {
        "id": repo_id,
        "workspace_id": 1,
        "name": name,
        "root_path": str(root_path),
        "language_stack": "auto",
        "ignore_patterns": [],
        "is_active": True,
        "last_indexed_at": None,
        "index_meta": {},
    }
    base.update(overrides)
    return base


class FakeDbHarness:
    """模拟 workspace_repos 表的最小异步数据库替身。"""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, repos: list[dict[str, Any]]) -> None:
        self.repos = repos
        self.updates: list[tuple[str, Any]] = []

        async def fetch_all(sql: str, params: Any = None, **_kwargs: Any) -> list[dict[str, Any]]:
            if "AND id = %s" in sql:
                ws_id, rid = params
                return [
                    dict(r)
                    for r in self.repos
                    if r["workspace_id"] == ws_id and r["id"] == rid and r["is_active"]
                ]
            ws_id = params[0]
            active = [
                dict(r)
                for r in self.repos
                if r["workspace_id"] == ws_id and r["is_active"]
            ]
            if "strpos" in sql:
                _, symbol, limit = params
                active.sort(key=lambda r: (symbol.lower() not in json.dumps(r["index_meta"]).lower(), r["id"]))
                return active[:limit]
            return active

        async def fetch_one(sql: str, params: Any = None, **_kwargs: Any) -> dict[str, Any] | None:
            ws_id, rid = params
            for r in self.repos:
                if r["workspace_id"] == ws_id and r["id"] == rid:
                    return dict(r)
            return None

        async def execute_returning(sql: str, params: Any = None, **_kwargs: Any) -> dict[str, Any] | None:
            self.updates.append((sql, params))
            meta_json, ws_id, rid = params
            for r in self.repos:
                if r["workspace_id"] == ws_id and r["id"] == rid:
                    r["index_meta"] = {**(r["index_meta"] or {}), **json.loads(meta_json)}
                    r["last_indexed_at"] = datetime(2026, 12, 11, 8, 0, 0, tzinfo=timezone.utc).isoformat()
                    return {
                        "id": r["id"],
                        "name": r["name"],
                        "index_meta": r["index_meta"],
                        "last_indexed_at": r["last_indexed_at"],
                    }
            return None

        monkeypatch.setattr(code_explorer.db, "fetch_all", fetch_all)
        monkeypatch.setattr(code_explorer.db, "fetch_one", fetch_one)
        monkeypatch.setattr(code_explorer.db, "execute_returning", execute_returning)


# ---------------------------------------------------------------- 1. 检索与过滤


@pytest.mark.asyncio
async def test_search_demo_sandbox_repos_python_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证无 rg 降级 Python 遍历能命中脱敏沙箱仓中的关键业务代码。"""
    repos = [
        _make_repo(1, "wms-exe-demo", DEMO_EXE_DIR),
        _make_repo(2, "wms-wms-demo", DEMO_WMS_DIR),
    ]
    FakeDbHarness(monkeypatch, repos)
    monkeypatch.setattr(code_explorer.shutil, "which", lambda _cmd: None)

    res_java = await code_explorer.search_code_symbol(1, "PACKAGING")
    assert res_java["ok"] is True
    assert res_java["engine"] == "python"
    assert any(
        m["repo_name"] == "wms-exe-demo" and m["rel_path"].endswith("BillingChargeService.java")
        for m in res_java["matches"]
    )

    res_py = await code_explorer.search_code_symbol(1, "MAX_BIN_CODES_LEN", repo_id=2)
    assert res_py["ok"] is True
    assert res_py["engine"] == "python"
    assert len(res_py["matches"]) >= 1
    assert res_py["matches"][0]["rel_path"] == "bin_snapshot_sync.py"


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["python", "git_grep"])
async def test_search_ignores_sensitive_binary_large_and_custom_patterns(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    engine: str,
) -> None:
    """检索必须跳过敏感文件、忽略目录/后缀、>4 MB 文件、二进制文件及自定义 ignore_patterns。"""
    repo_dir = tmp_path / "repo"
    (repo_dir / "src").mkdir(parents=True)
    (repo_dir / "node_modules" / "pkg").mkdir(parents=True)
    (repo_dir / "src" / "vendor").mkdir()
    (repo_dir / "generated").mkdir(parents=True)

    # 正常命中文件（含超长行测试 preview <= 180）
    long_code = "TOKEN_MARKER " + ("x" * 260)
    (repo_dir / "src" / "service.py").write_text(f"{long_code}\n", encoding="utf-8")

    # 敏感文件（均包含 TOKEN_MARKER）
    for rel in [
        ".env",
        ".env.production",
        "src/application-prod.yml",
        "src/application.yaml",
        "src/application.properties",
        "config/database.php",
        "certs/server.pem",
        "certs/app.key",
        "my_secret_cfg.txt",
        "credentials.json",
        "db_password.py",
    ]:
        p = repo_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("TOKEN_MARKER = 'should_not_leak'\n", encoding="utf-8")

    # 默认忽略目录与后缀
    (repo_dir / "node_modules" / "pkg" / "index.js").write_text("TOKEN_MARKER\n", encoding="utf-8")
    (repo_dir / "src" / "vendor" / "index.js").write_text("TOKEN_MARKER\n", encoding="utf-8")
    (repo_dir / "src" / "bundle.min.js").write_text("TOKEN_MARKER\n", encoding="utf-8")
    (repo_dir / "src" / "poetry.lock").write_text("TOKEN_MARKER\n", encoding="utf-8")

    # 自定义 ignore_patterns
    (repo_dir / "generated" / "schema.py").write_text("TOKEN_MARKER\n", encoding="utf-8")

    # >4 MB 文件
    (repo_dir / "src" / "huge.py").write_text("TOKEN_MARKER\n" + ("a" * (4 * 1024 * 1024)), encoding="utf-8")

    # 二进制文件
    (repo_dir / "src" / "blob.dat").write_bytes(b"TOKEN_MARKER\x00\x01\x02")

    FakeDbHarness(
        monkeypatch,
        [_make_repo(10, "filter-repo", repo_dir, ignore_patterns=["generated/**"])],
    )
    git_bin = shutil.which("git") if engine == "git_grep" else None
    if engine == "git_grep" and git_bin is None:
        pytest.skip("本机未安装 Git")
    monkeypatch.setattr(code_explorer.shutil, "which", lambda cmd: git_bin if cmd == "git" else None)

    res = await code_explorer.search_code_symbol(1, "token_marker", max_results=1)
    assert res["ok"] is True
    assert res["engine"] == engine
    assert res["truncated"] is False
    assert len(res["matches"]) == 1
    match = res["matches"][0]
    assert match["rel_path"] == "src/service.py"
    assert match["line_no"] == 1
    assert len(match["preview"]) <= 180


@pytest.mark.asyncio
async def test_search_and_slice_large_java(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "Service.java").write_bytes(b"x" * (600 * 1024) + b"\nclass LargeService {}\n")
    FakeDbHarness(monkeypatch, [_make_repo(1, "service", tmp_path)])
    monkeypatch.setattr(code_explorer.shutil, "which", lambda _: None)

    result = await code_explorer.search_code_symbol(1, "LargeService")
    assert result["matches"][0]["line_no"] == 2
    snippet = await code_explorer.read_code_slice(1, 1, "Service.java", 2, 2)
    assert snippet["ok"] and "class LargeService" in snippet["content"]


@pytest.mark.asyncio
async def test_search_repo_quota_and_refill(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repos = []
    for repo_id, count in [(1, 12), (2, 1)]:
        root = tmp_path / str(repo_id)
        root.mkdir()
        (root / "Service.java").write_text("QuotaHit\n" * count, encoding="utf-8")
        repos.append(_make_repo(repo_id, f"repo-{repo_id}", root))
    FakeDbHarness(monkeypatch, repos)
    monkeypatch.setattr(code_explorer.shutil, "which", lambda _: None)

    result = await code_explorer.search_code_symbol(1, "QuotaHit", max_results=5)
    assert [hit["repo_id"] for hit in result["matches"]] == [1, 1, 2, 1, 1]
    assert result["truncated"] and result["engine"] == "python"


@pytest.mark.asyncio
async def test_search_max_results_clamping_and_truncation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """验证 max_results 钳位 1..30 与超出上限时的 truncated=True。"""
    repo_dir = tmp_path / "many"
    repo_dir.mkdir()
    lines = "\n".join(f"FIND_ME line_{i}" for i in range(40))
    (repo_dir / "items.py").write_text(lines, encoding="utf-8")

    FakeDbHarness(monkeypatch, [_make_repo(1, "many", repo_dir)])
    monkeypatch.setattr(code_explorer.shutil, "which", lambda _cmd: None)

    res_low = await code_explorer.search_code_symbol(1, "FIND_ME", max_results=0)
    assert len(res_low["matches"]) == 1
    assert res_low["truncated"] is True

    res_high = await code_explorer.search_code_symbol(1, "FIND_ME", max_results=100)
    assert len(res_high["matches"]) == 30
    assert res_high["truncated"] is True


@pytest.mark.asyncio
async def test_search_rg_engine_and_timeout(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """验证存在 rg 时优先走 rg 引擎，并能二次过滤敏感路径及处理 5s 超时。"""
    repo_dir = tmp_path / "rg_repo"
    repo_dir.mkdir()
    (repo_dir / "src").mkdir()
    (repo_dir / "src" / "App.java").write_text('String status = "OK";', encoding="utf-8")

    FakeDbHarness(monkeypatch, [_make_repo(1, "rg-repo", repo_dir)])
    monkeypatch.setattr(code_explorer.shutil, "which", lambda _cmd: "C:/tools/rg.exe")

    def fake_run_ok(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        stdout = (
            "./src/App.java:12:    String status = \"OK\";\n"
            "./.env:1:SECRET=OK\n"
            "./config/application-prod.yml:3:key: OK\n"
        )
        return subprocess.CompletedProcess(args=["rg"], returncode=0, stdout=stdout, stderr="")

    monkeypatch.setattr(code_explorer.subprocess, "run", fake_run_ok)
    res = await code_explorer.search_code_symbol(1, "OK")
    assert res["ok"] is True
    assert res["engine"] == "rg"
    assert len(res["matches"]) == 1
    assert res["matches"][0]["rel_path"] == "src/App.java"

    def fake_run_timeout(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd="rg", timeout=5.0)

    monkeypatch.setattr(code_explorer.subprocess, "run", fake_run_timeout)
    res_timeout = await code_explorer.search_code_symbol(1, "OK")
    assert res_timeout["ok"] is True
    assert res_timeout["truncated"] is True
    assert res_timeout["matches"] == []


# ---------------------------------------------------------------- 2. 行切片与截断


@pytest.mark.asyncio
async def test_locate_java_definition_ranks_implementation_and_keeps_annotations(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    sources = {
        "Billing.java": "interface Billing {\n    void charge();\n}\n",
        "BillingService.java": (
            'class BillingService implements Billing {\n    @DS("demo")\n    @Transactional\n'
            "    public void charge() {\n        ledger.record();\n    }\n}\n"
        ),
        "Caller.java": (
            "class Caller {\n    Object run() {\n        billing.charge();\n"
            "        charge();\n        return charge();\n    }\n}\n"
        ),
        "BillingTest.java": "class BillingTest {\n    public void charge() {}\n}\n",
    }
    for name, source in sources.items():
        (tmp_path / name).write_text(source, encoding="utf-8")
    FakeDbHarness(monkeypatch, [_make_repo(1, "demo", tmp_path)])
    monkeypatch.setattr(code_explorer.shutil, "which", lambda _cmd: None)

    result = await code_explorer.locate_symbol_definition(1, "charge")
    assert result["ok"] and result["total_found"] == 3
    assert [item["rel_path"] for item in result["definitions"]] == [
        "BillingService.java", "Billing.java", "BillingTest.java",
    ]
    implementation = result["definitions"][0]
    assert implementation["kind"] == "method"
    assert implementation["definition_line"] == 4
    assert all(text in implementation["content"] for text in ("@DS", "@Transactional", "ledger.record()"))

    qualified = await code_explorer.locate_symbol_definition(1, " billingtest.charge ", max_definitions=0)
    assert qualified["symbol_name"] == "billingtest.charge"
    assert [item["rel_path"] for item in qualified["definitions"]] == ["BillingTest.java"]


@pytest.mark.asyncio
async def test_search_ignores_ide_metadata_and_build_artifacts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    for name in (
        ".metadata/cache.js", ".settings/config.js", "app.xxx.js", "chunk-orders.js",
        "orders.bundle.js", "orders.index", "orders.js.map", "app.js",
    ):
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("loadOrders()", encoding="utf-8")
    FakeDbHarness(monkeypatch, [_make_repo(1, "demo", tmp_path)])

    result = await code_explorer.search_code_symbol(1, "loadOrders")
    assert result["ok"]
    assert [hit["rel_path"] for hit in result["matches"]] == ["app.js"]


@pytest.mark.asyncio
async def test_locate_definition_after_many_calls(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    (tmp_path / "orders.py").write_text(
        "load_orders()\n" * 70 + "def load_orders():\n    pass\n", encoding="utf-8"
    )
    FakeDbHarness(monkeypatch, [_make_repo(1, "demo", tmp_path)])

    result = await code_explorer.locate_symbol_definition(1, "load_orders")
    assert result["ok"]
    assert [item["definition_line"] for item in result["definitions"]] == [71]


@pytest.mark.asyncio
async def test_locate_xml_and_python_definitions_with_continuation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    (tmp_path / "Mapper.xml").write_text(
        "<mapper>\n  <select resultType=\"int\" id='load_orders'>SELECT 1</select>\n</mapper>\n",
        encoding="utf-8",
    )
    (tmp_path / "orders.py").write_text(
        "async def load_orders():\n" + "    pass\n" * 30, encoding="utf-8"
    )
    FakeDbHarness(monkeypatch, [
        _make_repo(1, "demo", tmp_path),
        _make_repo(2, "inactive", tmp_path, is_active=False),
        _make_repo(3, "other", tmp_path, workspace_id=2),
    ])

    result = await code_explorer.locate_symbol_definition(1, "load_orders", repo_id=1, body_lines=5)
    assert result["ok"] and result["total_found"] == 2
    definitions = {item["kind"]: item for item in result["definitions"]}
    assert definitions["xml_sql"]["definition_line"] == 2
    assert definitions["xml_sql"]["total_lines"] == 3
    assert definitions["xml_sql"]["next_start_line"] is None
    assert definitions["function"]["has_more"]
    assert definitions["function"]["next_start_line"] == definitions["function"]["end_line"] + 1 == 21

    (tmp_path / "orders.py").write_text(
        "# " + "x" * 5000 + "\nasync def load_orders():\n" + "    # " + "x" * 5000 + "\n",
        encoding="utf-8",
    )
    oversized = await code_explorer.locate_symbol_definition(1, "load_orders")
    python = next(item for item in oversized["definitions"] if item["kind"] == "function")
    assert python["truncated"] and len(python["content"]) <= 4500
    assert "async def load_orders():" in python["content"]
    assert python["next_start_line"] == 3

    assert (await code_explorer.locate_symbol_definition(1, "  "))["error_code"] == "INVALID_SYMBOL"
    for unavailable_id in (2, 3):
        rejected = await code_explorer.locate_symbol_definition(1, "load_orders", repo_id=unavailable_id)
        assert rejected["error_code"] == "REPO_UNAVAILABLE"


@pytest.mark.asyncio
async def test_read_code_slice_normal_and_truncations(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """验证行号前缀输出、150 行钳位截断与 6000 字符截断。"""
    repo_dir = tmp_path / "slice_repo"
    repo_dir.mkdir()

    # 180 行短文本（测试 150 行截断）
    short_lines = "\n".join(f"line_content_{i}" for i in range(1, 181))
    (repo_dir / "long_lines.py").write_text(short_lines, encoding="utf-8")

    # 30 行每行 260 字符（测试 6000 字符截断）
    wide_lines = "\n".join(f"row_{i}_" + ("W" * 260) for i in range(1, 31))
    (repo_dir / "wide_lines.py").write_text(wide_lines, encoding="utf-8")

    FakeDbHarness(monkeypatch, [_make_repo(1, "slice-repo", repo_dir)])

    # 正常小切片
    ok_res = await code_explorer.read_code_slice(1, 1, "long_lines.py", 2, 4)
    assert ok_res["ok"] is True
    assert ok_res["start_line"] == 2
    assert ok_res["end_line"] == 4
    assert ok_res["total_lines"] == 180
    assert ok_res["truncated"] is False
    assert "2: line_content_2" in ok_res["content"]
    assert "4: line_content_4" in ok_res["content"]

    # 超过 150 行钳位
    cap_lines_res = await code_explorer.read_code_slice(1, 1, "long_lines.py", 1, 180)
    assert cap_lines_res["ok"] is True
    assert cap_lines_res["start_line"] == 1
    assert cap_lines_res["end_line"] == 150
    assert cap_lines_res["truncated"] is True

    # 超过 6000 字符截断
    cap_chars_res = await code_explorer.read_code_slice(1, 1, "wide_lines.py", 1, 30)
    assert cap_chars_res["ok"] is True
    assert cap_chars_res["truncated"] is True
    assert 4000 < len(cap_chars_res["content"]) <= 6000
    assert cap_chars_res["end_line"] < 30

    # 非法行号
    bad_range = await code_explorer.read_code_slice(1, 1, "long_lines.py", 0, 10)
    assert bad_range["ok"] is False
    assert bad_range["error_code"] == "INVALID_LINE_RANGE"


@pytest.mark.asyncio
async def test_read_code_slice_continuation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    (tmp_path / "sample.py").write_text("first\nsecond\nthird\n", encoding="utf-8")
    FakeDbHarness(monkeypatch, [_make_repo(1, "slice-repo", tmp_path)])

    first_slice = await code_explorer.read_code_slice(1, 1, "sample.py", 1, 2)
    assert first_slice["has_more"] is True
    assert first_slice["next_start_line"] == first_slice["end_line"] + 1 == 3

    final_slice = await code_explorer.read_code_slice(
        1, 1, "sample.py", first_slice["next_start_line"], 3
    )
    assert final_slice["end_line"] == final_slice["total_lines"] == 3
    assert final_slice["has_more"] is False
    assert final_slice["next_start_line"] is None


# ---------------------------------------------------------------- 3. 越权与敏感文件拦截


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_path",
    [
        "../outside.txt",
        "src/../../etc/passwd",
        "/etc/passwd",
        "\\Windows\\System32\\drivers\\etc\\hosts",
        "C:\\secret.txt",
        "src/app.py\x00.txt",
    ],
)
async def test_read_code_slice_blocks_sandbox_escape(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    bad_path: str,
) -> None:
    """拦截 ../ 越权、绝对路径、盘符与空字节注入。"""
    repo_dir = tmp_path / "sandbox"
    repo_dir.mkdir()
    (tmp_path / "outside.txt").write_text("secret", encoding="utf-8")

    FakeDbHarness(monkeypatch, [_make_repo(1, "sandbox", repo_dir)])

    res = await code_explorer.read_code_slice(1, 1, bad_path, 1, 10)
    assert res["ok"] is False
    assert res["error_code"] == "PATH_OUT_OF_SANDBOX"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sensitive_rel",
    [
        ".env",
        ".env.local",
        "config/application-prod.yml",
        "src/main/resources/application.yaml",
        "application.properties",
        "config/database.php",
        "certs/tls.pem",
        "certs/private.key",
        "my_secret.json",
        "credentials.yml",
        "admin_password.txt",
    ],
)
async def test_read_code_slice_blocks_sensitive_files(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    sensitive_rel: str,
) -> None:
    """严格拦截 .env / application-prod.yml / database.php 等敏感文件读取。"""
    repo_dir = tmp_path / "sensitive_repo"
    target = repo_dir / sensitive_rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("DB_PASSWORD=top_secret\n", encoding="utf-8")

    FakeDbHarness(monkeypatch, [_make_repo(1, "sensitive-repo", repo_dir)])

    res = await code_explorer.read_code_slice(1, 1, sensitive_rel, 1, 10)
    assert res["ok"] is False
    assert res["error_code"] == "SENSITIVE_FILE_BLOCKED"


# ---------------------------------------------------------------- 4. 索引扫描与回写


@pytest.mark.asyncio
async def test_index_workspace_repo_demo_and_limits(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """验证演示仓索引与索引条数上限。"""
    big_repo = tmp_path / "big_repo"
    big_repo.mkdir()
    ep_lines = "\n".join(f'@app.get("/api/v1/items/{i}")' for i in range(90))
    sql_lines = "\n".join(f'sql_{i} = "SELECT * FROM demo_table_{i}"' for i in range(90))
    (big_repo / "routes.py").write_text(ep_lines + "\n" + sql_lines + "\n", encoding="utf-8")

    repos = [
        _make_repo(1, "wms-exe-demo", DEMO_EXE_DIR, index_meta={"description": "演示仓"}),
        _make_repo(2, "wms-wms-demo", DEMO_WMS_DIR),
        _make_repo(3, "big-repo", big_repo),
        _make_repo(4, "missing-repo", tmp_path / "not_exists"),
    ]
    harness = FakeDbHarness(monkeypatch, repos)

    # 1. Java 演示仓
    res_exe = await code_explorer.index_workspace_repo(1, 1)
    assert res_exe["ok"] is True
    meta_exe = res_exe["index_meta"]
    assert meta_exe["total_files"] == 2
    assert meta_exe["language_distribution"]["java"] == 2
    assert any("/dispatch" in ep["signature"] for ep in meta_exe["entry_points"])
    assert {"billing_records", "orders", "packaging_specs", "warehouse_tasks"}.issubset(
        set(meta_exe["table_references"])
    )
    assert res_exe["last_indexed_at"] is not None
    assert len(harness.updates) == 1
    assert "COALESCE(index_meta, '{}'::jsonb) || %s::jsonb" in harness.updates[0][0]
    assert meta_exe["description"] == "演示仓"

    # 2. Python 演示仓（不应把 from __future__ / dataclasses 误识别为表名）
    res_wms = await code_explorer.index_workspace_repo(1, 2)
    assert res_wms["ok"] is True
    meta_wms = res_wms["index_meta"]
    assert meta_wms["language_distribution"]["python"] == 1
    assert "__future__" not in meta_wms["table_references"]
    assert {"warehouse_bins", "inventory_ledger", "inventory_snapshots"}.issubset(
        set(meta_wms["table_references"])
    )

    # 3. 索引条数上限
    res_big = await code_explorer.index_workspace_repo(1, 3)
    assert res_big["ok"] is True
    assert len(res_big["index_meta"]["entry_points"]) == 80
    assert len(res_big["index_meta"]["table_references"]) == 80
    assert len(res_big["index_meta"]["table_rw_summary"]["read"]) == 40
    assert res_big["index_meta"]["entry_counts_by_kind"]["http"] == 90

    # 4. 非本机有效目录拦截
    res_missing = await code_explorer.index_workspace_repo(1, 4)
    assert res_missing["ok"] is False
    assert res_missing["error_code"] == "INVALID_REPO_ROOT"


# ---------------------------------------------------------------- 5. MCP 注册与授权校验


@pytest.mark.asyncio
async def test_mcp_server_registers_code_explorer_tools_with_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 Code Explorer 工具注册及授权。"""
    server = create_mcp_server()
    tools = await server.list_tools()
    tool_names = {t.name for t in tools}
    assert {"search_code_symbol", "read_code_slice", "index_workspace_repo", "trace_cross_repo_flow"} <= tool_names

    repos = [_make_repo(1, "wms-exe-demo", DEMO_EXE_DIR)]
    FakeDbHarness(monkeypatch, repos)
    monkeypatch.setattr(code_explorer.shutil, "which", lambda _cmd: None)

    expected_token = settings.internal_auth_token.strip() or hmac.digest(
        settings.database_url.encode(), b"wms-datasource-mcp", "sha256"
    ).hex()

    bad_ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            request=SimpleNamespace(
                client=SimpleNamespace(host="127.0.0.1"),
                headers={"x-wms-datasource-token": "wrong-token"},
            )
        )
    )
    good_ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            request=SimpleNamespace(
                client=SimpleNamespace(host="127.0.0.1"),
                headers={"x-wms-datasource-token": expected_token},
            )
        )
    )

    # 访问底层 FastMCP tool manager 验证授权拦截与正常透传
    tool_map = {t.name: t for t in server._tool_manager.list_tools()}
    assert "locate_symbol_definition" in tool_names
    locate = tool_map["locate_symbol_definition"].fn
    with pytest.raises(PermissionError):
        await locate(workspace_id=1, symbol_name="BillingChargeService", ctx=bad_ctx)
    assert (await locate(workspace_id=0, symbol_name="BillingChargeService", ctx=good_ctx))["error_code"] == (
        "INVALID_WORKSPACE_ID"
    )
    located = await locate(workspace_id=1, symbol_name="BillingChargeService", ctx=good_ctx)
    assert located["definitions"][0]["kind"] == "class"
    with pytest.raises(PermissionError):
        await tool_map["search_code_symbol"].fn(
            workspace_id=1, query="PACKAGING", ctx=bad_ctx
        )

    ok_search = await tool_map["search_code_symbol"].fn(
        workspace_id=1, query="PACKAGING", ctx=good_ctx
    )
    assert ok_search["ok"] is True
    assert len(ok_search["matches"]) >= 1

    ok_slice = await tool_map["read_code_slice"].fn(
        workspace_id=1,
        repo_id=1,
        rel_path="src/BillingChargeService.java",
        start_line=1,
        end_line=20,
        ctx=good_ctx,
    )
    assert ok_slice["ok"] is True

    ok_index = await tool_map["index_workspace_repo"].fn(
        workspace_id=1,
        repo_id=1,
        ctx=good_ctx,
    )
    assert ok_index["ok"] is True

    trace = tool_map["trace_cross_repo_flow"].fn
    with pytest.raises(PermissionError):
        await trace(workspace_id=1, symbol="PACKAGING", ctx=bad_ctx)
    assert (await trace(workspace_id=1, symbol="PACKAGING", ctx=good_ctx))["total_hits"] > 0


def test_index_polyglot_entries_and_mapper_tables(tmp_path: Path) -> None:
    files = {
        "App.java": '@RequestMapping("/orders")\n@Table(name="order_base")\nSpringApplication.run(App.class);',
        "Worker.kt": '@Scheduled(fixedRate=1)\n@Async\n@XxlJob("sync")\n@OrderConsumer\n'
                     '@RabbitListener\n@KafkaListener\n@JmsListener\n@RocketMQMessageListener\n'
                     '@TableName(value = "order_kotlin")\nclass Worker : IDynamicTableName',
        "Order.vue": 'const route = {path: "/orders"};\nAPI.patch("/orders");',
        "client.ts": 'axios.get("/orders");\nhttp.post("/orders");\nrequest.delete("/orders");',
        "routes.go": 'router.get("/orders")',
        "routes.php": 'app.post("/orders")',
        "a.py": '\n'.join(f'@app.get("/orders/{i}")' for i in range(90)),
        "Order.xml": """
            <!-- <select>SELECT * FROM ignored_table</select> -->
            <select id="read">SELECT * FROM tb_task_order01
                <if test="join">JOIN tb_task_order02 ON 1=1</if>
                JOIN tb_task_order ON 1=1
            </select>
            <insert id="copy">INSERT INTO ${targetTable} SELECT * FROM source_table</insert>
            <update id="update">UPDATE tb_task_order03 SET state = 1</update>
            <delete id="remove">DELETE
                FROM ${prefix}_unused
            </delete>
            <sql id="fragment">SELECT * FROM ignored_fragment</sql>
        """,
    }
    for name, source in files.items():
        (tmp_path / name).write_text(source, encoding="utf-8")

    meta = code_explorer._scan_repo_index_sync(tmp_path, [])
    assert meta["language_distribution"]["vue"] == 1
    assert len(meta["entry_points"]) == 80
    assert {entry["kind"] for entry in meta["entry_points"]} == set(code_explorer.ENTRY_KINDS)
    assert meta["entry_counts_by_kind"] == {
        "http": 93, "scheduled": 2, "mq": 6, "bootstrap": 1,
        "frontend_route": 1, "frontend_api": 4,
    }
    assert meta["dynamic_table_providers"] == ["Worker.kt"]
    assert meta["table_references"][0] == "tb_task_order<N>"
    assert set(meta["table_references"]) == {
        "tb_task_order<N>", "tb_task_order", "${targetTable}", "source_table",
        "${prefix}_unused", "order_base", "order_kotlin",
    }
    assert meta["table_rw_summary"] == {
        "read": ["tb_task_order<N>", "tb_task_order", "source_table"],
        "write": ["${targetTable}", "tb_task_order<N>", "${prefix}_unused"],
    }


@pytest.mark.asyncio
async def test_trace_prioritizes_index_and_groups_safe_hits(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    preferred = tmp_path / "preferred"
    preferred.mkdir()
    files = {
        "Route.vue": 'const route = {path: "/orderTrace"};',
        "App.java": '@GetMapping("/orderTrace")\n@Scheduled(cron="orderTrace")',
        "Mapper.xml": '<select id="orderTrace">\nSELECT * FROM orderTrace\n</select>\n'
                      '<update id="write">UPDATE orderTrace SET state = 1</update>',
        "notes.txt": "orderTrace " + "x" * 160,
        ".env": "orderTrace",
        "ignored/local.txt": "orderTrace",
        "NODE_MODULES/local.js": "orderTrace",
    }
    for name, source in files.items():
        file = preferred / name
        file.parent.mkdir(exist_ok=True)
        file.write_text(source, encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("orderTrace", encoding="utf-8")
    try:
        (preferred / "link.txt").symlink_to(outside)
    except OSError:
        pass  # Symlink creation can require privileges on Windows.

    FakeDbHarness(monkeypatch, [
        _make_repo(1, "secondary", tmp_path),
        _make_repo(2, "preferred", preferred, index_meta={"description": "ORDERTRACE"}, ignore_patterns=["ignored"]),
        _make_repo(3, "inactive", preferred, is_active=False),
        _make_repo(4, "other-workspace", preferred, workspace_id=2),
    ])
    monkeypatch.setattr(code_explorer.shutil, "which", lambda _cmd: "rg")

    def timeout(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert kwargs["timeout"] == 5.0
        raise subprocess.TimeoutExpired(args[0], kwargs["timeout"])

    monkeypatch.setattr(code_explorer.subprocess, "run", timeout)
    result = await code_explorer.trace_cross_repo_flow(1, "orderTrace", max_repos=0)
    assert result["ok"] and result["truncated"]
    assert result["matched_repos_count"] == 1
    assert result["total_hits"] == 7
    assert all(result["flow_stages"].values())
    for hits in result["flow_stages"].values():
        assert all(hit["repo_id"] == 2 and len(hit["preview"]) <= 140 for hit in hits)
    assert {hit["line_no"] for hit in result["flow_stages"]["data_reads"]} == {1, 2}
    limited = await code_explorer.trace_cross_repo_flow(1, "orderTrace", 0, 0)
    assert limited["total_hits"] == 1 and limited["truncated"]
    assert not (await code_explorer.trace_cross_repo_flow(1, "  "))["ok"]

    def rg_success(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert kwargs["timeout"] == 5.0
        return subprocess.CompletedProcess(
            args, 0, '../outside.txt:1:orderTrace\n.env:1:orderTrace\n'
                     'Route.vue:1:const route = {path: "/orderTrace"};\n', "",
        )

    monkeypatch.setattr(code_explorer.subprocess, "run", rg_success)
    rg_result = await code_explorer.trace_cross_repo_flow(1, "orderTrace", 1)
    assert rg_result["total_hits"] == 1
    assert rg_result["flow_stages"]["frontend_entries"][0]["rel_path"] == "Route.vue"

    def git_after_rg_failure(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args[0] == "rg":
            return subprocess.CompletedProcess(args, 2, "", "")
        assert args[0] == "git"
        assert args[1:4] == ["-C", str(preferred.resolve()), "grep"]
        assert "--no-index" in args and ":(exclude,glob)**/node_modules/**" in args
        return subprocess.CompletedProcess(
            args, 0, ".env\x001\x00orderTrace\nRoute.vue\x001\x00orderTrace\n", "",
        )

    monkeypatch.setattr(code_explorer.shutil, "which", lambda cmd: cmd)
    monkeypatch.setattr(code_explorer.subprocess, "run", git_after_rg_failure)
    git_result = await code_explorer.trace_cross_repo_flow(1, "orderTrace", 1)
    assert git_result["total_hits"] == 1
    assert git_result["flow_stages"]["frontend_entries"][0]["rel_path"] == "Route.vue"


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["python", "git_grep"])
@pytest.mark.parametrize("keyword", ["库存不足", "点击刷新"])
async def test_search_i18n_priority_and_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    engine: str,
    keyword: str,
) -> None:
    """多语言包命中降权排末尾且最多保留 2 条，不挤掉业务源码且不误杀纯前端文案检索。"""
    from unittest.mock import AsyncMock
    monkeypatch.setattr(code_explorer.shutil, "which", lambda name: name if name == ("git" if engine == "git_grep" else engine) else None)
    monkeypatch.setattr(
        code_explorer,
        "_active_repos",
        AsyncMock(return_value=[{"id": 1, "name": "wms", "root_path": str(tmp_path), "ignore_patterns": []}]),
    )
    langs_dir = tmp_path / "src/i18n/langs"
    langs_dir.mkdir(parents=True)
    for idx in range(12):
        (langs_dir / f"lang{idx:02d}.js").write_text(
            'export default { error: "库存不足", refresh: "点击刷新" };\n',
            encoding="utf-8",
        )
    java = tmp_path / "src/main/java/StockService.java"
    java.parent.mkdir(parents=True)
    java.write_text('class StockService { String error = "库存不足"; }\n', encoding="utf-8")

    result = await code_explorer.search_code_symbol(1, keyword, max_results=5)
    assert result["ok"] is True
    assert result["engine"] == engine
    paths = [hit["rel_path"] for hit in result["matches"]]
    if keyword == "库存不足":
        assert paths[:1] == ["src/main/java/StockService.java"]
        paths = paths[1:]
    assert 1 <= len(paths) <= 2
    assert all(path.startswith("src/i18n/langs/") and path.endswith(".js") for path in paths)
