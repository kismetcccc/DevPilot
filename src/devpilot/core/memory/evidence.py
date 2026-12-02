from __future__ import annotations

import re
from collections.abc import Iterator

from devpilot.core.memory.models import MemoryFact

SECRET_PATTERN = re.compile(
    r"(?:api[_ -]?key|password|passwd|secret|token|密钥|密码|身份证|银行卡)"
    r"|\b(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9_]{15,})"
    r"|postgres(?:ql)?://",
    re.I,
)
_TEMPORARY = re.compile(
    r"这次|本次|此次|这回|当前任务|本轮|今天|暂时|临时|仅本|只在|"
    r"\b(?:this (?:time|task|session)|for now|temporar\w*|today|just this)\b",
    re.I,
)
_DURABLE = re.compile(
    r"以后|今后|默认|长期|一直|平时|习惯|记住|我喜欢|我偏好|我叫|我是|我的|通常|"
    r"\b(?:i (?:prefer|like|am|usually|always)|my (?:name|job|preferred)|"
    r"remember|default|from now on|usually|always)\b",
    re.I,
)
_CORRECTION = re.compile(
    r"改为|改成|更正|纠正|不再|以后|今后|从现在|"
    r"\b(?:from now on|instead|no longer|change|correct|actually)\b",
    re.I,
)
_NON_PERSONAL = re.compile(
    r"本项目|当前项目|这个项目|此项目|例如|举例|假设|假如|示例|引用|测试文本|字符串|"
    r"\b(?:this (?:project|repository)|example|suppose|hypothetical|quoted|literal)\b",
    re.I,
)
_THIRD_PARTY = re.compile(
    r"(?:我的|我(?:的一个|的一位)?)?(?:同事|朋友|老板|客户|同学|同伴|家人|哥哥|姐姐|弟弟|妹妹)|"
    r"(?:他|她|他们|她们)(?:喜欢|偏好|叫|的)|"
    r"\b(?:my (?:colleague|friend|boss|client|sibling)|he|she|they|another user)\b",
    re.I,
)
_OWN_SCOPE = re.compile(r"但(?:是)?我|而我|\bbut i\b", re.I)
_NEGATED = re.compile(
    r"不(?:喜欢|偏好|想用|再用|再使用|再喜欢|是我的|代表我)|不是我(?:本人|自己)?的|"
    r"\b(?:not my|(?:don't|do not) (?:like|prefer|use))\b",
    re.I,
)
_SENTENCE = re.compile(r"[。！？!?\n]|\.(?=\s|$)")
_CLAUSE = re.compile(r"[，,；;]|(?=但(?:是)?(?:这|本|我|仅|请|今|暂|用)|\bbut\b)", re.I)
_CODE = re.compile(r"```[\s\S]*?(?:```|$)|`[^`\n]*(?:`|$)")
_QUOTED = re.compile(r""""[^"\n]*"|'[^'\n]*'|“[^”\n]*”|‘[^’\n]*’""")
_LANGUAGES = {
    "中文": ("中文", "汉语", "chinese", "mandarin"),
    "English": ("英文", "英语", "english"),
}
_STYLES = {
    "简洁": ("简洁", "简短", "concise", "brief"),
    "详细": ("详细", "detailed"),
}


# 按分隔符生成保留原文坐标的完整片段，避免模型截取引用时丢失语境
def _parts(text: str, separator: re.Pattern[str]) -> Iterator[tuple[int, int]]:
    start = 0
    for boundary in separator.finditer(text):
        yield start, boundary.start()
        start = boundary.end()
    yield start, len(text)


# 判断证据是否落在代码或没有用户本人引入语的引用中
def _quoted_value(original: str, start: int, end: int, clause_start: int) -> bool:
    if any(match.start() <= start < match.end() for match in _CODE.finditer(original)):
        return True
    for match in _QUOTED.finditer(original):
        if (match.start() <= start and end <= match.end()) or (
            start <= match.start() and match.end() <= end
        ):
            return not bool(_DURABLE.search(original[clause_start : match.start()]))
    return False


# 只使用与引用和值重叠的原文子句，仍检查引用外的说话者和假设语境
def _scopes(fact: MemoryFact, original: str, aliases: tuple[str, ...]) -> Iterator[str]:
    for evidence in re.finditer(re.escape(fact.quote), original):
        for sentence_start, sentence_end in _parts(original, _SENTENCE):
            if sentence_end <= evidence.start() or sentence_start >= evidence.end():
                continue
            sentence = original[sentence_start:sentence_end]
            for local_start, local_end in _parts(sentence, _CLAUSE):
                start, end = sentence_start + local_start, sentence_start + local_end
                lower, upper = max(start, evidence.start()), min(end, evidence.end())
                if lower >= upper:
                    continue
                scope = original[start:end].strip()
                prefix = original[sentence_start:end]
                if _NON_PERSONAL.search(scope) or (
                    _NON_PERSONAL.search(prefix) and not _OWN_SCOPE.search(scope)
                ):
                    continue
                if _THIRD_PARTY.search(scope) or (
                    _THIRD_PARTY.search(prefix) and not _OWN_SCOPE.search(scope)
                ):
                    continue
                if _NEGATED.search(scope) or SECRET_PATTERN.search(scope):
                    continue
                value_spans = [
                    (lower + match.start(), lower + match.end())
                    for alias in aliases
                    for match in re.finditer(re.escape(alias), original[lower:upper], re.I)
                ]
                # 待确认候选同样需要可核对的值证据，不能只凭一个真实引用承载幻觉值
                if not value_spans:
                    continue
                if any(not _quoted_value(original, a, b, start) for a, b in value_spans):
                    yield scope


# 将模型提出的事实与原文局部证据核对，非个人内容不进入候选或正式画像
def validate_evidence(fact: MemoryFact, original: str) -> MemoryFact | None:
    if fact.quote not in original or SECRET_PATTERN.search(f"{fact.key} {fact.value} {fact.quote}"):
        return None
    if fact.key == "response_style" and any(
        fact.value.casefold() in aliases for aliases in _LANGUAGES.values()
    ):
        return None
    aliases: tuple[str, ...] = (fact.value.casefold(),)
    mappings = {
        "preferred_language": _LANGUAGES,
        "response_style": _STYLES,
    }
    if fact.key in mappings:
        for canonical, known_aliases in mappings[fact.key].items():
            if fact.value.casefold() in known_aliases:
                fact = fact.model_copy(update={"value": canonical})
                aliases = known_aliases
                break
    candidates = []
    for scope in _scopes(fact, original, aliases):
        intent = fact.intent
        if _TEMPORARY.search(scope) or intent == "temporary":
            intent = "temporary"
        elif intent in ("stable", "correction"):
            if not _DURABLE.search(scope) or (
                intent == "correction" and not _CORRECTION.search(scope)
            ):
                intent = "inferred"
            elif _CORRECTION.search(scope):
                intent = "correction"
        candidates.append(fact.model_copy(update={"quote": scope, "intent": intent}))
    if not candidates:
        return None
    # 同值重复出现时优先保留可信的长期证据；明确临时事实的候选均已限制为临时
    priority = {"stable": 0, "correction": 0, "inferred": 1, "temporary": 2}
    return min(candidates, key=lambda candidate: priority[candidate.intent])
