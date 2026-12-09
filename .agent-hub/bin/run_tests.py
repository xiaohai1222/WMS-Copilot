#!/usr/bin/env python3
"""并发运行 Agent Hub 单测，支持按文件或 Git 工作区改动选测。"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

BIN_DIR = Path(__file__).resolve().parent
REPO_ROOT = BIN_DIR.parent.parent
RAN_RE = re.compile(r"^Ran\s+(\d+)\s+tests?\s+in\s+([0-9.]+)s\s*$", re.MULTILINE)
WORKTREE_SHARDS = 3
INDEX_HTML = ".agent-hub/ui/index.html"
CHANGED_SUITES = {
    # hub.py 和 ui_server.py 同时涉及调度、锁或 Worktree，保留全量验证。
    ".agent-hub/bin/test_progress_monitor.py": "test_progress_monitor.py",
    ".agent-hub/bin/agy_hook.py": "test_agy_hook.py",
    ".agent-hub/bin/test_agy_hook.py": "test_agy_hook.py",
    ".agents/hooks.json": "test_agy_hook.py",
    ".agent-hub/bin/test_failover.py": "test_failover.py",
    ".agent-hub/bin/test_usage_stats.py": "test_usage_stats.py",
}


@dataclass(frozen=True)
class TestShard:
    path: Path
    targets: tuple[str, ...] = ()


@dataclass
class TestResult:
    ok: bool
    tests: int
    duration: float
    started: float
    wall: float
    output: str


def _changed_test_names() -> list[str] | None:
    """None 表示全量，空列表表示无需运行 Python 用例。"""
    try:
        status = subprocess.check_output(
            ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames"],
            cwd=REPO_ROOT,
        )
    except (OSError, subprocess.CalledProcessError):
        print("[选测] 无法读取 Git 改动，回退全量。")
        return None

    paths = {os.fsdecode(record[3:]) for record in status.split(b"\0") if record}
    unknown = paths - CHANGED_SUITES.keys() - {INDEX_HTML}
    missing = {path for path in paths if not (REPO_ROOT / path).is_file()}
    selected = sorted({CHANGED_SUITES[path] for path in paths if path in CHANGED_SUITES})
    missing.update(f".agent-hub/bin/{name}" for name in selected if not (BIN_DIR / name).is_file())
    if unknown or missing:
        print("[选测] 以下改动无法安全选测，回退全量：" + ", ".join(sorted(unknown | missing)))
        return None
    if not paths:
        print("[选测] 工作区没有改动。")
    if INDEX_HTML in paths:
        print("[选测] index.html 改动跳过 Python 调度用例，请在浏览器验证看板。")
    return selected


def _discover_test_files(selected: list[str] | None) -> list[Path]:
    if selected is None:
        return sorted(BIN_DIR.glob("test_*.py"))

    files = []
    for name in selected:
        path = Path(name)
        if not path.is_absolute():
            candidates = [BIN_DIR / path.name, Path.cwd() / path, REPO_ROOT / path]
            path = next((candidate for candidate in candidates if candidate.is_file()), candidates[0])
        if not path.is_file():
            raise FileNotFoundError(f"测试文件不存在: {name}")
        if not path.name.startswith("test_") or path.suffix != ".py":
            raise ValueError(f"仅支持 test_*.py: {name}")
        files.append(path.resolve())
    return list(dict.fromkeys(files))


def _test_shards(path: Path) -> list[TestShard]:
    whole_file = [TestShard(path)]
    if path != BIN_DIR / "test_hub_scheduler.py":
        return whole_file

    loader = unittest.TestLoader()
    suite = loader.discover(str(path.parent), pattern=path.name)
    module = sys.modules.get(path.stem)
    if loader.errors or module is None or any(
        hasattr(module, name) for name in ("load_tests", "setUpModule", "tearDownModule")
    ):
        return whole_file

    cases: dict[str, list[unittest.TestCase]] = {}
    for module_suite in suite:
        for case_suite in module_suite:
            tests = list(case_suite)
            if not tests:
                continue
            case = type(tests[0])
            if not issubclass(case, unittest.TestCase) or getattr(module, case.__name__, None) is not case:
                return whole_file
            if case.__name__ in cases or any(type(test) is not case for test in tests):
                return whole_file
            cases[case.__name__] = tests

    if len(cases) < 2:
        return whole_file
    shards = []
    worktree = cases.get("TestGitWorktreeLifecycle")
    if worktree and not any(
        name in vars(type(worktree[0])) for name in ("setUpClass", "tearDownClass")
    ):
        # 每条用例使用独立临时仓库，分散 Windows 上的 Git 子进程耗时。
        for offset in range(min(WORKTREE_SHARDS, len(worktree))):
            targets = tuple(test.id() for test in worktree[offset::WORKTREE_SHARDS])
            shards.append(TestShard(path, targets))
        del cases["TestGitWorktreeLifecycle"]

    small_cases = []
    for name, tests in sorted(cases.items(), key=lambda item: -len(item[1])):
        target = f"{path.stem}.{name}"
        if len(tests) <= 4 and name not in ("TestActiveRunsThreadSafety", "TestCodexWrapUpAndTokenSummary"):
            small_cases.append(target)
        else:
            shards.append(TestShard(path, (target,)))
    if small_cases:
        shards.append(TestShard(path, tuple(small_cases)))
    return shards


def _run_one(shard: TestShard) -> TestResult:
    path = shard.path
    if not shard.targets:
        cmd = [sys.executable, "-m", "unittest", "discover", "-s", str(path.parent), "-p", path.name, "-v"]
    else:
        cmd = [
            sys.executable, "-c",
            "import sys, unittest; sys.path.insert(0, sys.argv.pop(1)); unittest.main(module=None)",
            str(path.parent), "-v", *shard.targets,
        ]
    started = time.perf_counter()
    proc = subprocess.run(
        cmd, cwd=REPO_ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    wall = time.perf_counter() - started
    output = proc.stdout + proc.stderr
    match = RAN_RE.search(output)
    return TestResult(
        ok=proc.returncode == 0 and "FAILED (" not in output,
        tests=int(match.group(1)) if match else 0,
        duration=float(match.group(2)) if match else wall,
        started=started,
        wall=wall,
        output=output,
    )


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=".agent-hub/bin 多进程并发单测")
    parser.add_argument("tests", nargs="*", help="指定测试文件名（可多个），省略则跑全量")
    parser.add_argument("-j", "--jobs", type=int, default=0, help="并发进程数（默认按 CPU 核数决定）")
    parser.add_argument("--changed", "--fast", action="store_true", help="按 Git 工作区改动自动选测")
    args = parser.parse_args(argv)
    if args.changed and args.tests:
        parser.error("--changed / --fast 不能与显式测试文件同时使用")
    return args


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    selected = _changed_test_names() if args.changed else args.tests or None
    if selected == []:
        print("总计: 0 用例 | 墙钟耗时 0.00s | 0/0 文件通过 | PASS")
        return 0
    try:
        files = _discover_test_files(selected)
    except (FileNotFoundError, ValueError) as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        return 2
    if not files:
        print("[FAIL] 未找到任何 test_*.py", file=sys.stderr)
        return 2

    wall_start = time.perf_counter()
    shards = [shard for path in files for shard in _test_shards(path)]
    # 优先启动调度分片中耗时最长的用例组。
    shards.sort(key=lambda shard: not any(
        ".TestGitWorktreeLifecycle" in target or ".TestQuotaCooldownAndComplexityRouting" in target
        for target in shard.targets
    ))
    cpu_count = getattr(os, "process_cpu_count", os.cpu_count)
    jobs = min(args.jobs if args.jobs > 0 else (cpu_count() or 1), len(shards))
    print(f"并发单测入口：{len(files)} 个文件 / {jobs} 进程")
    for path in files:
        print(f"  - {path.name}")
    print("-" * 60)

    by_file: dict[Path, list[TestResult]] = {path: [] for path in files}
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        futures = {pool.submit(_run_one, shard): shard for shard in shards}
        for future in as_completed(futures):
            shard = futures[future]
            try:
                result = future.result()
            except Exception as exc:
                result = TestResult(False, 0, 0.0, time.perf_counter(), 0.0, f"{type(exc).__name__}: {exc}")
            by_file[shard.path].append(result)
            status = "PASS" if result.ok else "FAIL"
            names = ", ".join(target.split(".", 1)[1] for target in shard.targets)
            label = f"{shard.path.name}::{names}" if names else shard.path.name
            print(f"[{status}] {label}: {result.tests} 用例 / unittest={result.duration:.2f}s / 墙钟={result.wall:.2f}s")
            if not result.ok:
                print("\n".join(result.output.strip().splitlines()[-40:]))

    wall_total = time.perf_counter() - wall_start
    total_tests = 0
    failed = []
    print("-" * 60)
    print("分文件汇总：")
    for path, parts in sorted(by_file.items(), key=lambda item: item[0].name):
        tests = sum(part.tests for part in parts)
        duration = sum(part.duration for part in parts)
        wall = max(part.started + part.wall for part in parts) - min(part.started for part in parts)
        ok = all(part.ok for part in parts)
        if not ok:
            failed.append(path.name)
        total_tests += tests
        mark = "PASS" if ok else "FAIL"
        print(f"  [{mark}] {path.name}: {tests} 用例, {duration:.2f}s (墙钟 {wall:.2f}s)")
    overall = "FAIL" if failed else "PASS"
    print(
        f"总计: {total_tests} 用例 | 墙钟耗时 {wall_total:.2f}s | "
        f"{len(files) - len(failed)}/{len(files)} 文件通过 | {overall}"
    )
    if failed:
        print("失败文件: " + ", ".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
