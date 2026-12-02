from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import platform
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse

from dotenv import dotenv_values
from pydantic import TypeAdapter

from devpilot.core.config import get_config
from evaluations.agent_cases import agent_case
from evaluations.benchmarks import benchmark_case, compaction_case
from evaluations.context import EvaluationContext
from evaluations.memory_cases import extraction_case, scenario_case
from evaluations.metrics import Redactor
from evaluations.models import CaseResult, CaseSpec
from evaluations.provider import Ledger, MeasuredProvider
from evaluations.regression import run_regression
from evaluations.reporting import Reporter, compare_baseline

ROOT = Path(__file__).resolve().parent.parent
SUITES = ("regression", "extraction", "long_term", "short_term", "functional", "performance")


# 严格验证数据文件，并拒绝重复 ID 和非预期的可执行内容
def load_cases(directory: Path) -> tuple[list[CaseSpec], str]:
    cases: list[CaseSpec] = []
    adapter = TypeAdapter(list[CaseSpec])
    digest = hashlib.sha256()
    for path in sorted(directory.glob("*.json")):
        content = path.read_bytes()
        digest.update(path.name.encode() + b"\0" + content)
        cases.extend(adapter.validate_json(content))
    if len({case.id for case in cases}) != len(cases):
        raise ValueError("duplicate evaluation case ID")
    if not cases:
        raise ValueError("no evaluation cases found")
    return cases, digest.hexdigest()


# 构建一条命令可复现的评测参数，真实付费调用必须显式启用
def arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="DevPilot 回归、真实 API 和记忆效率评测")
    parser.add_argument("--suite", nargs="+", choices=("all", *SUITES), default=["all"])
    parser.add_argument("--case", default="", help="仅运行包含此字符串的用例 ID")
    parser.add_argument("--live", action="store_true", help="允许调用 .env 配置的真实 API")
    parser.add_argument("--direct", action="store_true", help="仅本评测进程的 API 连接忽略环境代理")
    parser.add_argument("--repeat", type=int, choices=range(1, 11), default=1)
    parser.add_argument("--max-api-requests", type=int, default=120)
    parser.add_argument("--max-reported-tokens", type=int, default=200_000)
    parser.add_argument("--api-timeout", type=float, default=40)
    parser.add_argument("--case-timeout", type=float, default=120)
    parser.add_argument(
        "--request-interval", type=float, default=4, help="真实 HTTP 请求的最小间隔秒数"
    )
    parser.add_argument("--rate-limit-cooldown", type=float, default=10)
    parser.add_argument(
        "--rerun-errors-from", type=Path, help="只复测旧报告中的基础设施错误，保留原报告"
    )
    parser.add_argument("--output", type=Path)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--latency-regression-limit", type=float, default=0.25)
    parser.add_argument("--list", action="store_true", help="只列出用例，不访问数据库或模型")
    args = parser.parse_args()
    if not 1 <= args.max_api_requests <= 1000 or args.max_reported_tokens < 1:
        parser.error("request budget must be 1-1000 and token budget must be positive")
    if args.api_timeout <= 0 or args.case_timeout <= 0 or args.latency_regression_limit < 0:
        parser.error("timeouts must be positive and regression limit cannot be negative")
    if args.request_interval < 0 or args.rate_limit_cooldown < 0:
        parser.error("request interval and cooldown must be nonnegative")
    if not all(
        math.isfinite(value)
        for value in (
            args.api_timeout,
            args.case_timeout,
            args.request_interval,
            args.rate_limit_cooldown,
            args.latency_regression_limit,
        )
    ):
        parser.error("timeouts and limits must be finite")
    return args


