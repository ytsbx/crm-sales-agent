"""Real HTTP/UI with a fresh synthetic SQLite database; loopback only, no external calls."""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
os.environ['DATABASE_URL'] = 'postgresql+asyncpg://isolated:isolated@127.0.0.1:1/never_used'
os.environ['SCHEDULER_ENABLED'] = '0'
sys.path[:0] = [str(ROOT/'backend'), str(ROOT/'backend/tests')]
import argparse
import pytest
from fastapi import Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select
from app.core.config import settings
settings.scheduler_enabled = settings.scheduler_oa_sync_enabled = False
settings.jst_product_sync_enabled = settings.jst_shipment_sync_enabled = settings.jst_order_sync_enabled = False
settings.agent_commentary_enabled = False
from app.main import app
from app.core.database import get_db
from app.core.deps import get_current_user
from tests import conftest
sys.modules['conftest'] = conftest
from test_sales_planning import bench, shipment, WEEK
from app.modules.analytics.planning_model import SalesWeekPlan
from app.modules.task.model import Task
from app.core.response import ok

patch = pytest.MonkeyPatch()
fixture = bench.__wrapped__(patch)
raw, session, users = next(fixture)
from app.core import timebase
patch.setattr(timebase, 'today_business', lambda: WEEK)
from app.modules.analytics import service as analytics_service
patch.setattr(analytics_service, 'today_business', lambda: WEEK)
settings.agent_commentary_enabled = False
from app.modules.shipment.model import JstFreightBill
from app.modules.notification.model import BusinessEvent
from app.modules.pricing.model import PricePermission
from app.modules.sample.model import SampleShipment
from app.modules.approval.model import ApprovalInstance, ApprovalDefinition
from app.modules.payment.model import PaymentRecord, ReceivablePlan
for model in (JstFreightBill, BusinessEvent, PricePermission, SampleShipment, ApprovalInstance,
              ApprovalDefinition, PaymentRecord, ReceivablePlan):
    model.__table__.create(raw.get_bind(), checkfirst=True)
users[1].permissions.add('order:view')
shipment(raw, 1, amount='123.45').customer_id = 10
shipment(raw, 3, amount='98.76', created='2026-11-30 16:00:00').customer_id = 10
shipment(raw, 2, owner=None, amount='50')
raw.commit()

async def qa_db():
    try:
        yield session
    except Exception:
        await session.rollback()
        raise

async def qa_user(request: Request):
    return users[int(request.headers.get('X-QA-User', '1'))]

app.dependency_overrides[get_db] = qa_db
app.dependency_overrides[get_current_user] = qa_user

@app.get('/__test__/state')
async def state():
    return {'week': WEEK.isoformat(), 'tasks': [{'id': row.id, 'title': row.title, 'owner_id': row.owner_id, 'status': row.status}
        for row in raw.scalars(select(Task))], 'plans': [{'id': row.id, 'status': row.status, 'version': row.version}
        for row in raw.scalars(select(SalesWeekPlan))]}

# Existing auth/me calls unrelated directory/profile tables. Supply only this QA identity.
for route in list(app.router.routes):
    if getattr(route, 'path', '') == '/api/v1/auth/me':
        app.router.routes.remove(route)

@app.get('/api/v1/auth/me')
async def me(request: Request):
    user = await qa_user(request)
    return ok({'id': user.id, 'username': user.username, 'name': user.name,
        'roles': user.roles, 'permissions': sorted(user.permissions), 'data_scope': user.data_scope,
        'department_id': user.department_id, 'initial_password_pending': False})

if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--dist', required=True)
    parser.add_argument('--port', type=int, default=8019)
    args = parser.parse_args()
    dist = Path(args.dist).resolve()
    app.mount('/assets', StaticFiles(directory=dist/'assets'), name='qa-assets')
    @app.get('/{path:path}')
    async def spa(path: str):
        return FileResponse(dist/'index.html')
    import uvicorn
    try:
        uvicorn.run(app, host='127.0.0.1', port=args.port)
    finally:
        fixture.close()
        patch.undo()
