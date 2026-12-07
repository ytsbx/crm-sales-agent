"""合同导出回写客户档案：只补空、不覆盖。

用户 2026-12-07 口径："只补空，不覆盖"。

两条都必须钉住，否则两种事故都会发生：
- 不补：客户税号永远空着，每次出合同重填一遍；
- 覆盖：客户换了地址、档案是财务改过的新地址，被一张旧合同上的写法盖回去，
  下次开票就开错。
"""

import pytest
from sqlalchemy.orm import Session

from tests.conftest import SyncSessionAsAsync, make_engine

from app.core.audit import AuditLog
from app.modules.contract.router import _backfill_customer_invoice
from app.modules.contract.schema import ContractDocxDraft
from app.modules.customer.model import Customer


@pytest.fixture
def db():
    """只建 customers + audit_logs 两张表：这组用例只关心回写那三列和留痕。"""
    engine = make_engine()
    Customer.__table__.create(engine, checkfirst=True)
    AuditLog.__table__.create(engine, checkfirst=True)
    with Session(engine) as session:
        yield session


def _customer(db, **overrides) -> Customer:
    row = Customer(
        name=overrides.pop("name", "客户甲"),
        status="active",
        pool_status="private",
        **overrides,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


@pytest.mark.anyio
async def test_backfill_fills_empty_and_keeps_existing(db):
    """税号空 → 填上；地址已有 → 一个字都不改。"""
    row = _customer(db, tax_no=None, address="财务登记的新地址")
    payload = ContractDocxDraft(
        customer_id=row.id,
        subject_id=1,
        fields={"甲方信用代码": " 91330100MA2TEST001 ", "甲方联系地址": "合同上的旧地址"},
    )

    filled = await _backfill_customer_invoice(SyncSessionAsAsync(db), payload, user_id=1)
    db.commit()
    db.refresh(row)

    assert filled == {"tax_no": "91330100MA2TEST001"}  # 前后空格要去掉
    assert row.tax_no == "91330100MA2TEST001"
    assert row.address == "财务登记的新地址"  # 已有值不被覆盖


@pytest.mark.anyio
async def test_backfill_is_idempotent(db):
    """第二次导出什么都不改：值是条件 UPDATE 写进去的，rowcount=0。"""
    row = _customer(db, tax_no="91330100OLD", address="旧地址")
    payload = ContractDocxDraft(
        customer_id=row.id,
        subject_id=1,
        fields={"甲方信用代码": "91330100NEW", "甲方联系地址": "合同写的新地址"},
    )

    filled = await _backfill_customer_invoice(SyncSessionAsAsync(db), payload, user_id=1)
    db.commit()
    db.refresh(row)

    assert filled == {}
    assert row.tax_no == "91330100OLD"
    assert row.address == "旧地址"


@pytest.mark.anyio
async def test_backfill_ignores_blank_values(db):
    """合同上留空的不算"补空"：不能拿空字符串去填另一侧的空。"""
    row = _customer(db, tax_no=None, address=None)
    payload = ContractDocxDraft(
        customer_id=row.id, subject_id=1, fields={"甲方信用代码": "   ", "甲方联系地址": ""}
    )

    filled = await _backfill_customer_invoice(SyncSessionAsAsync(db), payload, user_id=1)
    db.commit()
    db.refresh(row)

    assert filled == {}
    assert row.tax_no is None
    assert row.address is None
