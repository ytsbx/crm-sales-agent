from decimal import Decimal as D
from types import SimpleNamespace
import pytest
from app.modules.analytics.external_orders import summarize


def run(cost='0', income='198.50', receipts=True, label='外部系统订单❗❗,发货后售后', visible=2):
    ships = [SimpleNamespace(id=i, o_id=6985946+i, labels=label, status='Confirmed') for i in range(visible)]
    costs = {0:D(cost) if cost else None, 1:D(0)}
    rows = summarize(ships, {s.o_id:6985870 for s in ships}, {0:D(income)}, costs, {},
                     {6985870:{0,1}} if receipts else {})
    return rows, costs


def test_split():
    rows, costs = run()
    assert rows == [dict(root='6985870', orders=['6985946','6985947'], net='198.50', cost=None, review=True)]
    assert costs == {0:None,1:None}


@pytest.mark.parametrize('kwargs', [dict(income='0'), dict(receipts=False),dict(cost=None),dict(visible=1)])
def test_incomplete_or_not_suspicious(kwargs):
    assert not run(**kwargs)[0][0]['review']


def test_service_restores_cost_once():
    rows, costs = run(cost='148.30')
    assert rows[0]['cost'] == '148.30' and not rows[0]['review']
    assert sum(costs.values()) == D('148.30')


def test_not_tagged():
    assert run(label='非外部系统订单')[0] == []
