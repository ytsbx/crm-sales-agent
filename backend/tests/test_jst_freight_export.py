import io
from datetime import timedelta
from decimal import Decimal

import pytest

from app.modules.shipment.model import JstFreightBill, JstShipment
from test_jst_quotes import NOW, setup_case
from test_shipment_ledger import ledger


BASE_HEADERS = ['发货时间', '物流单号', '内部订单号', '出库单号', '店铺ID', '系统运费支出',
                '运费收入', '账单运费支出', '运费', '采用状态', '采用后新导入账单', '出库单状态',
                '发货仓', '系统收货省份', '系统收货城市', '系统收货区', '账单物流公司']


def xlsx(rows, headers=None, currency=None):
    import openpyxl
    headers = list(headers or BASE_HEADERS)
    if currency is not None:
        headers.append('币种')
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.append(headers)
    for row in rows:
        values = []
        for name in headers:
            if name == '币种':
                values.append(currency)
            else:
                values.append(row.get(name))
        sheet.append(values)
    stream = io.BytesIO()
    book.save(stream)
    book.close()
    return stream.getvalue()


def row(**values):
    day = NOW.date()
    base = {
        '发货时间': f'{day} 12:00:00', '物流单号': 'YT1', '内部订单号': 7212561.0,
        '出库单号': 13684360.0, '店铺ID': 21833025.0, '系统运费支出': '11.694',
        '运费收入': '12', '账单运费支出': '8.50', '运费': '8.50', '采用状态': '已采用',
        '采用后新导入账单': None, '出库单状态': '已出库', '发货仓': '义乌仓',
        '系统收货省份': '浙江省', '系统收货城市': '金华市', '系统收货区': '义乌市',
        '账单物流公司': '中通',
    }
    base.update(values)
    return base


def test_parse_export_and_report_shape():
    from scripts.jst_freight_report import parse_export
    day = NOW.date()
    data = xlsx([
        row(),
        row(出库单号=13684361.0, 物流单号='YT2', 采用状态='未采用', 账单运费支出='9.90', 运费='9.90'),
        row(出库单号=13684362.0, 物流单号='YT3', 账单运费支出=0, 运费=0),
        row(出库单号=13684363.0, 物流单号='YT4', 采用后新导入账单='7.00'),
        row(出库单号=13684364.0, 物流单号='YT5', 出库单状态='已取消'),
        row(出库单号=-1.0, 物流单号='YT6', 内部订单号=None, 店铺ID=None, 出库单状态=None,
            账单物流公司=None),
    ], currency='人民币')
    records, report = parse_export(data, day, day, expected=6)
    assert [r[0] for r in records] == [13684360, 13684361, 13684362, 13684363]
    assert [r[5] for r in records] == [Decimal('8.50'), None, Decimal('0'), None]
    assert records[0][1:5] == (7212561, 'YT1', '21833025', day)
    assert records[0][6] == {'发货仓': '义乌仓', '系统收货省市区': '浙江省金华市义乌市',
                             '账单物流公司': '中通'}
    assert len(report) == 4
    assert report[0] == {
        '发货时间': f'{day} 12:00:00', '物流单号': 'YT1', '内部订单号': '7212561',
        '店铺ID': '21833025', '出库单号': '13684360', '系统运费支出': '11.694', '运费收入': '12',
    }


def test_parse_export_fails_closed():
    from scripts.jst_freight_report import parse_export
    day = NOW.date()
    with pytest.raises(ValueError, match='文件无效'):
        parse_export(b'not-xlsx', day, day)
    with pytest.raises(ValueError, match='账单导出为空'):
        parse_export(xlsx([]), day, day)
    missing = [h for h in BASE_HEADERS if h != '采用状态']
    with pytest.raises(ValueError, match='列不完整'):
        parse_export(xlsx([row()], missing), day, day)
    cases = [
        (xlsx([row()]), 2, '不完整'),
        (xlsx([row(), row()]), 2, '重复出库单'),
        (xlsx([row(运费='8.40')]), 1, '不一致'),
        (xlsx([row(账单运费支出=None)]), 1, '不一致'),
        (xlsx([row(发货时间=f"{day - timedelta(days=2)} 12:00:00")]), 1, '范围'),
        (xlsx([row(内部订单号='ABC')]), 1, '编号异常'),
        (xlsx([row(出库单状态='待处理')]), 1, '出库状态'),
        (xlsx([row(采用状态='待确认')]), 1, '采用状态'),
    ]
    for data, expected, message in cases:
        with pytest.raises(ValueError, match=message):
            parse_export(data, day, day, expected=expected)
    with pytest.raises(ValueError, match='人民币'):
        parse_export(xlsx([row()], currency='USD'), day, day)


