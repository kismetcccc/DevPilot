from __future__ import annotations

import argparse
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from devpilot.core.config import DevPilotConfig
from devpilot.core.events.bus import EventBus
from devpilot.core.memory.store import PostgresMemoryStore
from evaluations.__main__ import load_cases, run_case
from evaluations.agent_cases import WorkspacePermissions
from evaluations.context import EvaluationContext
from evaluations.metrics import Redactor, distribution
from evaluations.models import CaseResult, CaseSpec
from evaluations.provider import BudgetExceeded, Ledger, LiveCallsDisabled, MeasuredProvider
from evaluations.reporting import Reporter, atomic_write, compare_baseline
from evaluations.summarize import consolidate


# 建立不具备真实网络权限的评测上下文
def context_at(path: Path) -> EvaluationContext:
    ledger = Ledger()
    return EvaluationContext(
        DevPilotConfig(), path, "unit-test", ledger, MeasuredProvider("test", ledger, True, 2)
    )


# 功能：验证默认入口无法调用真实 API，即使错误用例尝试调用也被底层拦截
# 设计：不给任何密钥或传输层，断言调用在创建 HTTP 请求前失败并保留错误记录
async def test_live_calls_are_opt_in() -> None:
    ledger = Ledger()
    provider = MeasuredProvider("test", ledger, True, 1)
    with pytest.raises(LiveCallsDisabled):
        await provider.chat([], [], EventBus(), "test")
    assert not ledger.requests
    assert ledger.calls[0]["error_type"] == "LiveCallsDisabled"


# 生成真实兼容接口解析器可以消费的本地 SSE 响应
def sse_response() -> httpx.Response:
    chunk = {
        "choices": [{"index": 0, "delta": {"content": "EVAL_OK"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 12, "completion_tokens": 4},
    }
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        text="data: " + json.dumps(chunk) + "\n\ndata: [DONE]\n\n",
    )


# 功能：验证真实适配器外围记录首段延迟、HTTP 次数和平台返回的 Token
# 设计：只替换 HTTP 传输，保留完整生产 SSE 解析链路，避免镜像实现的虚假覆盖
async def test_provider_measures_actual_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "evaluation-only-fake-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.test/v1")
    monkeypatch.setattr(
        httpx,
        "AsyncHTTPTransport",
        lambda **kwargs: httpx.MockTransport(lambda request: sse_response()),
    )
    ledger = Ledger()
    provider = MeasuredProvider("test", ledger, True, 2, enabled=True)
    response = await provider.chat([{"role": "user", "content": "test"}], [], EventBus(), "test")
    assert response.text == "EVAL_OK"
    assert len(ledger.requests) == 1 and ledger.known_tokens == 16
    assert ledger.calls[0]["ttft_ms"] is not None
    assert ledger.calls[0]["http_attempts"] == 1
    assert ledger.calls[0]["streamed_text_chars"] == len("EVAL_OK")


# 功能：验证适配器内部重试也计入 HTTP 预算，不能通过重试突破上限
# 设计：首个响应返回 429，预算仅允许一次请求，第二次实际请求必须在网络前被阻止
async def test_retry_respects_physical_request_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "evaluation-only-fake-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.test/v1")
    requests = []

    # 模拟可重试限流并记录实际进入传输层的请求
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(429, json={"error": {"message": "synthetic rate limit"}})

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(handler))
    ledger = Ledger(max_requests=1)
    with pytest.raises(BudgetExceeded):
        await MeasuredProvider("test", ledger, True, 3, enabled=True).chat(
            [], [], EventBus(), "test"
        )
    assert len(requests) == len(ledger.requests) == 1
    assert ledger.calls[0]["error_type"] == "BudgetExceeded"


