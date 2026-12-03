from __future__ import annotations

import asyncio
import os
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse
from urllib.request import getproxies_environment, proxy_bypass

import anthropic
import httpx
from pydantic import BaseModel

from devpilot.core.events.bus import EventBus
from devpilot.core.llm.base import LLMProvider
from devpilot.core.llm.openai_provider import OpenAICompatibleProvider
from devpilot.core.llm.provider import AnthropicProvider
from devpilot.core.llm.types import LlmResponse


class BudgetExceeded(RuntimeError):
    pass


class LiveCallsDisabled(RuntimeError):
    pass


@dataclass
class Ledger:
    max_requests: int = 120
    max_tokens: int = 200_000
    case_id: str = "preflight"
    requests: list[dict[str, Any]] = field(default_factory=list)
    calls: list[dict[str, Any]] = field(default_factory=list)
    known_tokens: int = 0
    min_interval: float = 0
    not_before: float = 0
    pacing_wait_ms: float = 0

    # 在请求前统一节流，等待量单独计量，避免压测触发账户限流
    async def wait_ready(self) -> None:
        wait = self.not_before - time.perf_counter()
        if wait > 0:
            started = time.perf_counter()
            await asyncio.sleep(wait)
            self.pacing_wait_ms += (time.perf_counter() - started) * 1000

    # 在实际请求发出前预留预算，两类生产 API 适配器共享相同限制
    def reserve(self) -> dict[str, Any]:
        if len(self.requests) >= self.max_requests:
            raise BudgetExceeded("HTTP request budget exhausted")
        if self.known_tokens >= self.max_tokens:
            raise BudgetExceeded("Reported token budget exhausted")
        row: dict[str, Any] = {
            "case_id": self.case_id,
            "status_code": None,
            "header_latency_ms": None,
            "error_type": "",
        }
        self.requests.append(row)
        self.not_before = time.perf_counter() + self.min_interval
        return row


class CountingTransport(httpx.AsyncBaseTransport):
    # 给生产模型适配器的真实 HTTP 请求计数，包括其内部限流重试
    def __init__(self, ledger: Ledger, direct: bool, endpoint: str) -> None:
        self.ledger = ledger
        parsed = urlparse(endpoint)
        proxies = getproxies_environment()
        proxy = (
            None
            if direct or proxy_bypass(parsed.hostname or "")
            else (proxies.get(parsed.scheme) or proxies.get("all"))
        )
        self.inner = httpx.AsyncHTTPTransport(proxy=proxy, trust_env=not direct)

    # 在发出请求前执行严格次数限制，令生产适配器的重试也计入预算
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        await self.ledger.wait_ready()
        row = self.ledger.reserve()
        started = time.perf_counter()
        try:
            response = await self.inner.handle_async_request(request)
            row["status_code"] = response.status_code
            return response
        except BaseException as exc:
            row["error_type"] = type(exc).__name__
            raise
        finally:
            row["header_latency_ms"] = round((time.perf_counter() - started) * 1000, 3)

    # 关闭本次逻辑调用独立使用的 HTTP 连接池
    async def aclose(self) -> None:
        await self.inner.aclose()


