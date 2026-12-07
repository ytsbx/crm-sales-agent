"""合同编号自动取号：连号、不重复、跳过已被占用的号。

用户 2026-12-07 的要求："合同编号由系统自己生成，主要是不能重复"。

三条都要钉住：
- 连号：同一天连开几张，号是 0001、0002，不会跳也不会重；
- 跳过占用：老台账（ContractDocument）已经用掉的号，草稿不能再发；
- 播种：计数器为空时从库里已有的最大号起步，而不是从 0001 重来（否则会撞死）。
"""

from datetime import UTC, datetime

import pytest
from sqlalchemy.orm import Session

from tests.conftest import SyncSessionAsAsync, make_engine

from app.core.timebase import now_business
from app.modules.company.model import CompanySubject
from app.modules.contract.model import ContractDocument, ContractDraft
from app.modules.contract.router import _next_contract_no
from app.modules.settings.model import NumberSequence, NumberingRule

# 取号要探测老台账（ContractDocument），它的外键指向客户/订单/报价等表。
# 不把全部模型注册进 metadata，建表时会报 NoReferencedTableError。
import app.main  # noqa: E402,F401


@pytest.fixture
def db():
    """只建取号要用的表；外键目标只要求"已定义"，不要求建出来。"""
    engine = make_engine()
    for model in (NumberSequence, NumberingRule, CompanySubject, ContractDocument, ContractDraft):
        model.__table__.create(engine, checkfirst=True)
    with Session(engine) as session:
        yield session


def _draft(db, doc_no: str) -> ContractDraft:
    now = datetime.now(UTC)
    row = ContractDraft(
        customer_id=1,
        subject_id=1,
        doc_no=doc_no,
        fields={},
        items=[],
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    db.commit()
    return row


def _head() -> str:
    return "CT" + now_business().strftime("%Y%m%d")


@pytest.mark.anyio
async def test_contract_no_is_sequential(db):
    """连取三个号：0001 / 0002 / 0003，互不相同。"""
    first = await _next_contract_no(SyncSessionAsAsync(db))
    second = await _next_contract_no(SyncSessionAsAsync(db))
    third = await _next_contract_no(SyncSessionAsAsync(db))

    assert first == f"{_head()}0001"
    assert second == f"{_head()}0002"
    assert third == f"{_head()}0003"


@pytest.mark.anyio
async def test_contract_no_skips_taken(db):
    """库里已经有 0001（比如老台账发过），草稿要从 0002 起，不能重号。"""
    _draft(db, f"{_head()}0001")

    number = await _next_contract_no(SyncSessionAsAsync(db))

    assert number == f"{_head()}0002"
