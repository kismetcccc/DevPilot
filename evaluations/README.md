# DevPilot 自动化评测

本目录保存独立、可审查的评测用例、执行器、自测和报告。入口复用生产模型适配器、AgentRunner、工具、权限流程、压缩器和 PostgreSQL 记忆服务，不使用另一个模型给自己打分。默认不调用真实 API；真实调用必须显式传入 `--live`。

首轮真实实测结果见 [RESULTS_20261202.md](RESULTS_20261202.md)，后续生产修复与验证边界见 [FIXES_20261202.md](FIXES_20261202.md)。

## 快速运行

在项目根目录执行，沿用项目 `.env` 中的模型和 PostgreSQL 配置：

```powershell
uv sync --frozen
uv run python -m evaluations --list

# 现有回归、框架自测、代码规范、类型和协议检查；不调用外部模型
uv run python -m evaluations --suite regression

# 全面实测：当前模型真实 API + 真实 PostgreSQL + 回归
uv run python -m evaluations --live --max-api-requests 160

# 环境代理不可用时，仅本评测的 API 客户端直连，不更改系统代理或 .env
uv run python -m evaluations --live --direct --max-api-requests 160

# 只测长短期记忆，重复三轮，统计同一用例的波动
uv run python -m evaluations --suite extraction long_term short_term --live --repeat 3 --max-api-requests 200

# 只运行某个用例或用例 ID 子串
uv run python -m evaluations --suite extraction --case mixed_scope --live

# 仅复测旧报告中的基础设施错误，不覆盖原结果，也不重跑语义失败
uv run python -m evaluations --live --rerun-errors-from evaluations/reports/首轮/report.json --request-interval 4 --max-api-requests 70

# 重新生成已有报告的展示文件，不运行模型或数据库测试
uv run python -m evaluations.render evaluations/reports/某次运行/report.json

# 合并首轮与复测：保留语义失败及全部尝试历史，不调用 API
uv run python -m evaluations.summarize evaluations/reports/首轮/report.json evaluations/reports/复测/report.json --output evaluations/reports/综合报告

# 与之前同模型、同用例数据的 JSON 报告比较
uv run python -m evaluations --live --baseline evaluations/reports/某次运行/report.json
```

`--suite all` 是默认值。可选分组为 `regression`、`extraction`、`long_term`、`short_term`、`functional`、`performance`。不传 `--live` 时跳过所有真实模型用例；底层 provider 另有独立开关，防止错误标记的用例意外调用 API。

使用项目提供的本地数据库时，先在 `.env` 配置数据库密码和 DSN，再运行 `docker compose up -d --wait`。已有数据库也可以直接使用。评测不会写入日常 `DEVPILOT_MEMORY_USER_ID`，不会读取日常画像作为模型输入。

## 文件布局

```text
evaluations/
  cases/                  人工标注的 JSON 用例，随代码保留
    extraction.json       正反例、否定、引用、混合时效、凭据过滤
    long_term.json        稳定性、纠正、冲突、锁定、删除、重连
    short_term.json       写入、隔离、TTL、重放、当轮记忆、重连
    functional.json       真实模型驱动文件、Shell、任务、权限、会话和笔记
    performance.json      数据库延迟、并发、规模、重复增长、Token 对照、压缩
  tests/                  评测框架自身的无真实网络测试
  reports/<运行标识>/      每次运行独立生成，默认不提交 Git
  __main__.py             一条命令运行全部评测
```

目前有 46 个专项用例，另有现有 pytest 回归和三个代码/协议检查。可以在 `cases/` 中增补数据；未知字段、重复 ID、未知操作会被拒绝。用例 ID 和数据集 SHA-256 随报告保存，修改用例后不会与旧数据集直接比较。

## 覆盖范围

| 领域 | 真实边界 | 判定方式 |
| --- | --- | --- |
| LLM 接口与流式响应 | 当前 `.env` 配置的真实 API | 结果、首段文本、停止原因、实际 HTTP 尝试、平台用量 |
| 画像提取 | 生产提取器 + 真实模型 + PostgreSQL | 人工标注的字段和值、精确率、召回率、意外写入 |
| 长期画像 | 真实 PostgreSQL、部分流程真实模型 | 跨会话、版本数、冲突候选、锁定、删除与重连 |
| 短期记忆 | 真实 PostgreSQL，真实 note_save 用例 | 用户/项目/会话隔离、过期、清空、重放、有效期不被续长 |
| 工具与任务 | 生产 AgentRunner + 真实模型和文件工具 | 工具完成事件、文件实际内容、任务持久化状态 |
| 权限 | 生产权限流程 + 附加评测沙盒 | 被拒绝事件、禁止内容不泄漏、越界与未许可命令被阻止 |
| 上下文效率 | 相同问题的全量历史/生产记忆快照对照 | 两次回答均正确后比较平台返回的输入 Token |
| 压缩续接 | 生产 Compactor + 真实模型 | 关键标识、版本约束、剩余任务与字符压缩率 |
| 数据库性能 | 生产连接池、真实事务 | 5 次预热后读写 P50/P95、4 并发吞吐与完整版本数 |
| 大画像规模 | 真实 PostgreSQL 和生产注入逻辑 | 注入长度、短期预算、关键偏好是否被噪声挤出 |
| TUI、MCP、子 Agent、IPC 等 | 现有无界面或模拟回归；Core 集成使用本地模型模拟服务 | 原有测试断言，不声称完成外部 MCP 平台实测 |