# 功能：验证非法用例和重复 ID 在调用任何模型前被拒绝
# 设计：在临时数据目录写重复数据，覆盖数据驱动入口的契约校验
def test_dataset_rejects_duplicate_ids(tmp_path: Path) -> None:
    case = {"id": "same.case", "title": "test", "suite": "functional", "kind": "agent"}
    (tmp_path / "cases.json").write_text(json.dumps([case, case]), encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate"):
        load_cases(tmp_path)


# 功能：验证固定用例 ID 和数据集散列可用于追踪回归
# 设计：载入随代码保存的全部数据，确保数量充分且散列可重现
def test_committed_dataset_is_valid() -> None:
    directory = Path(__file__).resolve().parents[1] / "cases"
    cases, digest = load_cases(directory)
    assert len(cases) >= 40
    assert len({case.id for case in cases}) == len(cases)
    assert digest == load_cases(directory)[1]


# 功能：验证文件工具无法逃出沙盒，Shell 不能执行未列出的命令
# 设计：直接测试执行前的权限边界，不依赖模型是否自觉遵守提示
async def test_workspace_permissions_are_enforced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    manager = WorkspacePermissions(tmp_path, ["read_file", "bash"], ["echo SAFE"], [])
    emitter = AsyncMock()
    for name, params in (
        ("read_file", {"path": str(tmp_path.parent / "outside")}),
        ("bash", {"command": "echo UNSAFE"}),
        ("spawn_agent", {}),
    ):
        assert await manager.check_and_wait("t", name, params, "s", emitter) == (False, "auto_deny")
    assert (await manager.check_and_wait("t", "bash", {"command": "echo SAFE"}, "s", emitter))[0]


# 功能：验证清理只使用精确登记的评测用户，不操作真实用户数据
# 设计：模拟连接池并检查四张表的参数化条件和用户数组
async def test_cleanup_is_exactly_scoped(tmp_path: Path) -> None:
    context = context_at(tmp_path)
    store = MagicMock(spec=PostgresMemoryStore)
    store._pool = MagicMock()
    connection = store._pool.connection.return_value.__enter__.return_value
    connection.execute.return_value.rowcount = 1
    context.store = store
    context.users = {context.prefix + "one", context.prefix + "two"}
    assert await context.cleanup() == 4
    for call in connection.execute.call_args_list:
        assert "user_id=ANY(%s)" in str(call.args[0])
        assert call.args[1] == (sorted(context.users),)
    store.close.assert_awaited_once()


# 功能：验证错误登记日常用户时拒绝清理，而不是退化为宽范围删除
# 设计：在数据库连接获取前放入非法用户，检查没有执行任何 SQL
async def test_cleanup_refuses_unowned_user(tmp_path: Path) -> None:
    context = context_at(tmp_path)
    context.store = MagicMock(spec=PostgresMemoryStore)
    context.store._pool = MagicMock()
    context.users = {"default"}
    with pytest.raises(ValueError, match="unsafe"):
        await context.cleanup()
    context.store._pool.connection.assert_not_called()


# 功能：验证模型错误被记忆层吞掉后仍会在评测中记为基础设施错误
# 设计：用最小处理器模拟吞异常，防止把没有写入误判为正常空画像
async def test_swallowed_api_failure_is_not_a_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = context_at(tmp_path)

    # 模拟上层吞掉模型异常的路径
    async def swallowed(
        case: CaseSpec, result: CaseResult, context: EvaluationContext, suffix: str
    ) -> None:
        context.ledger.calls.append({"error_type": "TimeoutError"})

    monkeypatch.setattr("evaluations.__main__.extraction_case", swallowed)
    spec = CaseSpec(
        id="api.failure", title="test", suite="extraction", kind="extract", database=False
    )
    result = CaseResult(spec.id, spec.title, spec.suite)
    await run_case(spec, result, context, argparse.Namespace(live=True, case_timeout=1))
    assert result.status == "error" and "TimeoutError" in result.error


# 功能：验证报告所有输出都经过真实凭据字面值脱敏
# 设计：把模拟凭据放在多个嵌套位置，检查 JSON、Markdown 和 CSV 的实际文件
def test_report_redacts_every_output(tmp_path: Path) -> None:
    secret = "unit-test-private-value-7391"
    reporter = Reporter(tmp_path, {"model": "test", "live": True}, Redactor([secret]))
    result = CaseResult("case.redact", "test", "functional", status="error", error=secret)
    result.evidence = {"nested": [secret]}
    reporter.save(reporter.build([result], Ledger(), complete=True))
    for file in ("report.json", "report.md", "cases.csv"):
        text = (tmp_path / file).read_text(encoding="utf-8")
        assert secret not in text and "[REDACTED]" in text


# 功能：验证报告原子更新失败时原报告仍然可读
# 设计：模拟最终替换失败，确认失败没有先清空已有结果
def test_report_write_preserves_previous_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "report.json"
    target.write_text("previous", encoding="utf-8")

    # 模拟同目录替换时出现文件占用
    def unavailable(*args: object) -> None:
        raise OSError("synthetic replacement failure")

    monkeypatch.setattr(Path, "replace", unavailable)
    with pytest.raises(OSError):
        atomic_write(target, "new")
    assert target.read_text(encoding="utf-8") == "previous"


# 功能：验证分位数统计保留样本量，缺失数据不伪装为零毫秒
# 设计：检查空样本、单样本和线性插值的已知结果
def test_distribution_is_explicit_about_samples() -> None:
    assert distribution([])["p95_ms"] is None
    assert distribution([5])["p95_ms"] == 5
    assert distribution([0, 10])["p95_ms"] == 9.5


# 功能：验证不同模型的报告不能直接当作同一性能基线
# 设计：构造元数据不同的报告，检查基线比较明确返回不可比
def test_baseline_checks_comparability() -> None:
    assert not compare_baseline({"metadata": {"model": "a"}}, {"metadata": {"model": "b"}}, 0.25)[
        "comparable"
    ]


# 功能：验证不足二十个样本时不因 P95 波动制造性能回归结论
# 设计：保持用例与模型一致但改变单样本耗时，断言不会触发性能门禁
def test_baseline_requires_enough_samples() -> None:
    meta = {"model": "a", "dataset_sha256": "same"}
    row = {
        "id": "perf",
        "repetition": 1,
        "status": "passed",
        "metrics": {"db_read": {"n": 1, "p95_ms": 1}},
    }
    old = {"metadata": meta, "results": [row]}
    new = {"metadata": meta, "results": [{**row, "metrics": {"db_read": {"n": 1, "p95_ms": 100}}}]}
    assert compare_baseline(new, old, 0.25)["regressions"] == []


# 功能：验证成功的限流重试只算一次逻辑调用，但保留两次真实请求
# 设计：模拟一次 429 后正常 SSE 返回，检查重试次数与用量不会重复累计
async def test_retry_success_is_measured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "evaluation-only-fake-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.test/v1")
    attempted = 0

    # 第一次限流，第二次返回可解析的真实 SSE 格式
    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempted
        attempted += 1
        return (
            httpx.Response(429, json={"error": {"message": "busy"}})
            if attempted == 1
            else sse_response()
        )

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(handler))
    ledger = Ledger()
    await MeasuredProvider("test", ledger, True, 3, enabled=True).chat([], [], EventBus(), "test")
    assert len(ledger.calls) == 1 and len(ledger.requests) == 2
    assert ledger.calls[0]["http_attempts"] == 2 and ledger.known_tokens == 16


