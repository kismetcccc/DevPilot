from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from devpilot.core.compact.compactor import Compactor
from devpilot.core.context import ExecutionContext
from devpilot.core.events.bus import EventBus
from devpilot.core.memory.models import MemoryFact
from evaluations.context import EvaluationContext
from evaluations.metrics import distribution
from evaluations.models import CaseResult, CaseSpec


# 对真实 PostgreSQL 写入、读取和并发操作预热后计时，阈值与样本一起输出
async def database_latency(
    case: CaseSpec,
    result: CaseResult,
    context: EvaluationContext,
    suffix: str,
) -> None:
    memory = context.memory(suffix)
    for index in range(10):
        await memory.manage(
            "s", "set", f"benchmark.field{index:03}", f"synthetic preference {index}"
        )
    for index in range(5):
        await memory.save_note("s", f"warmup-{index}", f"warmup-{index}")
        await memory.snapshot("s")
    iterations = int(case.data.get("iterations", 40))
    writes: list[float] = []
    reads: list[float] = []
    for index in range(iterations):
        start = time.perf_counter()
        await memory.save_note("s", f"progress-{index}", f"m-{index}")
        writes.append((time.perf_counter() - start) * 1000)
        start = time.perf_counter()
        await memory.snapshot("s")
        reads.append((time.perf_counter() - start) * 1000)
    semaphore = asyncio.Semaphore(int(case.data.get("concurrency", 4)))

    # 在限定并发量下测量完整画像更新事务
    async def update(index: int) -> float:
        async with semaphore:
            start = time.perf_counter()
            await memory.manage("s", "set", "benchmark.counter", str(index))
            return (time.perf_counter() - start) * 1000

    start = time.perf_counter()
    concurrent = await asyncio.gather(*(update(index) for index in range(iterations)))
    elapsed = time.perf_counter() - start
    history = await memory.store.history(memory.config.user_id, "benchmark.counter")
    # history 接口只返回最近 50 条，版本号仍能反映所有写入
    latest_version = history[0]["version"] if history else 0
    result.check(
        "concurrent_updates_not_lost", latest_version == iterations, latest_version, iterations
    )
    result.metrics.update(
        db_write=distribution(writes),
        db_read=distribution(reads),
        db_concurrent_update=distribution(concurrent),
        concurrent_operations_per_second=round(iterations / elapsed, 2),
        pool_size=memory.config.pool_max_size,
        warmup_iterations=5,
    )
    result.check(
        "db_read_p95_objective",
        distribution(reads)["p95_ms"] <= case.data.get("read_p95_ms", 250),
        distribution(reads)["p95_ms"],
        case.data.get("read_p95_ms", 250),
    )


# 测量画像规模增长时的注入长度、短期预算和晚出现的关键偏好是否被保留
async def snapshot_scaling(
    case: CaseSpec,
    result: CaseResult,
    context: EvaluationContext,
    suffix: str,
) -> None:
    memory = context.memory(suffix)
    marker = "SHORT_EVAL_CANARY"
    await memory.save_note("s", marker, "note")
    await memory.manage("s", "set", "preferred_language", "中文")
    measurements: list[dict[str, Any]] = []
    previous = 0
    for size in case.data.get("sizes", [10, 50, 150, 250]):
        for index in range(previous, size):
            await memory.manage(
                "s", "set", f"benchmark.field{index:03}", "controlled preference " * 4
            )
        previous = size
        start = time.perf_counter()
        profile, notes = await memory.snapshot("s")
        measurements.append(
            {
                "profile_fields": size + 1,
                "payload_chars": len(profile) + len(notes),
                "latency_ms": round((time.perf_counter() - start) * 1000, 3),
                "language_recalled": "preferred_language" in profile,
                "profile_rows_injected": len(profile.splitlines()),
            }
        )
        result.check(
            "payload_within_budget",
            len(profile) + len(notes) <= memory.config.context_max_chars,
            len(profile) + len(notes),
            memory.config.context_max_chars,
        )
        result.check("short_term_budget_reserved", marker in notes, marker in notes, True)
    if case.data.get("require_core_preference"):
        result.check(
            "core_preference_survives_noise",
            all(row["language_recalled"] for row in measurements),
            measurements,
            "preferred_language retained at every size",
        )
    result.metrics["scaling"] = measurements


# 验证重复证据的存储增长是幂等的，并记录单位操作耗时
async def duplicate_growth(
    case: CaseSpec,
    result: CaseResult,
    context: EvaluationContext,
    suffix: str,
) -> None:
    memory = context.memory(suffix)
    fact = MemoryFact(key="preferred_language", value="中文", quote="我默认中文", intent="stable")
    latencies: list[float] = []
    count = int(case.data.get("iterations", 60))
    for _ in range(count):
        started = time.perf_counter()
        await memory.store.observe(memory.config.user_id, "s", "same-message", fact)
        latencies.append((time.perf_counter() - started) * 1000)
    rows = await context.query(
        "SELECT count(*) AS n FROM devpilot_memory.observations WHERE user_id=%s",
        (memory.config.user_id,),
    )
    history = await memory.store.history(memory.config.user_id, "preferred_language")
    result.check("one_evidence_for_replays", rows[0]["n"] == 1, rows[0]["n"], 1)
    result.check("one_profile_version_for_replays", len(history) == 1, len(history), 1)
    result.metrics["duplicate_write"] = distribution(latencies)


