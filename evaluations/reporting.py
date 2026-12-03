from __future__ import annotations

import csv
import io
import json
from collections import Counter
from dataclasses import asdict
from pathlib import Path
from typing import Any

from evaluations.metrics import Redactor, distribution
from evaluations.models import CaseResult
from evaluations.provider import Ledger


# 仅在相同模型、数据集和足够样本时比较性能，避免误报不同任务的耗时变化
def compare_baseline(
    current: dict[str, Any], baseline: dict[str, Any], limit: float
) -> dict[str, Any]:
    if any(
        current["metadata"].get(key) != baseline.get("metadata", {}).get(key)
        for key in ("model", "dataset_sha256")
    ):
        return {"comparable": False, "reason": "model or dataset differs"}
    previous = {(row["id"], row["repetition"]): row for row in baseline.get("results", [])}
    differences: list[dict[str, Any]] = []
    for row in current["results"]:
        old = previous.get((row["id"], row["repetition"]))
        if not old:
            continue
        if old["status"] == "passed" and row["status"] in ("failed", "error"):
            differences.append({"id": row["id"], "kind": "new_failure"})
        for metric in ("db_read", "db_write", "db_concurrent_update"):
            before, after = old.get("metrics", {}).get(metric), row.get("metrics", {}).get(metric)
            if not before or not after or min(before["n"], after["n"]) < 20:
                continue
            if before["p95_ms"] and after["p95_ms"] > before["p95_ms"] * (1 + limit):
                differences.append(
                    {
                        "id": row["id"],
                        "kind": "latency_regression",
                        "metric": metric,
                        "before_p95_ms": before["p95_ms"],
                        "after_p95_ms": after["p95_ms"],
                    }
                )
    return {"comparable": True, "relative_limit": limit, "regressions": differences}


# 以同目录临时文件加原子替换保存报告，中断时仍可读取上一个完整版本
def atomic_write(path: Path, content: str) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(content, encoding="utf-8")
    temporary.replace(path)


