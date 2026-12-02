from __future__ import annotations

import argparse
import json
import os
from collections import Counter
from pathlib import Path
from typing import Any

from evaluations.reporting import atomic_write


# 合并独立运行，语义失败保持有效，基础设施错误可以由后续复测解决
def consolidate(documents: list[dict[str, Any]]) -> dict[str, Any]:
    if not documents:
        raise ValueError("at least one report is required")
    identity = {key: documents[0]["metadata"].get(key) for key in ("model", "dataset_sha256")}
    attempts: dict[tuple[str, int], list[dict[str, Any]]] = {}
    runs = []
    run_ids: set[str] = set()
    for document in documents:
        if document.get("status") not in ("passed", "failed", "offline_passed", "incomplete"):
            raise ValueError("only completed reports can be consolidated")
        if any(document["metadata"].get(key) != value for key, value in identity.items()):
            raise ValueError("model and dataset must match")
        run_id = document["metadata"]["run_id"]
        if run_id in run_ids:
            raise ValueError("duplicate run ID would double-count API usage")
        run_ids.add(run_id)
        runs.append(
            {
                "run_id": document["metadata"]["run_id"],
                "status": document["status"],
                "http_requests": document["api"]["http_requests"],
                "known_tokens": document["api"]["known_total_tokens"],
                "rate_limited_requests": document["api"]["rate_limited_requests"],
                "calls_without_usage": document["api"]["calls_without_usage"],
                "cleanup_status": document["metadata"].get("cleanup_status"),
                "api_timeout_seconds": document["metadata"].get("api_timeout_seconds"),
                "request_interval_seconds": document["metadata"].get("request_interval_seconds", 0),
            }
        )
        for result in document["results"]:
            attempts.setdefault((result["id"], result["repetition"]), []).append(
                {
                    "run_id": document["metadata"]["run_id"],
                    "result": result,
                }
            )
    outcomes = []
    for history in attempts.values():
        sticky = [
            attempt
            for attempt in history
            if attempt["result"]["status"] == "failed"
            and not attempt["result"]["metrics"].get("errors", 0)
        ]
        chosen = sticky[-1] if sticky else history[-1]
        outcomes.append(
            {
                **chosen["result"],
                "selected_run_id": chosen["run_id"],
                "attempt_history": [
                    {"run_id": row["run_id"], "status": row["result"]["status"]} for row in history
                ],
            }
        )
    counts = dict(Counter(row["status"] for row in outcomes))
    return {
        "schema_version": 1,
        "metadata": identity,
        "status": "failed"
        if counts.get("failed") or counts.get("error")
        else ("incomplete" if counts.get("skipped") else "passed"),
        "counts": counts,
        "runs": runs,
        "results": outcomes,
        "total_http_requests": sum(row["http_requests"] for row in runs),
        "known_total_tokens": sum(row["known_tokens"] for row in runs),
        "calls_without_usage": sum(row["calls_without_usage"] for row in runs),
    }


