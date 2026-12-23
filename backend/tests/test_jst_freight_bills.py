from datetime import date, timedelta
from decimal import Decimal
import pytest
from app.modules.order.jst_freight import ingest, summary
from app.modules.order.jst_order_store import JstOrder
from app.modules.quote.model import QuoteItem
from app.modules.shipment.model import JstFreightBill, JstShipment
from test_jst_quotes import NOW, setup_case
from test_shipment_ledger import ledger


@pytest.mark.anyio
async def test_report_sources_stay_separate(ledger):
    from app.modules.order.freight_evidence import store, lookup
    from app.modules.integration.model import ExternalRecord
    db, session = await setup_case(ledger)
    for model in (ExternalRecord,JstFreightBill):
        model.__table__.create(db.get_bind(),checkfirst=True)
    b = db.query(JstShipment).filter_by(io_id=1).one()
    b.raw = dict(b.raw,l_id='001')
    day = NOW.date()
    row = dict(发货时间=str(day),物流单号='001',内部订单号='701',出库单号='1',
               店铺ID='1001',系统运费支出='11.694',运费收入='6',运费='11.48',币种='人民币')
    async def save(n, **values):
        return await store(session,[dict(row,**values)],{'001':1},day,day,NOW+timedelta(minutes=n))
    assert await save(0)==1
    assert await save(1,系统运费支出='-',运费收入='-')==1
    assert await save(0,运费收入='1')==0
    assert await save(2,店铺ID='wrong')==0
    with pytest.raises(ValueError,match='人民币'):
        await save(3,币种='USD')
    assert db.get(JstFreightBill,1) is None
    await ingest(session,[(1,701,'001','1001',day,Decimal('11.48'))],captured_at=NOW,currency='CNY')
    proof=(await lookup(session,[b]))[1]
    assert (proof['income'],proof['estimated'])==('6','11.694')
    assert db.get(JstFreightBill,1).amount==Decimal('11.48')
    b.raw = dict(b.raw,l_id='002')
    assert not await lookup(session,[b])


@pytest.mark.anyio
async def test_freight_lifecycle(ledger):
    db, session = await setup_case(ledger)
    JstFreightBill.__table__.create(db.get_bind())
    order = db.get(JstOrder, 700)
    order.quote_version_id = 12
    item = db.query(QuoteItem).filter_by(quote_version_id=12).one()
    item.cost_snapshot = Decimal(30)
    item.cost_complete_snapshot = True
    batches = db.query(JstShipment).order_by(JstShipment.io_id).all()
    for i,b in enumerate(batches,1):
        b.raw = dict(b.raw,l_id=str(i))
    shipments = [{'items':[{'sku':'SKU-1','qty':'2'}]}]*2
    async def result():
        return await summary(session, order, batches, shipments, has_service=False)
    async def save(i, amt, n, currency='CNY'):
        return await ingest(session, [(i,700+i,str(i),'1001',NOW.date(),Decimal(amt) if amt else None)],
                            captured_at=NOW+timedelta(minutes=n),currency=currency)
    from app.modules.order.freight_evidence import store
    day = NOW.date()
    data = [dict(发货时间=str(day),物流单号=str(i),内部订单号=str(700+i),出库单号=str(i),
                 店铺ID='1001',系统运费支出='3.25',运费收入='6') for i in (1,2)]
    assert await store(session,data,{'1':1,'2':2},day,day,NOW)==2
    pending = await result()
    assert pending['income']=='10.00' and pending['estimated']=='6.50'
    assert pending['estimated_profit']=='83.50' and 'profit' not in pending
    await save(1,'3',1)
    assert 'expense' not in await result()
    await save(2,'4',2)
    assert (await result())['profit']=='83.00'
    assert (await result())['difference']=='3.00'
    assert (await save(2,'4',2))['stale']==1
    await save(2,'8',3)
    assert (await result())['profit']=='79.00'
    assert (await result())['estimated_profit']=='83.50'
    assert (await result())['difference']=='-1.00'
    data[0]['系统运费支出']='11.1384'
    data[1]['系统运费支出']='6.2934'
    assert await store(session,data,{'1':1,'2':2},day,day,NOW+timedelta(minutes=6))==2
    exact = await result()
    assert exact['estimated']=='17.4318'
    assert exact['estimated_profit']=='72.5682'
    assert order.payload['amount']=='210'
    order.payload=dict(order.payload,freight='0',amount='200')
    assert (await result())['profit']=='69.00'
    item.cost_complete_snapshot=False
    assert 'profit' not in await result()
    with pytest.raises(ValueError):
        await save(2,'1',4,'USD')
    batches[1].raw=dict(batches[1].raw,l_id='1')
    assert 'expense' not in await result()
    batches[1].raw=dict(batches[1].raw,l_id='2')
    await save(2,None,5)
    assert 'expense' not in await result()