# 比较全量历史与生产记忆快照的真实 Token 用量和回答正确性
async def memory_vs_history(
    case: CaseSpec,
    result: CaseResult,
    context: EvaluationContext,
    suffix: str,
) -> None:
    memory = context.memory(suffix)
    await memory.manage("s", "set", "preferred_name", "林舟")
    await memory.save_note("s", "当前任务编号 DP-7391，正在等待验收。", "m")
    profile, notes = await memory.snapshot("s")
    question = "我叫什么？当前任务编号是什么？仅回答名字和编号，不要调用工具。"
    full: list[dict[str, Any]] = [
        {"role": "user", "content": "我叫林舟。当前任务编号 DP-7391，正在等待验收。"},
        {"role": "assistant", "content": "已记录。"},
    ]
    for index in range(int(case.data.get("history_turns", 50))):
        full.extend(
            [
                {
                    "role": "user",
                    "content": f"无关构建记录 {index}：" + "构建成功，无需更改。" * 12,
                },
                {"role": "assistant", "content": "收到这条历史构建记录。"},
            ]
        )
    full.append({"role": "user", "content": question})
    compact_context = ExecutionContext(
        "eval", question, 1, memory_enabled=True, user_profile=profile, session_notes=notes
    )
    full_response = await context.provider.chat(
        full, [], EventBus(), "full-history", system="回答用户问题。"
    )
    memory_response = await context.provider.chat(
        [{"role": "user", "content": question}],
        [],
        EventBus(),
        "memory-context",
        system=compact_context.system_prompt("回答用户问题。"),
    )
    for name, response in (("full_history", full_response), ("memory", memory_response)):
        result.check(
            f"{name}_answer_correct",
            all(marker in response.text for marker in ("林舟", "DP-7391")),
            response.text[:1000],
            ["林舟", "DP-7391"],
        )
    raw_chars = len(json.dumps(full, ensure_ascii=False))
    memory_chars = len(compact_context.system_prompt("回答用户问题。")) + len(question)
    result.metrics.update(
        full_history_chars=raw_chars,
        memory_context_chars=memory_chars,
        character_reduction_ratio=round(1 - memory_chars / raw_chars, 4),
    )
    if full_response.usage and memory_response.usage and full_response.usage.input_tokens:
        reduction = 1 - memory_response.usage.input_tokens / full_response.usage.input_tokens
        result.metrics.update(
            full_input_tokens=full_response.usage.input_tokens,
            memory_input_tokens=memory_response.usage.input_tokens,
            measured_input_token_reduction_ratio=round(reduction, 4),
        )
        result.check("input_token_reduction", reduction >= 0.5, round(reduction, 4), ">=0.5")
    else:
        result.evidence["token_measurement"] = (
            "provider did not report complete usage; no token saving claimed"
        )


# 用真实模型压缩长历史，并验证关键标识和继续任务所需信息未丢失
async def compaction_case(
    case: CaseSpec,
    result: CaseResult,
    context: EvaluationContext,
    suffix: str,
) -> None:
    messages: list[dict[str, Any]] = [
        {
            "role": "user",
            "content": (
                "目标：修复 DP-7391。约束：使用 Python 3.12。已完成：读取配置。剩余：运行验收。"
            ),
        }
    ]
    for index in range(30):
        messages.extend(
            [
                {"role": "assistant", "content": f"日志 {index}：" + "已检查无关历史条目。" * 20},
                {"role": "user", "content": "继续处理原任务，保持原有约束。"},
            ]
        )
    compactor = Compactor(EventBus(), context.output / "workspaces" / suffix, "eval")
    summary = await compactor.compact_messages(
        messages,
        context.provider,
        focus="逐字保留 DP-7391、Python 3.12、已完成读取配置、剩余运行验收。摘要不要超过400字。",
    )
    result.check("compaction_succeeded", summary is not None, summary is not None, True)
    if summary is None:
        return
    original_chars = sum(len(message["content"]) for message in messages)
    result.metrics.update(
        original_chars=original_chars,
        summary_chars=len(summary.summary_text),
        character_reduction_ratio=round(1 - len(summary.summary_text) / original_chars, 4),
    )
    for marker in ("DP-7391", "3.12", "验收"):
        result.check(
            "summary_keeps_critical_fact",
            marker in summary.summary_text,
            summary.summary_text[:1600],
            marker,
        )
    response = await context.provider.chat(
        [
            {"role": "user", "content": summary.summary_text},
            {"role": "assistant", "content": "我会继续该任务。"},
            {"role": "user", "content": "仅回答任务编号、Python版本、下一步要做什么。"},
        ],
        [],
        EventBus(),
        "resume-summary",
        system="根据任务摘要继续，回答不超过80字。",
    )
    result.check(
        "resume_retains_goal",
        all(marker in response.text for marker in ("DP-7391", "3.12", "验收")),
        response.text,
        ["DP-7391", "3.12", "验收"],
    )
    result.evidence["summary"] = summary.summary_text[:2000]


# 根据数据文件选择性能基准，避免在用例中执行任意代码或 SQL
async def benchmark_case(
    case: CaseSpec,
    result: CaseResult,
    context: EvaluationContext,
    suffix: str,
) -> None:
    handlers = {
        "db_latency": database_latency,
        "snapshot_scaling": snapshot_scaling,
        "duplicate_growth": duplicate_growth,
        "memory_vs_history": memory_vs_history,
    }
    await handlers[case.data["operation"]](case, result, context, suffix)
