from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

from evaluations.context import EvaluationContext
from evaluations.metrics import Redactor
from evaluations.models import CaseResult


# 只终止本评测启动的进程树，防止超时后遗留临时 daemon
async def stop_process(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    if sys.platform == "win32":
        killer = await asyncio.create_subprocess_exec(
            "taskkill",
            "/PID",
            str(process.pid),
            "/T",
            "/F",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        await killer.wait()
    else:
        getattr(os, "killpg")(process.pid, signal.SIGTERM)
    await process.wait()


# 以无真实模型权限的子进程执行已有回归和代码检查，输出完整脱敏日志
async def run_regression(
    context: EvaluationContext,
    root: Path,
    redactor: Redactor,
) -> list[CaseResult]:
    environment = os.environ.copy()
    environment.update(
        {
            "DEVPILOT_MEMORY_DSN": "",
            "ANTHROPIC_API_KEY": "",
            "OPENAI_API_KEY": "evaluation-fake-key",
            "OPENAI_BASE_URL": "http://127.0.0.1:9",
            "DEVPILOT_TRACE_ENABLED": "false",
            "DEVPILOT_CONFIG": str(context.output / "missing-config.toml"),
            "DEVPILOT_SESSIONS_DIR": str(context.output / "regression-sessions"),
            "PYTHONIOENCODING": "utf-8",
            "DEVPILOT_TEST_POSTGRES_DSN": context.config.memory.dsn,
            "DEVPILOT_TEST_STARTUP_TIMEOUT": "15",
        }
    )
    junit = context.output / "regression.xml"
    commands = [
        (
            "pytest",
            [
                "-m",
                "pytest",
                "tests",
                "evaluations/tests",
                "-q",
                "--timeout=60",
                f"--junitxml={junit}",
            ],
        ),
        ("ruff", ["-m", "ruff", "check", "src", "tests", "scripts", "evaluations"]),
        ("mypy", ["-m", "mypy", "src", "evaluations", "--exclude", "evaluations/tests"]),
        ("protocol", ["scripts/gen_protocol_doc.py", "--check"]),
    ]
    results = []
    for name, arguments in commands:
        result = CaseResult(f"regression.{name}", f"现有 {name} 回归检查", "regression")
        started = time.perf_counter()
        if sys.platform == "win32":
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                *arguments,
                cwd=root,
                env=environment,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW,
            )
        else:
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                *arguments,
                cwd=root,
                env=environment,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,
            )
        try:
            async with asyncio.timeout(300):
                output, _ = await process.communicate()
            result.check("exit_code", process.returncode == 0, process.returncode, 0)
            text = redactor.text(output.decode("utf-8", errors="replace"))
            (context.output / f"regression-{name}.txt").write_text(text, encoding="utf-8")
            result.evidence["log_tail"] = text[-3000:] if process.returncode else ""
        except BaseException as exc:
            await stop_process(process)
            if isinstance(exc, asyncio.CancelledError | KeyboardInterrupt):
                raise
            result.status, result.error = "error", type(exc).__name__
        result.elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
        if name == "pytest" and junit.exists():
            tree = ET.parse(junit)
            tests = tree.getroot().findall(".//testcase")
            result.metrics.update(
                tests=len(tests),
                skipped=sum(test.find("skipped") is not None for test in tests),
                failures=sum(test.find("failure") is not None for test in tests),
                errors=sum(test.find("error") is not None for test in tests),
            )
            if result.metrics["errors"]:
                result.status = "error"
            junit.write_text(redactor.text(junit.read_text(encoding="utf-8")), encoding="utf-8")
        results.append(result)
        print(f"[{result.status}] {result.id} {result.elapsed_ms:.0f} ms", flush=True)
    return results
