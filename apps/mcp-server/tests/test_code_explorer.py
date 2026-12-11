"""Code Explorer MCP 工具与脱敏沙箱仓库单测。

纯内存/临时目录测试：通过 monkeypatch 替身替代真实 PostgreSQL 连接，零数据库污染。
"""

from __future__ import annotations

import asyncio
import hmac
import json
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
            return [
                dict(r)
                for r in self.repos
                if r["workspace_id"] == ws_id and r["is_active"]
            ]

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
                    r["index_meta"] = json.loads(meta_json)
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
async def test_search_ignores_sensitive_binary_large_and_custom_patterns(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """检索必须跳过敏感文件、忽略目录/后缀、>512KB 文件、二进制文件及自定义 ignore_patterns。"""
    repo_dir = tmp_path / "repo"
    (repo_dir / "src").mkdir(parents=True)
    (repo_dir / "node_modules" / "pkg").mkdir(parents=True)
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
    (repo_dir / "src" / "bundle.min.js").write_text("TOKEN_MARKER\n", encoding="utf-8")
    (repo_dir / "src" / "poetry.lock").write_text("TOKEN_MARKER\n", encoding="utf-8")

    # 自定义 ignore_patterns
    (repo_dir / "generated" / "schema.py").write_text("TOKEN_MARKER\n", encoding="utf-8")

    # >512KB 文件
    (repo_dir / "src" / "huge.py").write_text("TOKEN_MARKER\n" + ("a" * (520 * 1024)), encoding="utf-8")

    # 二进制文件
    (repo_dir / "src" / "blob.dat").write_bytes(b"TOKEN_MARKER\x00\x01\x02")

    FakeDbHarness(
        monkeypatch,
        [_make_repo(10, "filter-repo", repo_dir, ignore_patterns=["generated/**"])],
    )
    monkeypatch.setattr(code_explorer.shutil, "which", lambda _cmd: None)

    res = await code_explorer.search_code_symbol(1, "TOKEN_MARKER", max_results=99)
    assert res["ok"] is True
    assert len(res["matches"]) == 1
    match = res["matches"][0]
    assert match["rel_path"] == "src/service.py"
    assert len(match["preview"]) <= 180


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
async def test_read_code_slice_normal_and_truncations(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """验证行号前缀输出、80 行钳位截断与 4000 字符截断。"""
    repo_dir = tmp_path / "slice_repo"
    repo_dir.mkdir()

    # 120 行短文本（测试 80 行截断）
    short_lines = "\n".join(f"line_content_{i}" for i in range(1, 121))
    (repo_dir / "long_lines.py").write_text(short_lines, encoding="utf-8")

    # 30 行每行 260 字符（测试 4000 字符截断）
    wide_lines = "\n".join(f"row_{i}_" + ("W" * 260) for i in range(1, 31))
    (repo_dir / "wide_lines.py").write_text(wide_lines, encoding="utf-8")

    FakeDbHarness(monkeypatch, [_make_repo(1, "slice-repo", repo_dir)])

    # 正常小切片
    ok_res = await code_explorer.read_code_slice(1, 1, "long_lines.py", 2, 4)
    assert ok_res["ok"] is True
    assert ok_res["start_line"] == 2
    assert ok_res["end_line"] == 4
    assert ok_res["total_lines"] == 120
    assert ok_res["truncated"] is False
    assert "2: line_content_2" in ok_res["content"]
    assert "4: line_content_4" in ok_res["content"]

    # 超过 80 行钳位
    cap_lines_res = await code_explorer.read_code_slice(1, 1, "long_lines.py", 1, 120)
    assert cap_lines_res["ok"] is True
    assert cap_lines_res["start_line"] == 1
    assert cap_lines_res["end_line"] == 80
    assert cap_lines_res["truncated"] is True

    # 超过 4000 字符截断
    cap_chars_res = await code_explorer.read_code_slice(1, 1, "wide_lines.py", 1, 30)
    assert cap_chars_res["ok"] is True
    assert cap_chars_res["truncated"] is True
    assert len(cap_chars_res["content"]) <= 4000
    assert cap_chars_res["end_line"] < 30

    # 非法行号
    bad_range = await code_explorer.read_code_slice(1, 1, "long_lines.py", 0, 10)
    assert bad_range["ok"] is False
    assert bad_range["error_code"] == "INVALID_LINE_RANGE"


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
    """验证索引扫描统计文件数、语言分布、接口入口、表引用及数据库回写，并限制上限 40 条。"""
    big_repo = tmp_path / "big_repo"
    big_repo.mkdir()
    ep_lines = "\n".join(f'@app.get("/api/v1/items/{i}")' for i in range(55))
    sql_lines = "\n".join(f'sql_{i} = "SELECT * FROM demo_table_{i}"' for i in range(55))
    (big_repo / "routes.py").write_text(ep_lines + "\n" + sql_lines + "\n", encoding="utf-8")

    repos = [
        _make_repo(1, "wms-exe-demo", DEMO_EXE_DIR),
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

    # 2. Python 演示仓（不应把 from __future__ / dataclasses 误识别为表名）
    res_wms = await code_explorer.index_workspace_repo(1, 2)
    assert res_wms["ok"] is True
    meta_wms = res_wms["index_meta"]
    assert meta_wms["language_distribution"]["python"] == 1
    assert "__future__" not in meta_wms["table_references"]
    assert {"warehouse_bins", "inventory_ledger", "inventory_snapshots"}.issubset(
        set(meta_wms["table_references"])
    )

    # 3. 上限 40 条截断
    res_big = await code_explorer.index_workspace_repo(1, 3)
    assert res_big["ok"] is True
    assert len(res_big["index_meta"]["entry_points"]) == 40
    assert len(res_big["index_meta"]["table_references"]) == 40

    # 4. 非本机有效目录拦截
    res_missing = await code_explorer.index_workspace_repo(1, 4)
    assert res_missing["ok"] is False
    assert res_missing["error_code"] == "INVALID_REPO_ROOT"


# ---------------------------------------------------------------- 5. MCP 注册与授权校验


@pytest.mark.asyncio
async def test_mcp_server_registers_code_explorer_tools_with_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 3 个 Code Explorer 工具已在 FastMCP 注册并强制经过 authorize_datasource_call。"""
    server = create_mcp_server()
    tools = await server.list_tools()
    tool_names = {t.name for t in tools}
    assert {"search_code_symbol", "read_code_slice", "index_workspace_repo"}.issubset(tool_names)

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