class Reporter:
    # 绑定独立输出目录和脱敏器，所有输出都经过相同过滤
    def __init__(self, output: Path, metadata: dict[str, Any], redactor: Redactor) -> None:
        self.output, self.metadata, self.redactor = output, metadata, redactor
        self.output.mkdir(parents=True, exist_ok=True)

    # 汇总用例、真实调用、限流和分位数，并明确报告是否完成
    def build(self, results: list[CaseResult], ledger: Ledger, complete: bool) -> dict[str, Any]:
        counts = Counter(row.status for row in results)
        status = "running"
        if complete:
            status = (
                "failed"
                if counts["failed"] or counts["error"]
                else (
                    ("incomplete" if self.metadata["live"] else "offline_passed")
                    if counts["skipped"]
                    else "passed"
                )
            )
        successes = [row for row in ledger.calls if not row["error_type"]]
        groups: dict[str, Any] = {}
        for suite in sorted({row.suite for row in results}):
            rows = [row for row in results if row.suite == suite]
            groups[suite] = dict(Counter(row.status for row in rows))
        document: dict[str, Any] = self.redactor.clean(
            {
                "schema_version": 1,
                "metadata": self.metadata,
                "status": status,
                "counts": dict(counts),
                "groups": groups,
                "api": {
                    "logical_calls": len(ledger.calls),
                    "http_requests": len(ledger.requests),
                    "retry_attempts": sum(
                        max(0, row.get("http_attempts", 0) - 1) for row in ledger.calls
                    ),
                    "rate_limited_requests": sum(
                        row["status_code"] == 429 for row in ledger.requests
                    ),
                    "failed_calls": sum(bool(row["error_type"]) for row in ledger.calls),
                    "known_total_tokens": ledger.known_tokens,
                    "calls_without_usage": sum(row["input_tokens"] is None for row in ledger.calls),
                    "client_pacing_wait_ms": round(ledger.pacing_wait_ms, 3),
                    "successful_net_latency": distribution(
                        [row.get("net_elapsed_ms", row["elapsed_ms"]) for row in successes]
                    ),
                    "successful_call_latency": distribution(
                        [row["elapsed_ms"] for row in successes]
                    ),
                    "time_to_first_text": distribution(
                        [row["ttft_ms"] for row in successes if row["ttft_ms"] is not None]
                    ),
                    "request_budget": ledger.max_requests,
                    "reported_token_budget": ledger.max_tokens,
                    "calls": ledger.calls,
                    "requests": ledger.requests,
                },
                "results": [asdict(row) for row in results],
            }
        )

        return document

    # 同步输出 JSON、Markdown 和 CSV，便于自动门禁、人工检查和表格分析
    def save(self, document: dict[str, Any]) -> None:
        clean = self.redactor.clean(document)
        annotated = [
            row
            for row in clean["results"]
            if row["suite"] == "extraction" and row["status"] in ("passed", "failed")
        ]
        expected = sum(row["metrics"].get("expected_facts", 0) for row in annotated)
        retrieved = sum(row["metrics"].get("retrieved_facts", 0) for row in annotated)
        correct = sum(
            round(row["metrics"].get("fact_recall", 0) * row["metrics"].get("expected_facts", 0))
            for row in annotated
        )
        clean["analysis"] = {
            "completed_extraction_cases": len(annotated),
            "expected_facts": expected,
            "retrieved_facts": retrieved,
            "correct_facts": correct,
            "fact_precision": correct / retrieved if retrieved else (0 if expected else None),
            "fact_recall": correct / expected if expected else None,
            "note": "Infrastructure errors excluded; strict pending-noise checks remain separate.",
        }
        atomic_write(self.output / "report.json", json.dumps(clean, ensure_ascii=False, indent=2))
        lines = [
            "# DevPilot 自动化评测报告",
            "",
            f"状态：**{clean['status']}**",
            "",
            f"模型：`{clean['metadata']['model']}`；真实 API：`{clean['metadata']['live']}`。",
            f"用例结果：`{json.dumps(clean['counts'], ensure_ascii=False)}`。",
            "",
            "## API 与延迟",
            "",
            f"逻辑调用 {clean['api']['logical_calls']} 次，"
            f"HTTP 请求 {clean['api']['http_requests']} 次，"
            f"其中限流 {clean['api']['rate_limited_requests']} 次。",
            f"已报告 Token 总量：{clean['api']['known_total_tokens']}；"
            f"缺失用量的调用：{clean['api']['calls_without_usage']}。",
            "",
            "延迟含网络、模型生成和适配器重试；数据库基准另列，预热不计入样本。",
            "",
            "| 范围 | 样本数 | P50 ms | P95 ms | 均值 ms |",
            "| --- | ---: | ---: | ---: | ---: |",
        ]
        distributions = [
            ("API 成功调用", clean["api"]["successful_call_latency"]),
            ("首段文本", clean["api"]["time_to_first_text"]),
        ]
        if clean["metadata"].get("rerun_source"):
            lines[4:4] = [
                "**这是基础设施错误的独立复测，不能替代完整首轮报告，也不会覆盖首轮的语义失败。**",
                "",
                f"原报告：`{clean['metadata']['rerun_source']}`。",
                "",
            ]
        if "successful_net_latency" in clean["api"]:
            distributions.append(
                ("API 成功调用（扣除评测节流）", clean["api"]["successful_net_latency"])
            )
        for row in clean["results"]:
            for metric in ("db_read", "db_write", "db_concurrent_update", "duplicate_write"):
                if metric in row["metrics"]:
                    distributions.append((f"{row['id']} / {metric}", row["metrics"][metric]))
        for label, stat in distributions:
            lines.append(
                f"| {label} | {stat['n']} | {stat['p50_ms']} | "
                f"{stat['p95_ms']} | {stat['mean_ms']} |"
            )
        lines.extend(
            [
                "",
                "## 记忆准确性与效率",
                "",
                f"已完成画像标注用例 {len(annotated)} 个（排除 API 等基础设施错误）。"
                f"正确事实 {correct}，期望事实 {expected}，实际写入事实 {retrieved}。",
                f"事实精确率：`{clean['analysis']['fact_precision']}`；"
                f"事实召回率：`{clean['analysis']['fact_recall']}`。",
                "候选区噪声仍由独立断言判定，未写入正式画像不代表该用例全部通过。",
                "",
                "| 用例 | 效率指标 | 实测值 |",
                "| --- | --- | ---: |",
            ]
        )
        for row in clean["results"]:
            for metric in (
                "character_reduction_ratio",
                "measured_input_token_reduction_ratio",
                "full_input_tokens",
                "memory_input_tokens",
                "concurrent_operations_per_second",
            ):
                if metric in row["metrics"]:
                    lines.append(f"| {row['id']} | {metric} | {row['metrics'][metric]} |")
            if "scaling" in row["metrics"]:
                for measurement in row["metrics"]["scaling"]:
                    lines.append(
                        f"| {row['id']} / {measurement['profile_fields']} 字段 | "
                        f"关键语言字段召回 | {measurement['language_recalled']} |"
                    )
        lines.extend(
            [
                "",
                "## 用例结果",
                "",
                "| 用例 | 轮次 | 结果 | 耗时 ms | 说明 |",
                "| --- | ---: | --- | ---: | --- |",
            ]
        )
        csv_buffer = io.StringIO(newline="")
        writer = csv.writer(csv_buffer)
        writer.writerow(
            ["id", "repetition", "suite", "status", "elapsed_ms", "failed_checks", "error"]
        )
        for row in clean["results"]:
            failed = [check["name"] for check in row["checks"] if not check["passed"]]
            explanation = (
                (row["error"] or ", ".join(failed)).replace("|", "\\|").replace("\n", " ")[:240]
            )
            lines.append(
                f"| {row['id']} | {row['repetition']} | {row['status']} | "
                f"{row['elapsed_ms']} | {explanation} |"
            )
            writer.writerow(
                [
                    row["id"],
                    row["repetition"],
                    row["suite"],
                    row["status"],
                    row["elapsed_ms"],
                    ";".join(failed),
                    row["error"],
                ]
            )
        lines.extend(["", "## 失败证据", ""])
        for row in clean["results"]:
            if row["status"] not in ("failed", "error"):
                continue
            lines.extend(
                [
                    f"### {row['id']} / 第 {row['repetition']} 轮",
                    "",
                    "```json",
                    json.dumps(
                        {
                            "error": row["error"],
                            "checks": row["checks"],
                            "evidence": row["evidence"],
                        },
                        ensure_ascii=False,
                        indent=2,
                    ),
                    "```",
                    "",
                ]
            )
        lines.extend(
            [
                "## 测量边界",
                "",
                "- 真实 API 用例只发送合成测试数据；日常全局/项目笔记不进入评测上下文。",
                "- PostgreSQL 使用真实连接池；API 重试、缺失 Token 用量和中断均单独记账。",
                "- Token 节省只在两次调用都返回用量时计算；字符压缩率不冒充 Token 压缩率。",
                "- P95 使用线性插值，小样本不代表稳定的线上 SLA；美元成本未估算。",
                "- 评测节流等待独立记账；成功净延迟只扣除评测器等待，仍包含生产重试、网络和生成。",
                "- 回归中的 MCP、子 Agent、TUI 使用现有模拟或无界面测试；没有调用个人 MCP 服务。",
                "- 评测数据清理结果和运行边界见 JSON 的 metadata；失败结果不会自动改写断言。",
                "",
            ]
        )
        if "baseline" in clean:
            lines.extend(
                [
                    "## 基线比较",
                    "",
                    "```json",
                    json.dumps(clean["baseline"], ensure_ascii=False, indent=2),
                    "```",
                    "",
                ]
            )
        atomic_write(self.output / "report.md", "\n".join(lines))
        atomic_write(self.output / "cases.csv", csv_buffer.getvalue())
