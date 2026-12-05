import ast
import asyncio
import importlib
import json
from pathlib import Path
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy.ext.asyncio import create_async_engine
from app.core.base import Base
from app.core.config import settings
from app.core.audit import AuditLog
from app.core.idempotency import RequestKey

tree = ast.parse(Path('alembic/env.py').read_text())
for node in tree.body:
    if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith('app.modules.'):
        for name in node.names:
            if name.name == 'model':
                importlib.import_module(node.module + '.model')

async def main():
    engine = create_async_engine(settings.database_url)
    async with engine.connect() as conn:
        await conn.exec_driver_sql('SET TRANSACTION READ ONLY')
        def compare(sync_conn):
            context = MigrationContext.configure(sync_conn)
            return compare_metadata(context, Base.metadata)
        diffs = await conn.run_sync(compare)
        drops = [d[1].name for d in diffs if isinstance(d, tuple) and d[0] == 'remove_table']
        print(json.dumps({'proposed_table_drops': drops, 'ddl_executed': False}))
    await engine.dispose()

asyncio.run(main())
