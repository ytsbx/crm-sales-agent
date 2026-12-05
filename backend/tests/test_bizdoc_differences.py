"""下单文件按来源已知字段比较，复制未修改不能误报差异。"""
import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from app.modules.bizdoc.service import _diff_lines, build_order_sheet_doc
from app.modules.customer.model import Customer
from app.modules.order.model import SalesOrder, SalesOrderItem
from app.modules.quote.model import Quote, QuoteItem, QuoteVersion


def test_unknown_source_specification_is_not_reported_as_changed():
    current = [{'inquiry_id': 1, 'name': '测试', 'quantity': 2, 'spec': '现有规格', 'remark': '现有备注'}]
    source = [{'inquiry_id': 1, 'name': '测试', 'quantity': Decimal('2.000')}]
    assert _diff_lines(current, source, 'inquiry_id') == []


def test_clearing_known_specification_and_remark_is_a_real_difference():
    current = [{'inquiry_id': 1, 'name': '测试', 'quantity': 2, 'spec': '', 'remark': None}]
    source = [{'inquiry_id': 1, 'name': '测试', 'quantity': 2, 'spec': '原规格', 'remark': '原备注'}]
    result = _diff_lines(current, source, 'inquiry_id')
    assert [(row['field'], row['before']) for row in result] == [('规格', '原规格'), ('备注', '原备注')]


def _rows(rows):
    return Mock(scalars=Mock(return_value=Mock(all=Mock(return_value=rows))))


def _session(order, items, *, quote=None, version=None, quote_items=None, customer=None):
    """构造只读构建所需的 session 桩，get 按模型返回对应记录。"""
    records = {(SalesOrder, order.id): order}
    if quote is not None:
        records[(Quote, quote.id)] = quote
    if version is not None:
        records[(QuoteVersion, version.id)] = version
    if customer is not None:
        records[(Customer, customer.id)] = customer
    execute_results = [_rows(items)]
    if version is not None:
        execute_results.append(_rows(quote_items or []))
    return SimpleNamespace(
        get=AsyncMock(side_effect=lambda model, ident: records[(model, ident)]),
        execute=AsyncMock(side_effect=execute_results),
    )


def test_manual_order_without_source_snapshot_skips_diff_comparison():
    """手工单没有来源快照，不能把整单明细误报成“新增”。"""
    order = SalesOrder(id=1, customer_id=2)
    item = SalesOrderItem(sku_id=5, sku_snapshot='手工产品', quantity=Decimal(10))
    session = _session(order, [item], customer=Customer(id=2, name='虚构客户'))

    built = asyncio.run(build_order_sheet_doc(session, 1))

    assert built['diffs'] == []
    assert built['data_issues'] == []


def test_quote_order_without_source_snapshot_also_skips_diff_comparison():
    """挂了报价但没有来源快照的历史单，同样没有比较基准。"""
    order = SalesOrder(id=1, customer_id=2, quote_id=3, quote_version_id=4)
    quote = Quote(id=3, customer_id=2, quote_no='虚构报价')
    version = QuoteVersion(id=4, quote_id=3, version_no=1)
    item = SalesOrderItem(sku_id=5, sku_snapshot='手工产品', quantity=Decimal(10))
    # 来源报价故意与订单明细不同：如果仍拿整单去比，会误报名称/数量差异。
    origin = QuoteItem(id=15, sku_id=5, sku_code_snapshot='来源产品',
                       quantity=Decimal('20.000'), quoted_price=Decimal('100.0000'))
    session = _session(order, [item], quote=quote, version=version,
                       quote_items=[origin], customer=Customer(id=2, name='虚构客户'))

    built = asyncio.run(build_order_sheet_doc(session, 1))

    assert built['diffs'] == []
    assert built['data_issues'] == []


def test_snapshot_identity_mismatch_is_data_issue_not_customer_diff():
    """快照里的来源明细/产品编号与当前订单行不同，也要归为数据异常。"""
    order = SalesOrder(id=1, customer_id=2, quote_id=3, quote_version_id=4)
    quote = Quote(id=3, customer_id=2, quote_no='虚构报价')
    version = QuoteVersion(id=4, quote_id=3, version_no=1)
    source_snapshot = {
        'name': '原产品', 'spec': '原规格', 'quantity': '10.000',
        'unit_price': '100.0000', 'remark': None,
        'sku_id': 11, 'quote_item_id': 15,
    }
    item = SalesOrderItem(
        quote_item_id=91, sku_id=102, sku_snapshot='原产品', specification='原规格',
        quantity=Decimal(10), unit_price=Decimal('100.0000'), remark=None,
        source_snapshot=source_snapshot,
    )
    session = _session(order, [item], quote=quote, version=version,
                       quote_items=[], customer=Customer(id=2, name='虚构客户'))

    built = asyncio.run(build_order_sheet_doc(session, 1))

    assert built['diffs'] == []
    assert [(issue['field'], issue['before'], issue['after']) for issue in built['data_issues']] == [
        ('来源明细编号', 15, 91),
        ('来源产品编号', 11, 102),
    ]


def test_snapshot_mismatch_is_data_issue_not_customer_diff():
    """有来源快照但字段对不上：归为数据异常，不进入对客差异。"""
    order = SalesOrder(id=1, customer_id=2, quote_id=3, quote_version_id=4)
    quote = Quote(id=3, customer_id=2, quote_no='虚构报价')
    version = QuoteVersion(id=4, quote_id=3, version_no=1)
    source_snapshot = {
        'name': '原产品', 'spec': '原规格', 'quantity': '10.000',
        'unit_price': '100.0000', 'remark': '原备注',
        'sku_id': 5, 'quote_item_id': 15,
    }
    item = SalesOrderItem(
        quote_item_id=15, sku_id=5, sku_snapshot='原产品', specification='原规格',
        quantity=Decimal(10), unit_price=Decimal('100.0000'), remark='原备注',
        source_snapshot=source_snapshot,
    )
    origin = QuoteItem(id=15, sku_id=5, sku_code_snapshot='原产品', spec_snapshot='原规格',
                       quantity=Decimal('10.000'), quoted_price=Decimal('100.0000'), remark='原备注')
    session = _session(order, [item], quote=quote, version=version,
                       quote_items=[origin], customer=Customer(id=2, name='虚构客户'))

    # 未修改时没有任何差异。
    built = asyncio.run(build_order_sheet_doc(session, 1))
    assert built['diffs'] == []
    assert built['data_issues'] == []

    # 模拟后台修数据只改订单明细、不改来源快照。
    item.specification = '本次规格'
    session.execute.reset_mock(side_effect=True)
    session.execute.side_effect = [_rows([item]), _rows([origin])]
    built = asyncio.run(build_order_sheet_doc(session, 1))

    assert built['diffs'] == []
    assert [(issue['field'], issue['before'], issue['after']) for issue in built['data_issues']] == [
        ('规格', '原规格', '本次规格'),
    ]
