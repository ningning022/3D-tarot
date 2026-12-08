"""Unified zero-dependency test runner for Akashic Tarot.

Runs:
  1. Python unittest suite (tests/test_*.py)
  2. JavaScript syntax checks (node --check js/*.js)
  3. JavaScript behavior suites (node tests/test_*.js)

Usage:
    python scripts/run_tests.py
    python scripts/run_tests.py --verbose
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent


def run_step(label: str, cmd: list[str], *, verbose: bool = False) -> tuple[bool, float, str]:
    started = time.monotonic()
    proc = subprocess.run(
        cmd,
        cwd=str(ROOT),
        capture_output=not verbose,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    elapsed = time.monotonic() - started
    output = ""
    if not verbose:
        output = (proc.stdout or "") + (proc.stderr or "")
    ok = proc.returncode == 0
    status = "PASS" if ok else "FAIL"
    print(f"[{status}] {label:<42} ({elapsed:.2f}s)")
    if not ok and output.strip():
        print(output.strip())
    return ok, elapsed, output


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run all Python and JS tests.")
    parser.add_argument("-v", "--verbose", action="store_true", help="Stream test output.")
    args = parser.parse_args(argv)

    started_all = time.monotonic()
    failures: list[str] = []

    py_cmd = [sys.executable, "-m", "unittest", "discover", "-s", "tests"]
    if args.verbose:
        py_cmd.append("-v")
    ok, _, _ = run_step("Python unittest (tests/test_*.py)", py_cmd, verbose=args.verbose)
    if not ok:
        failures.append("Python unittest")

    node_bin = shutil.which("node")
    if not node_bin:
        print("[FAIL] Node.js not found on PATH — JS syntax & behavior checks skipped.")
        return 1

    js_sources = sorted((ROOT / "js").glob("*.js"))
    syntax_failed = False
    syntax_start = time.monotonic()
    for js_file in js_sources:
        proc = subprocess.run(
            [node_bin, "--check", str(js_file)],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if proc.returncode != 0:
            syntax_failed = True
            print(f"[FAIL] node --check js/{js_file.name}")
            print((proc.stderr or proc.stdout or "").strip())
    syntax_elapsed = time.monotonic() - syntax_start
    if not syntax_failed:
        print(f"[PASS] {'JS syntax check (' + str(len(js_sources)) + ' files)':<42} ({syntax_elapsed:.2f}s)")
    else:
        failures.append("JS syntax check")

    js_tests = sorted((ROOT / "tests").glob("test_*.js"))
    for test_file in js_tests:
        ok, _, _ = run_step(f"JS {test_file.name}", [node_bin, str(test_file)], verbose=args.verbose)
        if not ok:
            failures.append(test_file.name)

    total_elapsed = time.monotonic() - started_all
    print("-" * 60)
    if failures:
        print(f"FAILED ({len(failures)} suite(s)) in {total_elapsed:.2f}s: {', '.join(failures)}")
        return 1
    print(f"ALL CHECKS PASSED ({1 + 1 + len(js_tests)} groups) in {total_elapsed:.2f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
