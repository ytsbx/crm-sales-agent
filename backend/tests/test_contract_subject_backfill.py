"""合同导出回写签约主体：只补空、不覆盖。

背景（2026-12-07 口径）：31 家主体里只有天初一家有法人/电话/地址，
其余 30 家一拦就没法开单。所以允许在合同页现填，填完存回档案，用一家补一家。

两条钉住：
- 补空：这次填了、档案里是空的，就要落库，下次不用再填；
- 不覆盖：档案里已经有值（可能是财务核过的），合同上写的不许盖回去。
"""

import pytest
from sqlalchemy.orm import Session

from tests.conftest import SyncSessionAsAsync, make_engine

from app.core.audit import AuditLog
from app.modules.company.model import CompanySubject
from app.modules.contract.router import _backfill_subject_info
from app.modules.contract.schema import ContractDocxDraft


@pytest.fixture
def db():
    """只建 company_subjects + audit_logs：这组用例只关心回写那三列和留痕。"""
    engine = make_engine()
    CompanySubject.__table__.create(engine, checkfirst=True)
    AuditLog.__table__.create(engine, checkfirst=True)
    with Session(engine) as session:
        yield session


def _subject(db, **overrides) -> CompanySubject:
    row = CompanySubject(
        name=overrides.pop("name", "测试主体甲"),
        is_default=overrides.pop("is_default", False),
        status="active",
        **overrides,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


@pytest.mark.anyio
async def test_backfill_fills_empty_and_keeps_existing(db):
    """法人空 → 填上；电话和地址已有 → 一个字都不改。"""
    row = _subject(
        db,
        legal_person=None,
        phone="0579-11111111",
        address="财务登记的注册地址",
    )
    payload = ContractDocxDraft(
        customer_id=1,
        subject_id=row.id,
        fields={
            "乙方法定代表人": " 周禹 ",  # 前后空格要去掉
            "乙方电话": "18000000000",
            "乙方地址": "合同上临时写的地址",
        },
    )

    filled = await _backfill_subject_info(SyncSessionAsAsync(db), payload, user_id=1)
    db.commit()
    db.refresh(row)

    assert filled == {"legal_person": "周禹"}
    assert row.legal_person == "周禹"
    assert row.phone == "0579-11111111"
    assert row.address == "财务登记的注册地址"


@pytest.mark.anyio
async def test_backfill_skips_blank_fields(db):
    """页面上没填就别写空：空值落库等于把"待补"变成"已填过"。"""
    row = _subject(db, legal_person=None, phone=None, address=None)
    payload = ContractDocxDraft(
        customer_id=1,
        subject_id=row.id,
        fields={"乙方法定代表人": "", "乙方电话": "   ", "乙方地址": None or ""},
    )

    filled = await _backfill_subject_info(SyncSessionAsAsync(db), payload, user_id=1)
    db.commit()
    db.refresh(row)

    assert filled == {}
    assert row.legal_person is None
    assert row.phone is None
    assert row.address is None