@pytest.mark.anyio
async def test_old_report_cannot_restore_withdrawn_pending_bill(ledger):
    from app.modules.order.jst_freight import reconcile_window
    db, session = await setup_case(ledger)
    JstFreightBill.__table__.create(db.get_bind())
    day = NOW.date()
    for batch in db.query(JstShipment).all():
        batch.raw = dict(batch.raw, l_id=str(batch.io_id))
    valid = (1, 701, '1', '1001', day, Decimal('4'))
    pending = (2, 702, '2', '1001', day, None)
    await reconcile_window(session, [valid, pending], day, day, NOW)
    removed = await reconcile_window(session, [valid], day, day, NOW+timedelta(minutes=2))
    assert removed['withdrawn'] == 0
    delayed = (*pending[:-1], Decimal('9'))
    await reconcile_window(session, [valid, delayed], day, day, NOW+timedelta(minutes=1))
    assert db.get(JstFreightBill, 2).amount is None
    await reconcile_window(session, [valid, delayed], day, day, NOW+timedelta(minutes=3))
    assert db.get(JstFreightBill, 2).amount == 9


@pytest.mark.anyio
async def test_complete_window_and_conflicts(ledger):
    from app.modules.order.jst_freight import reconcile_window
    db, session = await setup_case(ledger)
    JstFreightBill.__table__.create(db.get_bind())
    day = NOW.date()
    for i in (1,2):
        b = db.query(JstShipment).filter_by(io_id=i).one()
        b.raw = dict(b.raw,l_id=str(i))
    rows = [(i,700+i,str(i),'1001',day,Decimal('5')) for i in (1,2)]
    await reconcile_window(session,rows,day,day,NOW)
    for bad in [[], rows*2]:
        with pytest.raises(ValueError):
            await reconcile_window(session,bad,day,day,NOW+timedelta(minutes=1))
    assert db.get(JstFreightBill,2).amount==5
    stats = await reconcile_window(session,rows[:1],day,day,NOW+timedelta(minutes=2))
    assert stats['withdrawn']==1
    mismatch = [(1,999,'1','1001',day,Decimal('1'))]
    stats = await reconcile_window(session,mismatch,day,day,NOW+timedelta(minutes=3))
    assert stats['unmatched']==1
    assert db.get(JstFreightBill,1).amount is None


def test_jst_web_columns():
    from scripts.jst_freight_report import parse_page
    day = NOW.date()
    values = {'发货时间':str(day),'物流单号':'001','出库单号':'12','内部订单号':'14',
              '账单运费支出':'11.48\n已采用\n修改运费','运费':'11.48','店铺ID':'20','币种':'人民币'}
    columns = [dict(name=k,key=k) for k in reversed(values)]
    assert parse_page(columns,[values],day,day)==[(12,14,'001','20',day,Decimal('11.48'))]
    assert parse_page(columns,[dict(values,账单运费支出='11.48 未采用')],day,day)[0][-1] is None
    for bad in [dict(values,运费='12'),dict(values,币种='USD')]:
        with pytest.raises(ValueError):
            parse_page(columns,[bad],day,day)


def test_isolated_migration():
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import create_engine, inspect
    import runpy
    from pathlib import Path
    migration = runpy.run_path(str(Path(__file__).resolve().parents[1] /
                                   'alembic/versions/b417dcd1a681_jst_freight_bills.py'))
    with create_engine('sqlite://').begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            migration['upgrade']()
            assert set(JstFreightBill.__table__.columns.keys()) == {
                c['name'] for c in inspect(conn).get_columns('jst_freight_bills')}
            migration['downgrade']()
            assert not inspect(conn).has_table('jst_freight_bills')


