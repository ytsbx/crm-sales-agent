"""Isolated PG migration + concurrency validation. Exact allowlist, never production/preview."""
import asyncio
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT/'backend'))
from dotenv import dotenv_values
from sqlalchemy.engine import make_url
config = dotenv_values(ROOT/'ops/local-runtime/backend-latest.env')
qa_database = os.environ.get('CRM_SALES_PLAN_QA_DB', 'crm_sales_planning_qa_20261213')
assert qa_database in ('crm_sales_planning_qa_20261213', 'crm_sales_planning_final_qa_20261213')
url = make_url(config['DATABASE_URL']).set(database=qa_database)
assert url.host in ('127.0.0.1', 'localhost') and url.database == qa_database
os.environ['DATABASE_URL'] = url.render_as_string(hide_password=False)
os.environ['SCHEDULER_ENABLED'] = '0'
os.chdir(ROOT/'backend')
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

async def require_empty_database():
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            for table in ('users', 'customers', 'sales_targets', 'tasks', 'jst_shipments', 'sales_week_plans'):
                exists = await conn.scalar(text("SELECT to_regclass(:name)"), {'name': table})
                if exists and await conn.scalar(text('SELECT 1 FROM '+table+' LIMIT 1')):
                    raise RuntimeError('QA database is not empty; refusing migrations or data reset')
    finally:
        await engine.dispose()

asyncio.run(require_empty_database())
from alembic.config import Config
from alembic import command
cfg = Config('alembic.ini')
command.upgrade(cfg, 'bc24de25fa26')
print('PASS isolated PostgreSQL migration upgrade')
command.downgrade(cfg, 'ab13cd14ef15')
command.upgrade(cfg, 'bc24de25fa26')
print('PASS isolated PostgreSQL migration downgrade and re-upgrade')

from sqlalchemy import select
from app.core.config import settings
settings.agent_commentary_enabled = False
from app.core.database import SessionLocal
from app.core.deps import CurrentUser
from app.core.timebase import today_business
from app.modules.analytics import planning, jst_goals
from app.modules.analytics.planning_schema import GoalSave, PlanAction, PlanGenerate
from app.modules.analytics.planning_model import SalesWeekPlan
from app.modules.customer.model import Customer
from app.modules.user.model import User, Role, user_roles
from app.modules.task.model import Task

async def main():
    # Fresh schema-only database; refuse to overwrite a prior fixture or any business data.
    async with SessionLocal() as session:
        if await session.scalar(select(User.id).limit(1)) is not None:
            raise RuntimeError('QA database is not fresh; no cleanup performed')
        owner = User(name='隔离并发验收', username='isolated-planning-admin', password_hash='fixture-only')
        role = Role(code='admin', name='隔离管理员', data_scope='all')
        session.add_all([owner, role]); await session.flush()
        await session.execute(user_roles.insert().values(user_id=owner.id, role_id=role.id))
        user_id = owner.id
        customer = Customer(name='隔离并发客户', owner_id=user_id)
        session.add(customer); await session.flush()
        actor = CurrentUser(owner, set(), ['admin'], 'all')
        week = planning.monday(today_business())
        for period in sorted({(week+__import__('datetime').timedelta(days=i)).strftime('%Y-%m') for i in range(7)}):
            await jst_goals.save_goal(session, actor, GoalSave(period=period, user_id=user_id, amount='1000'))
        await session.commit()
    async def generate():
        async with SessionLocal() as session:
            row = await planning.generate(session, actor, PlanGenerate(owner_id=user_id, week_start=week))
            result = row.id
            await session.commit()
            return result
    plans = await asyncio.gather(generate(), generate(), generate())
    assert len(set(plans)) == 1
    print('PASS 3 concurrent generation requests, one stable draft')
    async with SessionLocal() as session:
        plan = await planning.load_plan(session, actor, plans[0])
        await planning.action(session, actor, plan.id, 'submit', PlanAction(expected_version=plan.version))
        expected = plan.version
        await session.commit()
    async def issue():
        async with SessionLocal() as session:
            plan = await planning.action(session, actor, plans[0], 'issue', PlanAction(expected_version=expected))
            ids = [item['task_id'] for item in plan.items]
            await session.commit()
            return ids
    issued = await asyncio.gather(issue(), issue(), issue())
    assert issued[0] == issued[1] == issued[2] and len(issued[0]) == 1
    async with SessionLocal() as session:
        assert len(list((await session.scalars(select(Task))).all())) == 1
        assert len(list((await session.scalars(select(SalesWeekPlan))).all())) == 1
    print('PASS 3 concurrent approval/issue requests, one task and one plan')

asyncio.run(main())
