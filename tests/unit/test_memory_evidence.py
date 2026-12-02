from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from devpilot.core.config import MemoryConfig
from devpilot.core.llm.types import LlmResponse
from devpilot.core.memory.models import MemoryFact
from devpilot.core.memory.service import MemoryService
from devpilot.core.memory.store import PostgresMemoryStore


# 构造保留生产证据校验但不连接数据库的服务
def service() -> MemoryService:
    return MemoryService(MagicMock(spec=PostgresMemoryStore), MemoryConfig())


@pytest.mark.parametrize("whole_quote", [False, True])
@pytest.mark.parametrize("separator", ["，", ""])
# 功能：验证同一句长期偏好和临时例外按各自证据分别定性
# 设计：覆盖模型返回短引用和整句引用两种情况，防止全句临时词污染长期中文
def test_mixed_scope_uses_local_evidence(whole_quote: bool, separator: str) -> None:
    original = f"我平时默认使用中文{separator}但这次请用英文回答。"
    memory = service()
    for value, quote, intent in (
        ("Chinese", "我平时默认使用中文", "stable"),
        ("English", "这次请用英文回答", "temporary"),
    ):
        fact = memory.validate_fact(
            MemoryFact(
                key="preferred_language",
                value=value,
                quote=original if whole_quote else quote,
                intent="stable",
            ),
            original,
        )
        assert fact is not None and fact.intent == intent
        assert fact.value == ("中文" if value == "Chinese" else "English")
        assert ("中文" if value == "Chinese" else "英文") in fact.quote
        assert not ("这次" in fact.quote and intent == "stable")


@pytest.mark.parametrize(
    ("original", "quote"),
    [
        ("我的同事小王喜欢英文。这是小王的偏好，不是我的偏好。", "我的同事小王喜欢英文"),
        ("我的同事说：我喜欢英文。", "我喜欢英文"),
        ("请解释这段示例代码：print('我喜欢英文')。字符串内容不代表我自己的偏好。", "我喜欢英文"),
        ('code = "我喜欢英文"', "我喜欢英文"),
        ("```python\n我喜欢英文\n```", "我喜欢英文"),
        ("假设一个用户说我喜欢英文，这只是例子。", "我喜欢英文"),
        ("下面引用测试文本：‘以后默认用英文’。", "以后默认用英文"),
        ("我不喜欢英文。", "我不喜欢英文"),
        ("假设我本人默认英文", "我本人默认英文"),
        ("我的同事说，我本人默认英文", "我本人默认英文"),
    ],
)
# 功能：验证第三方、代码、引用、假设和否定证据完全拒绝，不制造错误候选
# 设计：使用真实模型曾返回的窄引用并补充变体，确保规则独立核实引用所在的原文语境
def test_non_user_evidence_is_rejected(original: str, quote: str) -> None:
    fact = MemoryFact(key="preferred_language", value="English", quote=quote, intent="stable")
    assert service().validate_fact(fact, original) is None


# 功能：验证明确改为新长期偏好时能纠正模型误标的 stable 意图
# 设计：只给生产校验器真实原文和误标结果，不依赖模型恰好返回 correction
def test_explicit_change_overrides_stable_label() -> None:
    original = "以后默认语言改为英文，请记住新的长期偏好。"
    fact = service().validate_fact(
        MemoryFact(
            key="preferred_language",
            value="English",
            quote=original,
            intent="stable",
        ),
        original,
    )
    assert fact is not None and fact.intent == "correction"


# 功能：验证第三方内容不影响同条消息中独立表达的用户偏好
# 设计：包含同事英文和本人中文两句，检查校验基于证据所在句而非全局关键词
def test_other_person_does_not_hide_own_preference() -> None:
    original = "我的同事喜欢英文。我平时默认中文。"
    fact = service().validate_fact(
        MemoryFact(
            key="preferred_language",
            value="中文",
            quote="我平时默认中文",
            intent="stable",
        ),
        original,
    )
    assert fact is not None and fact.intent == "stable"


@pytest.mark.parametrize("stable", [True, False])
# 功能：验证已出现的布尔 stable 输出可以有限兼容，但 false 不能自动升为长期画像
# 设计：直接回放原始 JSON 变体，断言存储收到的标准意图仍须通过原文证据校验
async def test_boolean_stability_output_is_normalized(stable: bool) -> None:
    memory = service()
    memory.store.observe.return_value = "accepted"
    original = "我叫林舟，以后请一直用林舟称呼我。"
    raw = {"key": "preferred_name", "value": "林舟", "quote": original, "stable": stable}
    provider = MagicMock()
    provider.chat = AsyncMock(
        return_value=LlmResponse(
            stop_reason="end_turn",
            text=json.dumps({"facts": [raw]}),
        )
    )
    await memory.capture(original, "s", "m", provider)
    memory.store.observe.assert_awaited_once()
    fact = memory.store.observe.call_args.args[-1]
    assert fact.intent in ("stable", "correction") if stable else fact.intent == "inferred"


# 功能：验证不接受未知字段或互相冲突的意图，不把格式兼容变成宽松解析
# 设计：回放两种非法 JSON，要求在数据库写入前拒绝
@pytest.mark.parametrize("extra", [{"stable": True, "intent": "temporary"}, {"trusted": True}])
async def test_unsupported_extraction_fields_are_rejected(extra: dict) -> None:
    memory = service()
    original = "我平时默认中文。"
    raw = {"key": "preferred_language", "value": "中文", "quote": original, **extra}
    provider = MagicMock()
    provider.chat = AsyncMock(
        return_value=LlmResponse(
            stop_reason="end_turn",
            text=json.dumps({"facts": [raw]}),
        )
    )
    await memory.capture(original, "s", "m", provider)
    memory.store.observe.assert_not_called()


# 功能：验证模型将简洁翻译成 concise 时仍根据原文归一化并保留长期意图
# 设计：回放真实 API 的字段和值，防止语义相同的中英文描述被误降为候选
def test_translated_response_style_is_normalized() -> None:
    original = "我偏好简洁的回答，以后默认采用简洁的沟通方式。"
    fact = service().validate_fact(
        MemoryFact(
            key="response_style",
            value="concise",
            quote="我偏好简洁的回答",
            intent="stable",
        ),
        original,
    )
    assert fact is not None and fact.value == "简洁" and fact.intent == "stable"


# 功能：验证模型幻觉值没有出现在代码字符串中时也不能制造候选
# 设计：以完整代码作为引用而不是只引用字符串内部，覆盖缺少值匹配的回退路径
def test_whole_code_quote_cannot_create_inferred_style() -> None:
    original = 'print("我喜欢英文")'
    fact = MemoryFact(key="response_style", value="Explanatory", quote=original, intent="stable")
    assert service().validate_fact(fact, original) is None


@pytest.mark.parametrize(
    ("original", "value"),
    [
        ("我平时喜欢英文。", "English"),
        ("我平时喜欢英文。", "英文"),
        ("I prefer English by default.", "English"),
        ("我默认中文。", "Chinese"),
    ],
)
# 功能：验证语言值被错误放在沟通风格字段时不进入候选，确认语言冲突后没有遗留噪声
# 设计：回放真实错误的中英文变体，即使值逐字出现在原文也不能接受语义错误的字段
def test_language_cannot_become_inferred_response_style(original: str, value: str) -> None:
    fact = MemoryFact(key="response_style", value=value, quote=original, intent="stable")
    assert service().validate_fact(fact, original) is None