# 生成人可读总览，不混合不同节流条件下的 API P95，也不覆盖各次原始报告
def markdown(summary: dict[str, Any], sources: list[Path], output: Path) -> str:
    rows = summary["results"]
    lines = [
        "# DevPilot 真实 API 综合评测",
        "",
        f"模型：`{summary['metadata']['model']}`。结果：**{summary['status']}**。",
        "",
        f"合并结果：`{json.dumps(summary['counts'], ensure_ascii=False)}`。",
        f"真实 HTTP 尝试共 {summary['total_http_requests']} 次；"
        f"平台已报告 Token 共 {summary['known_total_tokens']}。",
        "",
        f"{summary['calls_without_usage']} 次调用没有完整用量，未计入上述 Token 总数。",
        "",
        "语义失败不会因后续偶然通过而消失；基础设施错误可以由独立复测补齐。"
        "各次原始报告和失败历史均保留。",
        "",
        "## 已有回归",
        "",
    ]
    for row in rows:
        if row["id"] == "regression.pytest":
            metrics = row["metrics"]
            passed = metrics.get("tests", 0) - sum(
                metrics.get(key, 0) for key in ("skipped", "failures", "errors")
            )
            lines.append(
                f"pytest：{passed} 通过，{metrics.get('skipped', 0)} 跳过，"
                f"失败 {metrics.get('failures', 0)}，错误 {metrics.get('errors', 0)}。"
            )
    lines.extend(["", "## 记忆效率", "", "| 指标 | 实测 |", "| --- | ---: |"])
    for row in rows:
        metrics = row["metrics"]
        if "db_read" in metrics:
            lines.append(
                f"| 记忆快照读取 P95（{metrics['db_read']['n']} 样本） | "
                f"{metrics['db_read']['p95_ms']} ms |"
            )
            lines.append(
                f"| 短期笔记写入 P95（{metrics['db_write']['n']} 样本） | "
                f"{metrics['db_write']['p95_ms']} ms |"
            )
            lines.append(f"| 并发更新吞吐 | {metrics['concurrent_operations_per_second']} 次/秒 |")
        if "measured_input_token_reduction_ratio" in metrics:
            reduction = metrics["measured_input_token_reduction_ratio"] * 100
            lines.append(
                f"| 全历史输入 Token → 记忆快照输入 Token | {metrics['full_input_tokens']} → "
                f"{metrics['memory_input_tokens']} |"
            )
            lines.append(f"| 输入 Token 节省（两种回答均正确） | {reduction:.2f}% |")
        if row["id"] == "perf.compaction" and row["status"] == "passed":
            lines.append(
                f"| 长历史压缩字符节省 | {metrics['character_reduction_ratio'] * 100:.2f}% |"
            )
    lines.extend(["", "## 尚未通过的用例", "", "| 用例 | 类型 | 问题 |", "| --- | --- | --- |"])
    for row in rows:
        if row["status"] not in ("failed", "error"):
            continue
        checks = [check["name"] for check in row["checks"] if not check["passed"]]
        details = [error.get("error_detail", "") for error in row["evidence"].get("api_errors", [])]
        reason = row["error"] or ", ".join(checks)
        if any(details):
            reason += "; " + "; ".join(filter(None, details))
        reason = reason.replace("|", "\\|").replace("\n", " ")
        lines.append(f"| {row['id']} · {row['title']} | {row['status']} | {reason} |")
    lines.extend(
        [
            "",
            "## 复测边界",
            "",
            "| 运行 | HTTP 次数 | HTTP 间隔（秒） | 单调用超时（秒） | 数据清理 |",
            "| --- | ---: | ---: | ---: | --- |",
        ]
    )
    for run in summary["runs"]:
        lines.append(
            f"| {run['run_id']} | {run['http_requests']} | "
            f"{run['request_interval_seconds']} | {run['api_timeout_seconds'] or '未记录'} | "
            f"{run['cleanup_status']} |"
        )
    lines.extend(
        [
            "",
            "提高超时后通过只表示该复测边界下通过，不能视为原超时目标已满足。",
            "",
            "## 原始报告",
            "",
        ]
    )
    for source in sources:
        target = Path(os.path.relpath(source.parent / "report.md", output)).as_posix()
        lines.append(f"- [{source.parent.name}]({target})")
    lines.extend(
        [
            "",
            "数据库样本量和网络环境有限；API 延迟分别保留，不拼成跨节流条件的 SLA。",
            "Token 用量缺失的超时调用不被虚构为零费用。",
            "",
        ]
    )
    return "\n".join(lines)


# 将多次脱敏报告整合到新的目录，不访问任何 API 或数据库
def main() -> None:
    parser = argparse.ArgumentParser(description="合并评测与独立复测结果，不抹掉语义失败")
    parser.add_argument("reports", type=Path, nargs="+")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    sources = [path.resolve() for path in args.reports]
    summary = consolidate([json.loads(path.read_text(encoding="utf-8")) for path in sources])
    output = args.output.resolve()
    if output.exists() and any(output.iterdir()):
        raise ValueError("output directory must be new or empty")
    output.mkdir(parents=True, exist_ok=True)
    atomic_write(output / "summary.json", json.dumps(summary, ensure_ascii=False, indent=2))
    atomic_write(output / "summary.md", markdown(summary, sources, output))
    print(
        json.dumps(
            {
                "status": summary["status"],
                "counts": summary["counts"],
                "summary": str(output / "summary.md"),
            },
            ensure_ascii=True,
        )
    )


if __name__ == "__main__":
    main()