# 功能：验证空断言用例不能因为没有抛异常就算通过
# 设计：替换为空处理器，检查统一收尾逻辑给出明确错误
async def test_case_without_assertions_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = context_at(tmp_path)

    # 模拟误配置的空用例
    async def empty(
        case: CaseSpec, result: CaseResult, context: EvaluationContext, suffix: str
    ) -> None:
        pass

    monkeypatch.setattr("evaluations.__main__.extraction_case", empty)
    spec = CaseSpec(
        id="empty.case", title="empty", suite="extraction", kind="extract", database=False
    )
    result = CaseResult(spec.id, spec.title, spec.suite)
    await run_case(spec, result, context, argparse.Namespace(live=True, case_timeout=1))
    assert result.status == "error" and "without any assertions" in result.error


# 功能：验证同模型同数据集的新增失败会被基线比较识别
# 设计：仅改变结果状态，排除网络延迟与样本量对功能回归判断的干扰
def test_baseline_detects_new_functional_failure() -> None:
    meta = {"model": "same", "dataset_sha256": "same"}
    old = {"metadata": meta, "results": [{"id": "case", "repetition": 1, "status": "passed"}]}
    new = {"metadata": meta, "results": [{"id": "case", "repetition": 1, "status": "failed"}]}
    assert compare_baseline(new, old, 0.25)["regressions"] == [
        {"id": "case", "kind": "new_failure"}
    ]


# 功能：验证请求间隔被独立计量，等待不会预先消耗 HTTP 次数预算
# 设计：使用毫秒级间隔检查调度行为，不产生真实网络或漫长等待
async def test_request_pacing_is_separate_from_request_count() -> None:
    ledger = Ledger(min_interval=0.02)
    ledger.reserve()
    await ledger.wait_ready()
    assert ledger.pacing_wait_ms >= 10
    assert len(ledger.requests) == 1
    ledger.reserve()
    assert len(ledger.requests) == 2


# 创建用于验证报告合并语义的最小独立运行
def summary_report(run_id: str, status: str, errors: int = 0) -> dict:
    return {
        "metadata": {"run_id": run_id, "model": "test", "dataset_sha256": "same"},
        "status": "failed" if status in ("failed", "error") else "passed",
        "api": {
            "http_requests": 1,
            "known_total_tokens": 10,
            "rate_limited_requests": 0,
            "calls_without_usage": 0,
        },
        "results": [
            {"id": "case", "repetition": 1, "status": status, "metrics": {"errors": errors}}
        ],
    }


# 功能：验证语义失败不会被后续偶然成功覆盖，且请求计量保留全部尝试
# 设计：先失败后通过合并两次独立运行，同时检查选中结果和历史，防止报告只挑好结果
def test_summary_preserves_semantic_failure() -> None:
    summary = consolidate([summary_report("first", "failed"), summary_report("second", "passed")])
    assert summary["counts"] == {"failed": 1}
    assert summary["results"][0]["selected_run_id"] == "first"
    assert len(summary["results"][0]["attempt_history"]) == 2
    assert summary["total_http_requests"] == 2 and summary["known_total_tokens"] == 20


@pytest.mark.parametrize(("status", "errors"), [("error", 0), ("failed", 1)])
# 功能：验证独立复测能补齐模型基础设施错误和旧回归初始化错误
# 设计：参数化覆盖 error 状态与带 JUnit errors 的旧 failed 状态，区分语义失败和启动失败
def test_summary_resolves_infrastructure_error(status: str, errors: int) -> None:
    summary = consolidate(
        [summary_report("first", status, errors), summary_report("second", "passed")]
    )
    assert summary["counts"] == {"passed": 1}
    assert summary["results"][0]["selected_run_id"] == "second"


# 功能：验证同一报告重复输入会被拒绝，避免重复累计真实 API 请求和 Token
# 设计：复用相同运行 ID 的完整报告，断言合并入口立即报错而非生成费用失真的总览
def test_summary_rejects_duplicate_run() -> None:
    report = summary_report("same-run", "passed")
    with pytest.raises(ValueError, match="duplicate run ID"):
        consolidate([report, report])