# 执行单个用例并将上层吞掉的模型调用异常还原为评测错误
async def run_case(
    case: CaseSpec,
    result: CaseResult,
    context: EvaluationContext,
    args: argparse.Namespace,
) -> None:
    if case.live and not args.live:
        result.status, result.error = "skipped", "real API calls require --live"
        return
    if case.database and context.store is None:
        result.status, result.error = "skipped", context.database_error
        return
    if case.live and (
        len(context.ledger.requests) >= context.ledger.max_requests
        or context.ledger.known_tokens >= context.ledger.max_tokens
    ):
        result.status, result.error = "skipped", "API budget exhausted"
        return
    start = time.perf_counter()
    calls, requests, tokens = (
        len(context.ledger.calls),
        len(context.ledger.requests),
        context.ledger.known_tokens,
    )
    handlers = {
        "extract": extraction_case,
        "scenario": scenario_case,
        "agent": agent_case,
        "benchmark": benchmark_case,
        "compact": compaction_case,
    }
    context.ledger.case_id = f"{case.id}#{result.repetition}"
    try:
        if case.live:
            await context.ledger.wait_ready()
        async with asyncio.timeout(args.case_timeout):
            await handlers[case.kind](case, result, context, f"{case.id}-r{result.repetition}")
    except asyncio.CancelledError:
        result.status, result.error = "error", "evaluation interrupted"
        raise
    except Exception as exc:
        result.status, result.error = "error", f"{type(exc).__name__}: {exc}"
    finally:
        result.elapsed_ms = round((time.perf_counter() - start) * 1000, 3)
        if result.status == "passed" and not result.checks:
            result.status, result.error = "error", "case executed without any assertions"
        result.metrics.update(
            logical_api_calls=len(context.ledger.calls) - calls,
            http_requests=len(context.ledger.requests) - requests,
            reported_tokens=context.ledger.known_tokens - tokens,
        )
        failures = [row for row in context.ledger.calls[calls:] if row["error_type"]]
        if failures:
            result.status = "error"
            result.error = "Model call error: " + ", ".join(
                sorted({row["error_type"] for row in failures})
            )
            result.evidence["api_errors"] = failures
            context.ledger.not_before = max(
                context.ledger.not_before,
                time.perf_counter() + getattr(args, "rate_limit_cooldown", 0),
            )


