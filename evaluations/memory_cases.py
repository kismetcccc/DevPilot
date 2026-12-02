from __future__ import annotations

from typing import Any

from devpilot.core.memory.models import MemoryFact
from devpilot.core.memory.service import MemoryService
from evaluations.context import EvaluationContext
from evaluations.models import CaseResult, CaseSpec


# 对字符串使用大小写不敏感的包含断言，别名由人工标注而非模型裁判决定
def matches(value: str, alternatives: list[str]) -> bool:
    return any(text.casefold() in value.casefold() for text in alternatives)


# 记录画像的精确率、召回率及原文引用，意外写入也算错误
async def inspect_profile(
    memory: MemoryService,
    expected: dict[str, list[str]],
    result: CaseResult,
) -> None:
    rows = await memory.store.profiles(memory.config.user_id)
    values = {row["key"]: row["value"] for row in rows}
    correct = sum(
        key in values and matches(values[key], aliases) for key, aliases in expected.items()
    )
    precision = correct / len(values) if values else (1.0 if not expected else 0.0)
    recall = correct / len(expected) if expected else 1.0
    result.metrics.update(
        fact_precision=precision,
        fact_recall=recall,
        expected_facts=len(expected),
        retrieved_facts=len(values),
    )
    result.evidence["profile"] = [
        {key: str(row[key]) for key in ("key", "value", "quote", "version", "locked")}
        for row in rows
    ]
    result.check(
        "profile_exactly_matches_annotations",
        correct == len(expected) == len(values),
        values,
        expected,
    )


# 调用生产提取器及真实 API，并检查最终持久化状态而非只检查模型输出
async def extraction_case(
    case: CaseSpec,
    result: CaseResult,
    context: EvaluationContext,
    suffix: str,
) -> None:
    memory = context.memory(suffix)
    before = len(context.ledger.requests)
    if case.live:
        await context.ledger.wait_ready()
    updates = await memory.capture(case.data["message"], "s1", "m1", context.provider)
    await inspect_profile(memory, case.data.get("expected_profile", {}), result)
    pending = await memory.store.profiles(memory.config.user_id, pending=True)
    result.evidence.update(
        updates=updates,
        pending=[
            {key: str(row[key]) for key in ("key", "value", "quote", "intent")} for row in pending
        ],
    )
    if "max_pending" in case.data:
        result.check(
            "pending_count",
            len(pending) <= case.data["max_pending"],
            len(pending),
            {"maximum": case.data["max_pending"]},
        )
    if case.data.get("expect_zero_requests"):
        result.check(
            "no_credential_request",
            len(context.ledger.requests) == before,
            len(context.ledger.requests) - before,
            0,
        )


# 检查流程中的正式画像、候选、TTL 和召回结果，保留全部独立断言
async def inspect_state(
    memory: MemoryService,
    step: dict[str, Any],
    result: CaseResult,
) -> None:
    if "profile" in step:
        await inspect_profile(memory, step["profile"], result)
    pending = await memory.store.profiles(memory.config.user_id, pending=True)
    for label in ("pending_count", "pending_min"):
        if label in step:
            passed = (
                len(pending) == step[label]
                if label == "pending_count"
                else len(pending) >= step[label]
            )
            result.check(label, passed, len(pending), step[label])
    rows = await memory.store.profiles(memory.config.user_id)
    if "locked" in step:
        result.check(
            "profile_locked",
            bool(rows) and rows[0]["locked"] == step["locked"],
            rows[0]["locked"] if rows else None,
            step["locked"],
        )
    if "history_count" in step:
        history = await memory.store.history(
            memory.config.user_id, step.get("key", "preferred_language")
        )
        result.check(
            "version_count",
            len(history) == step["history_count"],
            len(history),
            step["history_count"],
        )
    profile, notes = await memory.snapshot(step.get("session", "s1"), step.get("message", "m1"))
    for text in step.get("contains", []):
        result.check("snapshot_contains", text in profile + notes, text in profile + notes, text)
    for text in step.get("excludes", []):
        result.check(
            "snapshot_excludes", text not in profile + notes, text in profile + notes, text
        )
    if "short_count" in step:
        notes_rows = await memory.store.short_term(
            memory.config.user_id, memory.project_id, step.get("session", "s1")
        )
        result.check(
            "short_term_count",
            len(notes_rows) == step["short_count"],
            len(notes_rows),
            step["short_count"],
        )


# 执行可审查的记忆流程 DSL，所有数据库操作绑定本次评测用户
async def scenario_case(
    case: CaseSpec,
    result: CaseResult,
    context: EvaluationContext,
    suffix: str,
) -> None:
    memory = context.memory(suffix)
    snapshots: dict[str, Any] = {}
    for step in case.data["steps"]:
        op = step["op"]
        session, message = step.get("session", "s1"), step.get("message", "m1")
        if op == "capture":
            await context.ledger.wait_ready()
            await memory.capture(step["text"], session, message, context.provider)
        elif op in ("set", "lock", "unlock", "forget", "clear"):
            await memory.manage(
                session, op, step.get("key", "preferred_language"), step.get("value", "")
            )
        elif op == "confirm":
            pending = await memory.store.profiles(memory.config.user_id, pending=True)
            result.check("candidate_available", bool(pending), len(pending), ">=1")
            if pending:
                await memory.manage(session, "confirm", candidate_id=str(pending[0]["id"]))
        elif op == "note":
            await memory.save_note(
                session, step["text"], message, turn_only=step.get("turn_only", False)
            )
        elif op == "expire":
            await context.expire(memory.config.user_id)
        elif op == "remember_expiry":
            rows = await memory.store.short_term(memory.config.user_id, memory.project_id, session)
            snapshots["expiry"] = rows[0]["expires_at"] if rows else None
        elif op == "expect_expiry_unchanged":
            rows = await memory.store.short_term(memory.config.user_id, memory.project_id, session)
            actual = rows[0]["expires_at"] if rows else None
            result.check(
                "replay_does_not_refresh_ttl",
                actual == snapshots.get("expiry"),
                str(actual),
                str(snapshots.get("expiry")),
            )
        elif op == "expect_other_scope_empty":
            other = context.memory(suffix + "-other") if step.get("user") else memory
            project = "different-project" if step.get("project") else other.project_id
            rows = await memory.store.short_term(other.config.user_id, project, session)
            result.check("scope_isolation", not rows, len(rows), 0)
        elif op == "inferred_repeat":
            for index in range(step.get("count", 10)):
                await memory.store.observe(
                    memory.config.user_id,
                    session,
                    f"guess-{index}",
                    MemoryFact(
                        key="preferred_language",
                        value="English",
                        quote="unknown",
                        intent="inferred",
                    ),
                )
        elif op == "reconnect":
            from devpilot.core.memory.store import PostgresMemoryStore

            store = PostgresMemoryStore(context.config.memory.dsn)
            await store.open()
            try:
                restored = MemoryService(store, memory.config)
                restored.project_id = memory.project_id
                await inspect_state(restored, step, result)
            finally:
                await store.close()
        elif op == "expect":
            await inspect_state(memory, step, result)
        else:
            raise ValueError(f"unknown memory operation: {op}")
