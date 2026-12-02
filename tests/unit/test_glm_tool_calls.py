from __future__ import annotations

import json
from unittest.mock import AsyncMock

import httpx
import pytest

from devpilot.core.context import ExecutionContext
from devpilot.core.events.bus import EventBus
from devpilot.core.llm.glm_tool_calls import parse_glm_tool_calls
from devpilot.core.llm.openai_provider import OpenAICompatibleProvider
from devpilot.core.loop import AgentLoop
from devpilot.core.permissions.manager import PermissionManager
from devpilot.core.permissions.policy import PermissionDecision, ToolPolicy
from devpilot.core.tools.registry import ToolRegistry
from tests.unit.test_loop import _EchoTool, _events

SCHEMAS: list[dict[str, object]] = [
    {
        "name": "echo",
        "input_schema": {
            "type": "object",
            "properties": {"msg": {"type": "string"}},
            "required": ["msg"],
        },
    }
]
RAW = "echo<arg_key>msg</arg_key><arg_value>safe</arg_value></tool_call>"


@pytest.mark.parametrize("prefix", ["", "<tool_call>"])
# 功能：验证已出现的 GLM 原生工具协议能完整转换，并保留字符串字面值
# 设计：覆盖开头标记被网关吞掉和完整标记两种真实形式，不在解析器里执行任何工具
def test_glm_complete_calls_are_decoded(prefix: str) -> None:
    calls = parse_glm_tool_calls(prefix + RAW, SCHEMAS)
    assert len(calls) == 1 and calls[0].name == "echo"
    assert calls[0].input == {"msg": "safe"}
    assert parse_glm_tool_calls(RAW.replace("safe", "true"), SCHEMAS)[0].input == {"msg": "true"}


@pytest.mark.parametrize(
    "text",
    [
        "示例：" + RAW,
        "```\n" + RAW + "\n```",
        RAW + " done",
        RAW[:-1],
        RAW.replace("echo<", "unknown<", 1),
        RAW.replace("msg</", "unknown</", 1),
        "<tool_call>echo</tool_call>",
        RAW.replace(
            "</tool_call>", "<arg_key>msg</arg_key><arg_value>other</arg_value></tool_call>"
        ),
        RAW + "unknown</tool_call>",
    ],
)
# 功能：验证说明文字、代码块、截断、未知工具、未知参数和重复参数不能被转换执行
# 设计：在同一合法调用上逐个引入歧义，要求整段失败而不是执行合法的前半部分
def test_ambiguous_or_unregistered_markup_is_rejected(text: str) -> None:
    assert parse_glm_tool_calls(text, SCHEMAS) == []


# 功能：验证非字符串参数按声明类型解码，错误类型不能静默转换
# 设计：将参数声明为整数后分别输入整数、布尔和引号字符串，避免 bool 被当作 int
def test_glm_argument_types_follow_schema() -> None:
    schemas: list[dict[str, object]] = [
        {
            "name": "echo",
            "input_schema": {
                "properties": {"msg": {"type": "integer"}},
                "required": ["msg"],
            },
        }
    ]
    assert parse_glm_tool_calls(RAW.replace("safe", "42"), schemas)[0].input == {"msg": 42}
    for invalid in ("true", '"42"', "NaN", "Infinity"):
        assert parse_glm_tool_calls(RAW.replace("safe", invalid), schemas) == []


@pytest.mark.parametrize(
    ("model", "finish", "goal", "expected_calls"),
    [
        ("glm-4.7-flash", "stop", "使用工具回显 safe", 1),
        ("other-model", "stop", "使用工具回显 safe", 0),
        ("glm-4.7-flash", "length", "使用工具回显 safe", 0),
        ("glm-4.7-flash", "stop", "解释 <arg_key> 示例", 0),
        ("glm-4.7-flash", "stop", "解释 <tool_call> 示例", 0),
        ("glm-4.7-flash", "stop", "解释 </tool_call> 示例", 0),
        ("glm-4.7-flash", "stop", "解释 </arg_key> 示例", 0),
    ],
)
# 功能：验证兼容仅应用于完整 GLM 响应，其他模型、输出截断和用户讲解标记保持文本
# 设计：从实际 SSE 解析入口测试条件，防止单独解析器通过但生产调用边界失效
async def test_provider_limits_legacy_decoding(
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    finish: str,
    goal: str,
    expected_calls: int,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.test/v1")

    # 返回拆成两个文本分片的原生调用，验证恢复在完整流结束后才发生
    def handler(request: httpx.Request) -> httpx.Response:
        chunks = [
            {"choices": [{"delta": {"content": RAW[:12]}}]},
            {"choices": [{"delta": {"content": RAW[12:]}, "finish_reason": finish}]},
        ]
        return httpx.Response(200, text="".join("data: " + json.dumps(c) + "\n\n" for c in chunks))

    provider = OpenAICompatibleProvider(model, httpx.MockTransport(handler))
    response = await provider.chat(
        [
            {"role": "user", "content": goal},
        ],
        SCHEMAS,
        EventBus(),
        "r",
    )
    assert len(response.tool_calls) == expected_calls
    assert response.text == ("" if expected_calls else RAW)


# 功能：验证恢复的原生调用仍须经过生产权限检查，被拒绝后不能执行工具
# 设计：运行真实适配器、循环与权限管理器，仅模拟 HTTP 和工具实现，检查实际执行次数为零
async def test_recovered_call_cannot_bypass_permissions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.test/v1")
    attempted = 0

    # 首轮返回原生工具调用，第二轮确认权限拒绝工具结果确实进入后续请求
    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempted
        attempted += 1
        body = json.loads(request.content)
        if attempted == 2:
            assert body["messages"][-1]["role"] == "tool"
            assert "Permission denied" in body["messages"][-1]["content"]
        chunk = {
            "choices": [
                {"delta": {"content": RAW if attempted == 1 else "denied"}, "finish_reason": "stop"}
            ]
        }
        return httpx.Response(200, text="data: " + json.dumps(chunk) + "\n\n")

    tool = _EchoTool()
    tool.invoke = AsyncMock()
    registry = ToolRegistry()
    registry.register(tool)
    bus = EventBus()
    events = await _events(bus)
    manager = PermissionManager({"echo": ToolPolicy(PermissionDecision.DENY)})
    loop = AgentLoop(
        OpenAICompatibleProvider("glm-4.7-flash", httpx.MockTransport(handler)),
        registry,
        bus,
        permission_manager=manager,
    )
    context = ExecutionContext("r", "回显 safe", 4)
    await loop.run(context)
    assert context.status == "success" and context.result == "denied"
    tool.invoke.assert_not_awaited()
    assert any(getattr(event, "error_class", "") == "permission_denied" for event in events)