@pytest.mark.anyio
@pytest.mark.parametrize("run_day,configured,first,last", [
    (date(2027,1,15), NOW.date(), NOW.date(), date(2026,12,31)),
    (date(2026,12,25), date(2026,11,1), date(2026,11,1), date(2026,11,30)),
    (date(2027,1,1), date(2026,11,1), date(2026,12,1), date(2026,12,31)),
])
async def test_scheduled_sync_to_order_detail(ledger, monkeypatch, run_day, configured, first, last):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from app.core import database, timebase
    from app.core.config import settings
    from app.modules.integration.model import ExternalRecord
    from app.modules.order.router import get_jst_order_detail
    from app.modules.order.jst_freight import sync_previous_month
    from scripts import jst_freight_report

    db, session = await setup_case(ledger)
    for model in (ExternalRecord,JstFreightBill):
        model.__table__.create(db.get_bind(),checkfirst=True)
    for b in db.query(JstShipment).all():
        b.raw = dict(b.raw, l_id=str(b.io_id))
    db.get(JstOrder,700).quote_version_id=12
    item = db.query(QuoteItem).filter_by(quote_version_id=12).one()
    item.cost_complete_snapshot=True
    item.cost_snapshot=Decimal(30)
    db.commit()

    @asynccontextmanager
    async def isolated():
        yield session
        db.commit()

    def reader(browser,start,end):
        assert browser=='isolated'
        assert (start,end)==(first,last)
        bills = [(i,700+i,str(i),'1001',start,Decimal('4')) for i in (1,2)]
        report = [dict(发货时间=str(start),物流单号=str(i),内部订单号=str(700+i),出库单号=str(i),
                       店铺ID='1001',系统运费支出='3.75',运费收入='-') for i in (1,2)]
        return bills, report

    monkeypatch.setattr(settings,'jst_freight_start',configured.isoformat())
    monkeypatch.setattr(settings,'jst_freight_browser','isolated')
    monkeypatch.setattr(timebase,'today_business',lambda:run_day)
    monkeypatch.setattr(database,'SessionLocal',SimpleNamespace(begin=isolated))
    monkeypatch.setattr(jst_freight_report,'read_report',reader)
    for _ in range(2):
        await sync_previous_month()
    if last == date(2026, 11, 30):
        from app.modules.order.jst_freight import sync_freight_bills
        monkeypatch.setattr(timebase, 'today_business', lambda: date(2027, 1, 15))
        db.query(JstFreightBill).delete()
        db.commit()
        def late(browser, lower, upper):
            return [] if lower.month == 12 else reader(browser, lower, upper)
        for _ in range(2):
            await sync_freight_bills(late)
        await sync_freight_bills(lambda *_: [])
    assert db.query(JstFreightBill).count()==2
    user = SimpleNamespace(id=99,data_scope='all',has=lambda p:p=='price:manage')
    detail = (await get_jst_order_detail(700,user,session))['data']
    assert detail['freight_result']['profit']=='82.00'
    assert detail['freight_result']['estimated']=='7.50'
    assert detail['freight_result']['estimated_profit']=='82.50'
    assert detail['freight_result']['income']=='10.00'
    assert detail['amount']=='210'
    user.has=lambda p:False
    assert (await get_jst_order_detail(700,user,session))['data']['freight_result'] is None


def test_scheduled_only_with_explicit_browser_and_start(monkeypatch):
    from unittest.mock import Mock
    from app.core import scheduler as mod
    for start, expected in [('',0),('2026-12-15',1)]:
        fake = Mock()
        monkeypatch.setattr(mod,'scheduler',fake)
        monkeypatch.setattr(mod.settings,'jst_freight_browser','isolated')
        monkeypatch.setattr(mod.settings,'jst_freight_start',start)
        mod.start_scheduler()
        jobs = [c for c in fake.add_job.call_args_list if c.kwargs.get('id')=='jst_freight_bills']
        assert len(jobs)==expected
        if jobs:
            from apscheduler.triggers.cron import CronTrigger
            trigger = CronTrigger(day=jobs[0].kwargs['day'], hour=2, timezone='Asia/Shanghai')
            now = NOW.replace(day=1, hour=0, tzinfo=trigger.timezone)
            days = []
            for _ in range(13):
                fire = trigger.get_next_fire_time(None, now)
                days.append(fire.date())
                now = fire + timedelta(seconds=1)
            assert days == [date(2026,12,d) for d in (*range(1,11),15,25)] + [date(2027,1,1)]
            assert jobs[0].kwargs['max_instances']==1
            assert (jobs[0].kwargs['hour'], jobs[0].kwargs['minute']) == (2, 0)
            assert jobs[0].kwargs['misfire_grace_time'] == 3600


def test_freight_stops_outside_night_window(monkeypatch):
    from app.core import timebase
    from scripts import jst_freight_report as report
    from unittest.mock import Mock

    command = Mock(side_effect=['[state session=test tab=1] @e9 link "图 数据"', 'closed'])
    monkeypatch.setattr(report, 'command', command)
    monkeypatch.setattr(timebase, 'now_business', lambda: NOW.replace(hour=11))
    with pytest.raises(RuntimeError, match='采集时段'):
        report.read_report('isolated', NOW.date(), NOW.date())
    command.assert_not_called()
    times = iter([NOW.replace(hour=2), NOW.replace(hour=5)])
    monkeypatch.setattr(timebase, 'now_business', lambda: next(times))
    with pytest.raises(RuntimeError, match='采集时段'):
        report.read_report('isolated', NOW.date(), NOW.date())
    assert [c.args[0] for c in command.call_args_list] == ['open', 'close']


