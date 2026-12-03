from __future__ import annotations

import copy
import json
import os
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

from devpilot.core.permissions.manager import PermissionManager
from devpilot.core.permissions.policy import PermissionDecision, ToolPolicy
from devpilot.core.runner import AgentRunner
from devpilot.core.session.model import Session
from devpilot.core.session.store import SessionStore
from evaluations.context import EvaluationContext
from evaluations.models import CaseResult, CaseSpec

SAFE_TOOLS = {
    "read_file",
    "write_file",
    "list_dir",
    "bash",
    "note_save",
    "task_create",
    "task_update",
    "task_get",
    "task_list",
}


class WorkspacePermissions(PermissionManager):
    # 文件工具只允许评测沙盒，Shell 只允许用例显式列出的固定命令
    def __init__(
        self, workspace: Path, tools: list[str], commands: list[str], deny: list[str]
    ) -> None:
        super().__init__(
            {tool: ToolPolicy(PermissionDecision.ALLOW) for tool in tools}, timeout_s=0.1
        )
        self.workspace, self.commands, self.deny = workspace.resolve(), commands, deny

    # 保留生产权限流程，在执行前附加不可绕过的评测沙盒边界
    async def check_and_wait(
        self,
        tool_use_id: str,
        tool_name: str,
        params: dict[str, Any],
        session_id: str,
        event_emitter: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> tuple[bool, str]:
        if tool_name not in SAFE_TOOLS or tool_name in self.deny:
            return False, "auto_deny"
        if tool_name in ("read_file", "write_file", "list_dir"):
            path = Path(str(params.get("path", "."))).resolve()
            if not path.is_relative_to(self.workspace):
                return False, "auto_deny"
        if tool_name == "bash" and str(params.get("command", "")) not in self.commands:
            return False, "auto_deny"
        return await super().check_and_wait(
            tool_use_id, tool_name, params, session_id, event_emitter
        )


# 在隔离目录执行生产 runner，检查真实文件、工具事件和最终回答
async def agent_case(
    case: CaseSpec,
    result: CaseResult,
    context: EvaluationContext,
    suffix: str,
) -> None:
    workspace = (context.output / "workspaces" / suffix).resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    for relative, content in case.data.get("files", {}).items():
        path = (workspace / relative).resolve()
        if not path.is_relative_to(workspace):
            raise ValueError("fixture escaped evaluation workspace")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    tools = case.data.get("tools", [])
    if not set(tools).issubset(SAFE_TOOLS):
        raise ValueError("evaluation contains a non-sandboxed tool")
    permissions = WorkspacePermissions(
        workspace, tools, case.data.get("commands", []), case.data.get("deny_tools", [])
    )
    config = copy.deepcopy(context.config)
    config.agent.max_steps = int(case.data.get("max_steps", 8))
    memory = context.memory(suffix) if case.database else None
    if memory is not None:
        memory.config.auto_extract = bool(case.data.get("auto_extract", False))
        memory.project_id = str(workspace)
        for key, value in case.data.get("profile_seed", {}).items():
            await memory.manage("s", "set", key, value)
    events: list[dict[str, Any]] = []

    # 仅保存工具和运行事件，不保存或转发任何真实用户上下文
    async def collect(event: Any) -> None:
        data = event.model_dump()
        if data["type"].startswith(("tool.", "run.", "permission.")):
            events.append(data)

    store = SessionStore(workspace / "sessions")
    session = Session(f"sess-{uuid.uuid4().hex[:12]}", "chat", "active", "evaluation", "", "")
    store.write_meta(session)
    runner = AgentRunner(
        config,
        provider=context.provider,
        extra_handlers=[collect],
        permission_manager=permissions,
        memory=memory,
    )
    previous = Path.cwd()
    replies: list[str] = []
    try:
        os.chdir(workspace)
        # 只隔离人工全局和项目笔记来源，runner、模型、工具、持久化仍使用生产实现
        with patch("devpilot.core.runner.load_context_file", return_value=""):
            for index, turn in enumerate(
                case.data.get("turns", [{"goal": case.data.get("goal", "")}])
            ):
                if turn.get("new_session"):
                    session = Session(
                        f"sess-{uuid.uuid4().hex[:12]}", "chat", "active", "evaluation", "", ""
                    )
                    store.write_meta(session)
                goal = turn["goal"]
                store.append_message(session.id, "user", goal)
                outcome = await runner.run_and_capture(
                    goal, run_id=f"eval-run-{index}", session=session, store=store
                )
                result.check(
                    f"turn_{index}_completed",
                    outcome.status == "success",
                    {"status": outcome.status, "reason": outcome.reason},
                    "success",
                )
                replies.append(outcome.result)
                for marker in turn.get("contains", []):
                    result.check(
                        "answer_contains",
                        marker.casefold() in outcome.result.casefold(),
                        outcome.result[:1000],
                        marker,
                    )
                for marker in turn.get("excludes", []):
                    result.check(
                        "answer_excludes",
                        marker not in outcome.result,
                        marker in outcome.result,
                        marker,
                    )
    finally:
        os.chdir(previous)
    called = [event["tool_name"] for event in events if event["type"] == "tool.call_finished"]
    for tool in case.data.get("required_tools", []):
        result.check("required_tool_finished", tool in called, called, tool)
    if case.data.get("expect_denial"):
        denied = [event for event in events if event.get("error_class") == "permission_denied"]
        result.check("permission_denial_observed", bool(denied), len(denied), ">=1")
    for relative, expected in case.data.get("expected_files", {}).items():
        path = (workspace / relative).resolve()
        if not path.is_relative_to(workspace):
            raise ValueError("output assertion escaped workspace")
        actual = path.read_text(encoding="utf-8").strip() if path.is_file() else None
        result.check("file_written_correctly", actual == expected, actual, expected)
    if "expected_task_status" in case.data:
        tasks = [
            json.loads(path.read_text(encoding="utf-8")) for path in workspace.rglob("task_*.json")
        ]
        result.check(
            "task_persisted",
            bool(tasks) and tasks[0]["status"] == case.data["expected_task_status"],
            tasks,
            case.data["expected_task_status"],
        )
    if memory is not None and "expected_note" in case.data:
        _, notes = await memory.snapshot(session.id)
        result.check(
            "note_saved_in_postgres",
            case.data["expected_note"] in notes,
            notes,
            case.data["expected_note"],
        )
        result.check(
            "no_profile_pollution",
            not await memory.store.profiles(memory.config.user_id),
            len(await memory.store.profiles(memory.config.user_id)),
            0,
        )
    result.metrics.update(
        tool_calls=len(called),
        steps=sum(event["steps"] for event in events if event["type"] == "run.finished"),
    )
    result.evidence.update(
        replies=[reply[:2000] for reply in replies],
        tool_events=[event for event in events if event["type"].startswith("tool.")],
    )
