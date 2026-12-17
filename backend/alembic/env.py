"""Alembic 迁移环境（异步引擎）。"""

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.ext.asyncio import async_engine_from_config

from app.core.audit import AuditLog  # noqa: F401  保证 autogenerate 能看到审计表
from app.core.base import Base
from app.core.config import settings
from app.core.idempotency import RequestKey  # noqa: F401  保证 autogenerate 能看到幂等表
from app.modules.approval import model as approval_model  # noqa: F401
from app.modules.analytics import model as analytics_model  # noqa: F401
from app.modules.analytics import planning_model  # noqa: F401
from app.modules.agent import model as agent_model  # noqa: F401
from app.modules.auth import model as auth_model  # noqa: F401  登录会话表
from app.modules.bizdoc import model as bizdoc_model  # noqa: F401
from app.modules.cases import model as cases_model  # noqa: F401
from app.modules.company import model as company_model  # noqa: F401  我方签约主体档案
from app.modules.contract import model as contract_model  # noqa: F401
from app.modules.customer import model as customer_model  # noqa: F401
from app.modules.dingtalk import model as dingtalk_model  # noqa: F401
from app.modules.followup import model as followup_model  # noqa: F401
from app.modules.inquiry import model as inquiry_model  # noqa: F401
from app.modules.library import shared_model  # noqa: F401
from app.modules.file import model as file_model  # noqa: F401
from app.modules.integration import model as integration_model  # noqa: F401
from app.modules.lead import model as lead_model  # noqa: F401
from app.modules.notification import model as notification_model  # noqa: F401
from app.modules.opportunity import model as opportunity_model  # noqa: F401
from app.modules.order import model as order_model  # noqa: F401
from app.modules.order import jst_order_store  # noqa: F401
from app.modules.payment import model as payment_model  # noqa: F401
from app.modules.returns import model as returns_model  # noqa: F401
from app.modules.pricing import model as pricing_model  # noqa: F401
from app.modules.product import model as product_model  # noqa: F401
from app.modules.product_insight import model as product_insight_model  # noqa: F401
from app.modules.quote import model as quote_model  # noqa: F401
from app.modules.satisfaction import model as satisfaction_model  # noqa: F401
from app.modules.sample import model as sample_model  # noqa: F401
from app.modules.settings import model as settings_model  # noqa: F401
from app.modules.task import model as task_model  # noqa: F401
from app.modules.user import model as user_model  # noqa: F401
from app.modules.wecom import model as wecom_model  # noqa: F401

config = context.config
config.set_main_option("sqlalchemy.url", settings.database_url)

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

from app.modules.oa import approval_read_state  # noqa: F401
from app.modules.oa.result_archive import history as oa_result_history

target_metadata = [Base.metadata, oa_result_history.metadata]

#: 已退役、代码不再读写但生产仍有历史值的列。autogenerate 不把它们当成
#: “模型少写了字段”，否则会生成删列迁移；历史数据仍需保留。
LEGACY_AUTOGENERATE_COLUMNS = {
    ("contract_documents", "template_id"),
    ("contract_documents", "generated_file_id"),
}


def include_object(object_, name, type_, reflected, compare_to):
    """只对明确登记的退役列/外键闭嘴，其余结构漂移继续报。"""
    # 订单推送已退役，保留旧队列数据与迁移历史。
    if type_ == "table" and reflected and compare_to is None and name == "jst_order_writeback_jobs":
        return False
    if type_ == "column" and getattr(object_, "table", None) is not None:
        if (object_.table.name, name) in LEGACY_AUTOGENERATE_COLUMNS:
            return False
    if type_ == "foreign_key_constraint" and getattr(object_, "table", None) is not None:
        if object_.table.name == "contract_documents" and any(
            getattr(col, "name", None) == "template_id" for col in object_.columns
        ):
            return False
    return True


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        include_object=include_object,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        include_object=include_object,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
