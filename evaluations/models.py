from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class CaseSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[a-z][a-z0-9_.-]+$")
    title: str
    suite: Literal["extraction", "long_term", "short_term", "functional", "performance"]
    kind: Literal["extract", "scenario", "agent", "benchmark", "compact"]
    live: bool = False
    database: bool = True
    data: dict[str, Any] = Field(default_factory=dict)


@dataclass
class CaseResult:
    id: str
    title: str
    suite: str
    status: str = "passed"
    elapsed_ms: float = 0
    repetition: int = 1
    checks: list[dict[str, Any]] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)
    evidence: dict[str, Any] = field(default_factory=dict)
    error: str = ""

    # 保存断言的实际值和目标值，失败不会被重试覆盖
    def check(self, name: str, passed: bool, actual: Any, expected: Any) -> None:
        self.checks.append(
            {"name": name, "passed": bool(passed), "actual": actual, "expected": expected}
        )
        if not passed:
            self.status = "failed"
