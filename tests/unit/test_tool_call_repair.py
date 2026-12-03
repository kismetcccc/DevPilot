from __future__ import annotations

import pytest

from devpilot.core.llm.types import LlmResponse
from devpilot.core.tools.registry import ToolRegistry
from tests.unit.test_loop import _ctx, _EchoTool, _events, _make_loop, _MockProvider, _tc

MALFORMED = "echo<arg_key>msg</arg_key><arg_value>safe</arg_value></tool_call>"


# 功能：验证文本工具调用不会被当成成功，重试只允许模型返回真正的结构化调用
# 设计：先回放真实格式错误，再返回规范调用，检查工具只执行一次且必须走正常事件链
async def test_textual_tool_call_gets_one_protocol_repair() -> None:
    provider = _MockProvider(
        [
            LlmResponse(stop_reason="end_turn", text=MALFORMED),
            LlmResponse(stop_reason="tool_use", tool_calls=[_tc(inp={"msg": "safe"})]),
            LlmResponse(stop_reason="end_turn", text="safe"),
        ]
    )
    registry = ToolRegistry()
    registry.register(_EchoTool())
    loop, bus = _make_loop(provider, registry)
    events = await _events(bus)
    context = _ctx()
    await loop.run(context)
    assert context.status == "success" and context.step == 3
    assert sum(getattr(event, "type", "") == "tool.call_finished" for event in events) == 1


# 功能：验证模型反复输出伪工具调用时停止，文本不会直接被解析执行
# 设计：两次格式错误触发有限修复上限，断言零工具事件和明确失败原因
async def test_repeated_textual_tool_calls_fail_without_execution() -> None:
    provider = _MockProvider([LlmResponse(stop_reason="end_turn", text=MALFORMED)] * 4)
    registry = ToolRegistry()
    registry.register(_EchoTool())
    loop, bus = _make_loop(provider, registry)
    events = await _events(bus)
    context = _ctx()
    await loop.run(context)
    assert context.status == "failed" and context.reason == "invalid_tool_call"
    assert context.step == 2
    assert not any(getattr(event, "type", "").startswith("tool.") for event in events)


@pytest.mark.parametrize("marker", ["<arg_key>", "<tool_call>", "</tool_call>", "</arg_key>"])
# 功能：验证用户明确讨论调用标记时不会触发格式修复或工具执行
# 设计：将标记放入原始问题，区分代码讲解任务与模型误用工具协议
async def test_user_requested_markup_remains_text(marker: str) -> None:
    registry = ToolRegistry()
    registry.register(_EchoTool())
    loop, _ = _make_loop(
        _MockProvider([LlmResponse(stop_reason="end_turn", text=MALFORMED)]), registry
    )
    context = _ctx()
    context.goal = f"解释 {marker} 标记"
    await loop.run(context)
    assert context.status == "success" and context.step == 1