真实 API 用例只使用本目录的合成数据。文件工具只允许访问本次沙盒，Shell 仅能执行用例列出的固定命令；不向模型开放个人 MCP 服务或子 Agent 执行。真实 runner 中只替换全局/项目人工笔记的读取来源为空，模型、工具循环、上下文装配和 PostgreSQL 实现不替换。

## 指标和预算

- `logical_calls` 是生产适配器调用次数；`http_requests` 包含其内部 HTTP 重试。429 次数和额外重试单独统计，不当作数据库耗时。
- `elapsed_ms` 包含模型生成、网络和重试；`ttft_ms` 是首段可见文本的时间，无法获得时为 `null`。
- 数据库 `db_read` 是完整记忆快照读取与序列化，`db_write` 是短期记忆写入；并发更新使用同一字段，验证竞争下没有丢失版本。
- 分位数采用线性插值，始终显示样本量。少量 API 样本不能视为线上 SLA。基线的数据库 P95 至少各有 20 个样本才判断性能回归，默认相对门限 25%。
- Token 统计只使用平台返回的用量。缺失用量会标记，字符压缩率单独列出，不冒充 Token 节省；没有模型价目表时不推算金额。
- 默认真实 HTTP 尝试上限为 120，已报告 Token 门限为 200000。HTTP 上限在请求前执行；Token 门限按完整响应累计，达到后停止后续请求，因此最后一个响应可能越过 Token 门限。没有用量的调用仍受 HTTP 次数上限控制。
- 每个模型调用默认最多 40 秒，单用例默认最多 120 秒；生产记忆提取器自身仍保留 15 秒超时。案例错误、基础设施错误、预算耗尽和未启用的用例分别保留，不自动重跑覆盖失败。
- 真实 HTTP 请求默认至少间隔 4 秒，可用 `--request-interval` 调整。失败后的冷却默认 10 秒。节流等待单独计量，成功净延迟仅扣除评测器等待，仍保留生产重试、网络和模型生成耗时。
- `--rerun-errors-from` 要求原用例数据集散列不变，只筛选基础设施错误；每次仍创建新报告。复测通过不能覆盖原先未重跑的语义失败。
- `evaluations.summarize` 按传入的时间顺序合并同模型、同数据集的已完成报告；语义失败始终保留，基础设施错误可由后续结果补齐。拒绝重复运行 ID，避免重复累计请求用量。不同节流或超时条件的延迟不合并，延长超时后的通过不代表满足原超时目标。

## 报告与数据清理

每次运行保留：

- `report.md`：可直接阅读的总览、延迟、用例结果与失败证据。
- `report.json`：完整机器可读指标、实际状态、API 尝试、异常和元数据。
- `cases.csv`：方便表格分析的每例状态、耗时和失败断言。
- `case-manifest.json`：该次运行的完整人工标注用例快照。
- `regression.xml` 和 `regression-*.txt`：现有回归结果与脱敏日志。
- `workspaces/`：该次用例的合成文件、会话和执行事件，方便复现。

数据库用户标识具有本次运行独有的 `eval-<运行标识>-` 前缀。清理使用精确登记的用户 ID 数组，四张表在同一事务内删除；不使用 `TRUNCATE` 或通配符删除。报告标明删除行数和清理状态。异常或 Ctrl+C 时尽力清理并保存已有结果；操作系统强制终止进程时无法保证执行收尾。

所有报告文本递归脱敏真实 API key、数据库连接串、数据库密码和授权头。默认 `reports/` 被 Git 忽略。不要把日常用户数据作为新增 fixture；用例应始终采用合成标识与受控文件。

退出码：`0` 为完整通过或明确标记的离线通过，`1` 为用例失败、基础设施错误或真实评测不完整，`2` 为入口参数/配置错误，`130` 为中断。空断言不会算通过，记忆层吞掉的模型异常也会在评测结果中记为错误。

现有 Core 回归的冷启动等待可通过 `DEVPILOT_TEST_STARTUP_TIMEOUT` 调整（默认 10 秒）；评测入口使用 15 秒，避免把原先过短的 3 秒启动窗口误当成功能失败。连接和功能结果断言保持不变。

评测的目标是暴露真实差异。某些严格用例可能揭示生产实现的缺陷；不得为了让报告变绿而自动放宽断言。先保留原始失败，再修复产品或经审查更新标注。
