from __future__ import annotations

import json
import math
import re
import uuid
from typing import Any

from devpilot.core.llm.types import ToolCallBlock

# 协议来源：https://huggingface.co/zai-org/GLM-4.7/blob/main/chat_template.jinja
_HEADER = re.compile(r"(?:<tool_call>\s*)?([A-Za-z_][\w.-]*)\s*")
_ARGUMENT = re.compile(r"<arg_key>([^<]+)</arg_key>\s*<arg_value>([\s\S]*?)</arg_value>\s*")
_END = "</tool_call>"
_TYPES: dict[str, tuple[type, ...]] = {
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "array": (list,),
    "object": (dict,),
    "null": (type(None),),
}


# 用户主动讨论原生标记时禁止兼容解码或协议修复，避免将示例变为真实调用
def contains_tool_markup(text: str) -> bool:
    return any(
        marker in text
        for marker in (
            "<tool_call>",
            "</tool_call>",
            "<arg_key>",
            "</arg_key>",
        )
    )


# 严格按工具声明读取标量或 JSON，字符串保持原样，不猜测或执行参数内容
def _value(raw: str, specification: dict[str, Any]) -> Any:
    kind = specification.get("type")
    if kind == "string":
        return raw
    if kind not in _TYPES:
        raise ValueError("unsupported legacy parameter type")
    value = json.loads(raw)
    if type(value) not in _TYPES[kind] or (isinstance(value, float) and not math.isfinite(value)):
        raise ValueError("legacy parameter type mismatch")
    return value


# 将完整 GLM 原生调用转换为统一工具块，任何歧义或非协议文字都使整段转换失败
def parse_glm_tool_calls(text: str, schemas: list[dict[str, object]]) -> list[ToolCallBlock]:
    if len(text) > 65536:
        return []
    definitions = {str(schema["name"]): schema["input_schema"] for schema in schemas}
    remaining = text.strip()
    calls: list[ToolCallBlock] = []
    while remaining:
        header = _HEADER.match(remaining)
        if header is None or len(calls) >= 32:
            return []
        name = header.group(1)
        schema = definitions.get(name)
        if not isinstance(schema, dict):
            return []
        end = remaining.find(_END, header.end())
        if end < 0:
            return []
        body = remaining[header.end() : end].strip()
        properties = schema.get("properties", {})
        if not isinstance(properties, dict):
            return []
        arguments: dict[str, object] = {}
        while body:
            argument = _ARGUMENT.match(body)
            if argument is None:
                return []
            key, raw = argument.groups()
            specification = properties.get(key)
            if key in arguments or not isinstance(specification, dict):
                return []
            if any(marker in raw for marker in ("<arg_key>", "<arg_value>", "</tool_call>")):
                return []
            try:
                value = _value(raw, specification)
            except (TypeError, ValueError):
                return []
            if "enum" in specification and value not in specification["enum"]:
                return []
            arguments[key] = value
            body = body[argument.end() :].lstrip()
        required = schema.get("required", [])
        if not isinstance(required, list) or not all(key in arguments for key in required):
            return []
        calls.append(ToolCallBlock(f"glm_{uuid.uuid4().hex}", name, arguments))
        remaining = remaining[end + len(_END) :].lstrip()
    return calls
