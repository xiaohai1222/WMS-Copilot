#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
.agent-hub/bin 多进程并发单测入口。

按 test_*.py 文件级用 subprocess 并发执行：
  python -m unittest discover -s .agent-hub/bin -p <file>

用法：
  python .agent-hub/bin/run_tests.py                  # 并发跑全部 test_*.py
  python .agent-hub/bin/run_tests.py test_failover.py # 只跑指定文件（可多个）
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

BIN_DIR = Path(__file__).resolve().parent
REPO_ROOT = BIN_DIR.parent.parent
RAN_RE = re.compile(r"^Ran\s+(\d+)\s+tests?\s+in\s+([0-9.]+)s\s*$", re.MULTILINE)


@dataclass
class FileResult:
    file: str
    ok: bool
    tests: int
    duration: float
    wall: float
    returncode: int
    output: str


def _discover_test_files(selected: list[str] | None) -> list[Path]:
    if selected:
        files: list[Path] = []
        for name in selected:
            path = Path(name)
            if not path.is_absolute():
                candidates = [
                    BIN_DIR / path.name,
                    Path.cwd() / path,
                    REPO_ROOT / path,
                ]
                path = next((c for c in candidates if c.is_file()), BIN_DIR / path.name)
            if not path.is_file():
                raise FileNotFoundError(f"测试文件不存在: {name}")
            if not path.name.startswith("test_") or path.suffix != ".py":
                raise ValueError(f"仅支持 test_*.py: {name}")
            files.append(path.resolve())
        seen: set[Path] = set()
        uniq: list[Path] = []
        for f in files:
            if f not in seen:
                seen.add(f)
                uniq.append(f)
        return uniq

    return sorted(BIN_DIR.glob("test_*.py"))


def _run_one(test_path: Path) -> FileResult:
    """subprocess 启动单个测试文件的 unittest discover。"""
    name = test_path.name
    cmd = [
        sys.executable,
        "-m",
        "unittest",
        "discover",
        "-s",
        str(BIN_DIR),
        "-p",
        name,
        "-v",
    ]
    started = time.perf_counter()
    proc = subprocess.run(
        cmd,
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    wall = time.perf_counter() - started
    output = (proc.stdout or "") + (proc.stderr or "")
    tests = 0
    duration = wall
    match = RAN_RE.search(output)
    if match:
        tests = int(match.group(1))
        duration = float(match.group(2))
    ok = proc.returncode == 0 and "FAILED (" not in output
    return FileResult(
        file=name,
        ok=ok,
        tests=tests,
        duration=duration,
        wall=wall,
        returncode=proc.returncode,
        output=output,
    )


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=".agent-hub/bin 多进程并发单测（按 test_*.py 文件级）",
    )
    parser.add_argument(
        "tests",
        nargs="*",
        help="指定要跑的测试文件名（如 test_failover.py）；省略则并发跑全部",
    )
    parser.add_argument(
        "-j",
        "--jobs",
        type=int,
        default=0,
        help="并发进程数（默认=测试文件数，至少 1）",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        files = _discover_test_files(args.tests or None)
    except (FileNotFoundError, ValueError) as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        return 2

    if not files:
        print("[FAIL] 未找到任何 test_*.py", file=sys.stderr)
        return 2

    jobs = args.jobs if args.jobs > 0 else len(files)
    jobs = max(1, min(jobs, len(files)))

    print(f"并发单测入口：{len(files)} 个文件 / {jobs} 进程")
    for path in files:
        print(f"  - {path.name}")
    print("-" * 60)

    wall_start = time.perf_counter()
    results: list[FileResult] = []

    with ThreadPoolExecutor(max_workers=jobs) as pool:
        futures = {pool.submit(_run_one, path): path.name for path in files}
        for fut in as_completed(futures):
            name = futures[fut]
            try:
                result = fut.result()
            except Exception as exc:  # noqa: BLE001 — 汇总层兜底
                result = FileResult(
                    file=name,
                    ok=False,
                    tests=0,
                    duration=0.0,
                    wall=0.0,
                    returncode=1,
                    output=f"{type(exc).__name__}: {exc}",
                )
            results.append(result)
            status = "PASS" if result.ok else "FAIL"
            print(
                f"[{status}] {result.file}: "
                f"{result.tests} 用例 / unittest={result.duration:.2f}s / 墙钟={result.wall:.2f}s"
            )
            if not result.ok:
                tail = "\n".join(result.output.strip().splitlines()[-40:])
                if tail:
                    print(tail)

    wall_total = time.perf_counter() - wall_start
    results.sort(key=lambda r: r.file)
    total_tests = sum(r.tests for r in results)
    failed = [r for r in results if not r.ok]
    overall = "PASS" if not failed else "FAIL"

    print("-" * 60)
    print("分文件汇总：")
    for r in results:
        mark = "PASS" if r.ok else "FAIL"
        print(f"  [{mark}] {r.file}: {r.tests} 用例, {r.duration:.2f}s (墙钟 {r.wall:.2f}s)")
    print(
        f"总计: {total_tests} 用例 | 墙钟耗时 {wall_total:.2f}s | "
        f"{len(results) - len(failed)}/{len(results)} 文件通过 | {overall}"
    )
    if failed:
        print("失败文件: " + ", ".join(r.file for r in failed))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
