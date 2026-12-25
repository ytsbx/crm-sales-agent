"""审计日志统计查询只在 PostgreSQL 事务内关闭 JIT，避免 4 秒级编译空等。"""
import pytest

from app.modules.audit_router import _disable_postgres_jit


class _FakeBind:
    def __init__(self, dialect_name: str):
        self.dialect = type("Dialect", (), {"name": dialect_name})()


class _FakeSession:
    def __init__(self, dialect_name: str):
        self._bind = _FakeBind(dialect_name)
        self.statements = []

    def get_bind(self):
        return self._bind

    async def execute(self, stmt):
        self.statements.append(str(stmt))


@pytest.mark.anyio
async def test_disable_postgres_jit_sets_transaction_local_flag():
    session = _FakeSession("postgresql")
    await _disable_postgres_jit(session)
    assert session.statements == ["SET LOCAL jit = off"]


@pytest.mark.anyio
async def test_disable_postgres_jit_skips_other_dialects():
    session = _FakeSession("sqlite")
    await _disable_postgres_jit(session)
    assert session.statements == []