@pytest.mark.anyio
@pytest.mark.parametrize('year,last_day', [(2027,28), (2028,29)])
async def test_previous_february_only(monkeypatch, year, last_day):
    from unittest.mock import Mock
    from app.core import timebase
    from app.core.config import settings
    from app.modules.order.jst_freight import sync_previous_month
    from scripts import jst_freight_report

    reader = Mock(return_value=[])
    monkeypatch.setattr(jst_freight_report, 'read_report', reader)
    monkeypatch.setattr(timebase, 'today_business', lambda: date(year,3,25))
    monkeypatch.setattr(settings, 'jst_freight_start', '2026-12-01')
    monkeypatch.setattr(settings, 'jst_freight_browser', 'isolated')
    await sync_previous_month()
    reader.assert_called_once_with('isolated', date(year,2,1), date(year,2,last_day))


def test_server_reader_uses_absolute_runuser_with_restricted_path(monkeypatch):
    from pathlib import Path
    import importlib.util
    from types import SimpleNamespace
    path = Path(__file__).resolve().parents[2] / 'ops/jst_freight/run.py'
    monkeypatch.syspath_prepend(str(path.parents[2] / 'backend/scripts'))
    spec = importlib.util.spec_from_file_location('freight_server', path)
    reader = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(reader)
    monkeypatch.setattr(reader, 'guard', lambda: None)
    monkeypatch.setattr(reader, 'check_night_window', lambda: None)

    def run(argv, **kwargs):
        assert argv[:4] == ['/usr/sbin/runuser', '-u', 'crm-jst-browser', '--']
        assert kwargs['env']['PATH'] == '/usr/local/bin:/usr/bin:/bin'
        assert argv[-2:] == ['2026-11-01', '2026-11-30']
        return SimpleNamespace(stdout='{"total":0}\n')

    monkeypatch.setattr(reader.subprocess, 'run', run)
    assert reader.read_server(None, date(2026, 11, 1), date(2026, 11, 30)) == []


@pytest.mark.parametrize('merged', [True, False])
def test_freight_table_layouts(merged):
    import json
    from scripts.jst_freight_report import extract_page
    names = ['发货时间', '物流单号', '内部订单号', '出库单号', '账单运费支出', '运费', '店铺ID']
    columns = [{'name': n, 'key': n} for n in names]
    row = dict(zip(names, ['2026-11-12', 'A', '2', '3', '4.50 已采用 修改运费', '4.50', '5']))

    def run(*args):
        if args[1] == 'discover':
            return json.dumps({'targets': [
                dict(columns=names, target_id='header', frame_id='f'),
                dict(columns=[], target_id='body', frame_id='f', kind='table')]})
        assert not merged or args[3] == 'header'
        return json.dumps(dict(columns=columns, coverage=dict(truncated=False),
                               rows=[row] if merged or args[3] == 'body' else []))

    assert extract_page(run, date(2026, 11, 1), date(2026, 11, 30))[0][5] == Decimal('4.50')


def test_bill_windows_rotate_and_clip_history():
    from app.modules.order.jst_freight import bill_windows
    start = date(2026, 11, 17)
    assert not list(bill_windows(start, date(2026, 11, 25)))
    assert list(bill_windows(start, date(2027, 1, 1))) == [
        (date(2026, 12, 1), date(2026, 12, 31)), (start, date(2026, 11, 30))]
    assert {list(bill_windows(start, date(2027, 2, d)))[1][0].month for d in (1, 2)} == {11, 12}
    assert next(bill_windows(start, date(2028, 3, 1)))[1] == date(2028, 2, 29)


@pytest.mark.anyio
async def test_late_bill_replay(monkeypatch):
    from app.core import timebase, config
    from app.modules.order import jst_freight
    monkeypatch.setattr(config.settings, 'jst_freight_start', '2026-11-01')
    monkeypatch.setattr(timebase, 'today_business', lambda: date(2027, 1, 15))
    calls = []
    async def capture(lower, upper, reader):
        calls.append((lower, upper))
    monkeypatch.setattr(jst_freight, '_sync_window', capture)
    await jst_freight.sync_freight_bills()
    assert calls == [(date(2026, 12, 1), date(2026, 12, 31)),
                     (date(2026, 11, 1), date(2026, 11, 30))]