# 组织回归和真实评测，持续落盘进度，最后仅清理本次登记的数据库记录
async def evaluate(
    args: argparse.Namespace, cases: list[CaseSpec], digest: str
) -> tuple[int, Path]:
    run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
    output = (args.output or ROOT / "evaluations" / "reports" / run_id).resolve()
    if output.exists() and any(output.iterdir()):
        raise ValueError("output directory must be new or empty; refusing to overwrite results")
    suites = set(SUITES) if "all" in args.suite else set(args.suite)
    selected = [
        case for case in cases if case.suite in suites and (not args.case or args.case in case.id)
    ]
    rerun_regression = "regression" in suites and not args.case
    if args.rerun_errors_from:
        prior = json.loads(args.rerun_errors_from.read_text(encoding="utf-8"))
        if prior["metadata"]["dataset_sha256"] != digest:
            raise ValueError("rerun requires the original unchanged case dataset")
        retry_ids = {
            row["id"]
            for row in prior["results"]
            if row["status"] == "error"
            or (row["suite"] == "regression" and row["metrics"].get("errors", 0))
        }
        selected = [case for case in selected if case.id in retry_ids]
        rerun_regression = rerun_regression and any(
            value.startswith("regression.") for value in retry_ids
        )
    if not selected and not rerun_regression:
        raise ValueError("selection matched no evaluation cases")
    baseline_document = None
    if args.baseline:
        baseline_document = json.loads(args.baseline.read_text(encoding="utf-8"))
        if not isinstance(baseline_document, dict) or baseline_document.get("schema_version") != 1:
            raise ValueError("baseline must be a schema_version=1 evaluation report")
    config = get_config()
    secrets = [
        value
        for key, value in {**dotenv_values(ROOT / ".env"), **os.environ}.items()
        if value and any(marker in key.upper() for marker in ("KEY", "PASSWORD", "TOKEN", "DSN"))
    ]
    secrets.append(config.memory.dsn)
    redactor = Redactor(secrets)
    ledger = Ledger(
        max_requests=args.max_api_requests,
        max_tokens=args.max_reported_tokens,
        min_interval=args.request_interval,
    )
    provider = MeasuredProvider(
        config.llm.default_model, ledger, args.direct, args.api_timeout, enabled=args.live
    )
    context = EvaluationContext(config, output, run_id, ledger, provider)
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT).decode().strip()
    dirty = bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT).strip())
    metadata = {
        "run_id": run_id,
        "started_at": datetime.now(UTC).isoformat(),
        "model": config.llm.default_model,
        "api_host": urlparse(
            os.environ.get("OPENAI_BASE_URL", "https://api.anthropic.com")
        ).hostname,
        "live": args.live,
        "direct": args.direct,
        "suites": sorted(suites),
        "repeat": args.repeat,
        "dataset_sha256": digest,
        "git_commit": commit,
        "working_tree_dirty": dirty,
        "platform": platform.platform(),
        "python": platform.python_version(),
        "selected_case_count": len(selected),
        "request_interval_seconds": args.request_interval,
        "api_timeout_seconds": args.api_timeout,
        "case_timeout_seconds": args.case_timeout,
        "rerun_source": str(args.rerun_errors_from.resolve()) if args.rerun_errors_from else None,
    }
    reporter = Reporter(output, metadata, redactor)
    (output / "case-manifest.json").write_text(
        json.dumps([case.model_dump() for case in selected], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    results: list[CaseResult] = []
    interrupted = False
    try:
        await context.open_database()
        metadata.update(
            database_available=context.store is not None, database_error=context.database_error
        )
        if args.live and any(case.live for case in selected):
            key_name = (
                "OPENAI_API_KEY" if os.environ.get("OPENAI_BASE_URL") else "ANTHROPIC_API_KEY"
            )
            if not os.environ.get(key_name):
                raise ValueError(f"--live requires {key_name}")
        reporter.save(reporter.build(results, ledger, complete=False))
        if rerun_regression:
            results.extend(await run_regression(context, ROOT, redactor))
            reporter.save(reporter.build(results, ledger, complete=False))
        for repetition in range(1, args.repeat + 1):
            for case in selected:
                result = CaseResult(case.id, case.title, case.suite, repetition=repetition)
                results.append(result)
                await run_case(case, result, context, args)
                reporter.save(reporter.build(results, ledger, complete=False))
                print(
                    f"[{result.status}] {result.id} r{repetition} {result.elapsed_ms:.0f} ms "
                    f"HTTP={len(ledger.requests)}/{ledger.max_requests}",
                    flush=True,
                )
    except asyncio.CancelledError:
        interrupted = True
    except Exception as exc:
        results.append(
            CaseResult(
                "evaluation.setup",
                "评测初始化",
                "setup",
                status="error",
                error=redactor.text(f"{type(exc).__name__}: {exc}"),
            )
        )
    finally:
        try:
            metadata["cleanup_deleted_rows"] = await context.cleanup()
            metadata["cleanup_status"] = "success"
        except Exception as exc:
            metadata["cleanup_status"] = "failed"
            metadata["cleanup_users"] = sorted(context.users)
            results.append(
                CaseResult(
                    "evaluation.cleanup",
                    "评测数据清理",
                    "setup",
                    status="error",
                    error=redactor.text(f"{type(exc).__name__}: {exc}"),
                )
            )
        metadata["finished_at"] = datetime.now(UTC).isoformat()
        report = reporter.build(results, ledger, complete=True)
        if interrupted:
            report["status"] = "interrupted"
        if baseline_document is not None:
            report["baseline"] = compare_baseline(
                report, baseline_document, args.latency_regression_limit
            )
            if report["baseline"].get("regressions"):
                report["status"] = "failed"
        reporter.save(report)
    print(
        json.dumps(
            {
                "status": report["status"],
                "counts": report["counts"],
                "http_requests": len(ledger.requests),
                "known_tokens": ledger.known_tokens,
                "report": str(output / "report.md"),
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    return (
        130 if interrupted else 0 if report["status"] in ("passed", "offline_passed") else 1
    ), output


# 入口先列出或筛选用例，默认不会产生真实 API 调用
def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = arguments()
    cases, digest = load_cases(ROOT / "evaluations" / "cases")
    if args.list:
        for case in cases:
            print(f"{case.id:38} live={case.live!s:5} database={case.database!s:5} {case.title}")
        return 0
    try:
        code, _ = asyncio.run(evaluate(args, cases, digest))
        return code
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(f"Evaluation configuration error: {type(exc).__name__}", flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
