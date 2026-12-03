from __future__ import annotations

import asyncio
import copy
from pathlib import Path
from typing import Any

from psycopg import sql

from devpilot.core.config import DevPilotConfig
from devpilot.core.memory.service import MemoryService
from devpilot.core.memory.store import PostgresMemoryStore
from evaluations.provider import Ledger, MeasuredProvider


class EvaluationContext:
    # 为一次评测创建唯一数据分区，绝不使用日常用户 ID
    def __init__(
        self,
        config: DevPilotConfig,
        output: Path,
        run_id: str,
        ledger: Ledger,
        provider: MeasuredProvider,
    ) -> None:
        self.config, self.output, self.run_id = config, output, run_id
        self.ledger, self.provider = ledger, provider
        self.prefix = f"eval-{run_id}-"
        self.users: set[str] = set()
        self.store: PostgresMemoryStore | None = None
        self.database_error = ""

    # 打开实际 PostgreSQL 连接池，初始化失败只记录类型，避免泄漏连接串
    async def open_database(self) -> None:
        if not self.config.memory.dsn:
            self.database_error = "DEVPILOT_MEMORY_DSN is not configured"
            return
        store = PostgresMemoryStore(self.config.memory.dsn, self.config.memory.pool_max_size)
        try:
            await store.open()
            self.store = store
        except Exception as exc:
            self.database_error = f"PostgreSQL unavailable: {type(exc).__name__}"

    # 给每个用例和重复轮次分配独立用户，短期记忆再按合成项目隔离
    def memory(self, suffix: str) -> MemoryService:
        if self.store is None:
            raise RuntimeError(self.database_error or "database unavailable")
        config = copy.deepcopy(self.config.memory)
        config.user_id = self.prefix + suffix
        self.users.add(config.user_id)
        service = MemoryService(self.store, config)
        service.project_id = str(self.output / "workspaces")
        return service

    # 将限定用户的数据库操作放入线程，确保评测不阻塞事件循环
    async def query(self, statement: str, parameters: tuple[Any, ...]) -> list[dict[str, Any]]:
        if self.store is None:
            raise RuntimeError("database unavailable")

        # 在同一事务内执行参数化语句并取回可读结果
        def execute() -> list[dict[str, Any]]:
            assert self.store is not None
            with self.store._pool.connection() as connection:
                cursor = connection.execute(statement, parameters)
                return list(cursor.fetchall()) if cursor.description else []

        return await asyncio.to_thread(execute)

    # 只让当前评测用户的短期记忆过期，不等待真实 TTL 流逝
    async def expire(self, user_id: str) -> None:
        if user_id not in self.users:
            raise ValueError("refusing to change data outside this evaluation")
        await self.query(
            "UPDATE devpilot_memory.short_term SET expires_at=now()-interval '1 second' "
            "WHERE user_id=%s",
            (user_id,),
        )

    # 通过精确用户列表清理本次数据，禁止通配符删除和共享数据截断
    async def cleanup(self) -> int:
        if self.store is None:
            return 0
        users = sorted(self.users)
        if any(not user.startswith(self.prefix) for user in users):
            await self.store.close()
            raise ValueError("refusing unsafe evaluation cleanup")
        try:
            # 对本次登记的用户集合进行一次事务化清理
            def remove() -> int:
                assert self.store is not None
                total = 0
                with self.store._pool.connection() as connection:
                    for table in ("profiles", "observations", "profile_history", "short_term"):
                        cursor = connection.execute(
                            sql.SQL("DELETE FROM devpilot_memory.{} WHERE user_id=ANY(%s)").format(
                                sql.Identifier(table)
                            ),
                            (users,),
                        )
                        total += cursor.rowcount
                return total

            return await asyncio.to_thread(remove)
        finally:
            await self.store.close()
