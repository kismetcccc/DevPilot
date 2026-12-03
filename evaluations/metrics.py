from __future__ import annotations

import re
from typing import Any


# 以线性插值计算分位数，明确样本量，避免把少量样本当成稳定性能结论
def distribution(samples: list[float]) -> dict[str, Any]:
    if not samples:
        return {"n": 0, "p50_ms": None, "p95_ms": None, "mean_ms": None, "max_ms": None}
    values = sorted(samples)

    # 在线性相邻样本之间插值
    def percentile(fraction: float) -> float:
        offset = (len(values) - 1) * fraction
        lower = int(offset)
        upper = min(lower + 1, len(values) - 1)
        return round(values[lower] + (values[upper] - values[lower]) * (offset - lower), 3)

    return {
        "n": len(values),
        "p50_ms": percentile(0.5),
        "p95_ms": percentile(0.95),
        "mean_ms": round(sum(values) / len(values), 3),
        "max_ms": round(values[-1], 3),
    }


class Redactor:
    # 仅保存脱敏所需的字面值，报告不保存原始环境变量或连接串
    def __init__(self, secrets: list[str]) -> None:
        self._secrets = sorted(
            {value for value in secrets if len(value) >= 8}, key=len, reverse=True
        )

    # 同时清理配置中的真实凭据和常见连接串、授权头格式
    def text(self, value: str) -> str:
        for secret in self._secrets:
            value = value.replace(secret, "[REDACTED]")
        value = re.sub(r"postgres(?:ql)?://[^\s\"']+", "[REDACTED_DSN]", value)
        value = re.sub(r"(?i)bearer\s+[A-Za-z0-9_.-]+", "Bearer [REDACTED]", value)
        return value

    # 递归处理报告结构中的字符串，数值指标保持原始类型
    def clean(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, dict):
            return {str(key): self.clean(item) for key, item in value.items()}
        if isinstance(value, list | tuple):
            return [self.clean(item) for item in value]
        return value