class MeasuredProvider:
    # 复用生产模型适配器，在外围测量实际响应和首段文本延迟
    def __init__(
        self,
        model: str,
        ledger: Ledger,
        direct: bool,
        timeout: float,
        *,
        enabled: bool = False,
    ) -> None:
        self.model, self.ledger, self.direct, self.timeout = model, ledger, direct, timeout
        self.enabled = enabled

    # 记录真实调用错误，即使上层记忆服务捕获异常也不会将其计为成功
    async def chat(
        self,
        messages: list[dict[str, Any]],
        tool_schemas: list[dict[str, Any]],
        bus: EventBus,
        run_id: str,
        *,
        step: int = 0,
        system: str | None = None,
    ) -> LlmResponse:
        if not self.enabled:
            self.ledger.calls.append(
                {
                    "case_id": self.ledger.case_id,
                    "elapsed_ms": 0,
                    "ttft_ms": None,
                    "input_tokens": None,
                    "output_tokens": None,
                    "http_attempts": 0,
                    "error_type": "LiveCallsDisabled",
                }
            )
            raise LiveCallsDisabled("real API calls disabled; pass --live")
        endpoint = os.environ.get("OPENAI_BASE_URL", "")
        request_start = len(self.ledger.requests)
        pacing_start = self.ledger.pacing_wait_ms
        transport: CountingTransport | None = None
        started = time.perf_counter()
        first_text: float | None = None
        row: dict[str, Any] = {
            "case_id": self.ledger.case_id,
            "elapsed_ms": None,
            "ttft_ms": None,
            "input_tokens": None,
            "output_tokens": None,
            "stop_reason": None,
            "error_type": "",
            "response_chars": 0,
            "tool_call_count": 0,
            "streamed_text_chars": 0,
        }
        self.ledger.calls.append(row)
        client = None
        measured_bus = EventBus()

        # 原样转发生产事件，只为首段文本增加测量时间戳
        async def forward(event: BaseModel) -> None:
            nonlocal first_text
            if getattr(event, "type", "") == "llm.token" and first_text is None:
                first_text = (time.perf_counter() - started) * 1000
            if getattr(event, "type", "") == "llm.token":
                text = str(getattr(event, "token", ""))
                row["streamed_text_chars"] += len(text)
                row["streamed_preview"] = (row.get("streamed_preview", "") + text)[:1200]
            await bus.publish(event)

        measured_bus.subscribe(forward)

        # 用 SDK 公开的请求钩子计量 Anthropic，兼容其独立 HTTP 客户端版本
        async def reserve_anthropic(request: Any) -> None:
            await self.ledger.wait_ready()
            request.extensions["evaluation_row"] = self.ledger.reserve()
            request.extensions["evaluation_started"] = time.perf_counter()

        # 只记录响应状态和耗时，不记录请求头或身份信息
        async def record_anthropic(response: Any) -> None:
            request = response.request
            attempt = request.extensions["evaluation_row"]
            attempt["status_code"] = response.status_code
            attempt["header_latency_ms"] = round(
                (time.perf_counter() - request.extensions["evaluation_started"]) * 1000,
                3,
            )

        try:
            provider: LLMProvider
            if endpoint:
                transport = CountingTransport(self.ledger, self.direct, endpoint)
                provider = OpenAICompatibleProvider(self.model, transport=transport)
            else:
                client = anthropic.AsyncAnthropic(
                    api_key=os.environ.get("ANTHROPIC_API_KEY"),
                    http_client=anthropic.DefaultAsyncHttpxClient(
                        trust_env=not self.direct,
                        event_hooks={
                            "request": [reserve_anthropic],
                            "response": [record_anthropic],
                        },
                    ),
                )
                provider = AnthropicProvider(self.model, client=client)
            async with asyncio.timeout(self.timeout):
                result = await provider.chat(
                    messages, tool_schemas, measured_bus, run_id, step=step, system=system
                )
            row.update(
                stop_reason=result.stop_reason,
                response_chars=len(result.text),
                response_preview=result.text[:1200],
                tool_call_count=len(result.tool_calls),
            )
            if result.usage is not None:
                row.update(
                    input_tokens=result.usage.input_tokens, output_tokens=result.usage.output_tokens
                )
                self.ledger.known_tokens += result.usage.input_tokens + result.usage.output_tokens
            return result
        except BaseException as exc:
            row["error_type"] = type(exc).__name__
            row["error_detail"] = str(exc)[:500]
            raise
        finally:
            elapsed_ms = (time.perf_counter() - started) * 1000
            pacing_ms = self.ledger.pacing_wait_ms - pacing_start
            row.update(
                elapsed_ms=round(elapsed_ms, 3),
                client_pacing_ms=round(pacing_ms, 3),
                net_elapsed_ms=round(max(0, elapsed_ms - pacing_ms), 3),
                ttft_ms=round(first_text, 3) if first_text is not None else None,
                http_attempts=len(self.ledger.requests) - request_start,
            )
            if client is not None:
                await client.close()
            if transport is not None:
                await transport.aclose()