@pytest.mark.anyio
async def test_export_reconcile_rerun_late_and_tracking_changes(ledger):
    from app.modules.order.jst_freight import reconcile_window
    from scripts.jst_freight_report import parse_export
    db, session = await setup_case(ledger)
    JstFreightBill.__table__.create(db.get_bind())
    day = NOW.date()
    for i in (1, 2):
        shipment = db.query(JstShipment).filter_by(io_id=i).one()
        shipment.raw = dict(shipment.raw, l_id=str(i))

    def build(first_amount='4.50', second_state='未采用', second_amount='6.20',
              second_tracking='2', second_order=702, first_state='已采用'):
        return parse_export(xlsx([
            row(出库单号=1.0, 内部订单号=701.0, 物流单号='1', 店铺ID=1001.0,
                账单运费支出=first_amount, 运费=first_amount, 采用状态=first_state),
            row(出库单号=2.0, 内部订单号=second_order, 物流单号=second_tracking,
                店铺ID=1001.0, 账单运费支出=second_amount, 运费=second_amount,
                采用状态=second_state),
        ], currency='CNY'), day, day, expected=2)
    rows_a, _ = build()
    stats = await reconcile_window(session, rows_a, day, day, NOW)
    assert stats['matched'] == 1 and stats['pending'] == 1
    assert db.get(JstFreightBill, 1).amount == Decimal('4.50')
    assert db.get(JstFreightBill, 2).amount is None

    rows_b, _ = build(first_amount='6.00')
    await reconcile_window(session, [dict_row for dict_row in rows_b], day, day, NOW + timedelta(minutes=2))
    assert db.get(JstFreightBill, 1).amount == Decimal('6.00')
    late = await reconcile_window(session, rows_a, day, day, NOW + timedelta(minutes=1))
    assert late['stale'] == 2
    assert db.get(JstFreightBill, 1).amount == Decimal('6.00')
    again = await reconcile_window(session, rows_b, day, day, NOW + timedelta(minutes=3))
    assert again['matched'] == 1 and again['pending'] == 1
    assert db.get(JstFreightBill, 1).amount == Decimal('6.00')

    shipment = db.query(JstShipment).filter_by(io_id=1).one()
    shipment.raw = dict(shipment.raw, l_id='NEW')
    rows_c, _ = build(first_amount='7.00', second_state='已采用')
    changed = [(r[0], r[1], 'NEW' if r[0] == 1 else r[2], *r[3:]) for r in rows_c]
    await reconcile_window(session, changed, day, day, NOW + timedelta(minutes=4))
    assert db.get(JstFreightBill, 1).amount == Decimal('7.00')
    assert db.get(JstFreightBill, 2).amount == Decimal('6.20')

    for i in (1, 2):
        shipment = db.query(JstShipment).filter_by(io_id=i).one()
        shipment.raw = dict(shipment.raw, l_id='SHARED')
    shared, _ = build(first_amount='3.00', second_state='已采用', second_amount='3.00',
                      second_tracking='SHARED')
    conflict = [(r[0], r[1], 'SHARED', *r[3:]) for r in shared]
    stats = await reconcile_window(session, conflict, day, day, NOW + timedelta(minutes=5))
    assert stats['unmatched'] == 2
    assert db.get(JstFreightBill, 1).amount is None
    assert db.get(JstFreightBill, 2).amount is None


def test_read_server_accepts_streamed_export(monkeypatch):
    from pathlib import Path
    import importlib.util
    from types import SimpleNamespace
    path = Path(__file__).resolve().parents[2] / 'ops/jst_freight/run.py'
    monkeypatch.syspath_prepend(str(path.parents[2] / 'backend/scripts'))
    spec = importlib.util.spec_from_file_location('freight_export_server', path)
    reader = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(reader)
    monkeypatch.setattr(reader, 'guard', lambda: None)
    monkeypatch.setattr(reader, 'check_night_window', lambda: None)
    day = NOW.date()
    body = xlsx([row(出库单号=1.0, 内部订单号=701.0, 物流单号='1', 店铺ID=1001.0)])

    def run(argv, **kwargs):
        assert argv[-2:] == [str(day), str(day)]
        assert kwargs['capture_output'] is True
        return SimpleNamespace(stdout=b'{"export":"xlsx","expected":1}\n' + body, stderr=b'')

    monkeypatch.setattr(reader.subprocess, 'run', run)
    records, report = reader.read_server(None, day, day, include_report=True)
    assert len(records) == 1 and records[0][0] == 1
    assert report[0]['物流单号'] == '1' and report[0]['运费收入'] == '12'
    assert reader.read_server(None, day, day) == records

    def short(argv, **kwargs):
        return SimpleNamespace(stdout=b'{"export":"xlsx","expected":2}\n' + body, stderr=b'')

    monkeypatch.setattr(reader.subprocess, 'run', short)
    with pytest.raises(ValueError, match='不完整'):
        reader.read_server(None, day, day)

    def missing_expected(argv, **kwargs):
        return SimpleNamespace(stdout=b'{"export":"xlsx"}\n' + body, stderr=b'')

    monkeypatch.setattr(reader.subprocess, 'run', missing_expected)
    with pytest.raises(ValueError, match='完整页数'):
        reader.read_server(None, day, day)