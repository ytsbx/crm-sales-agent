"""合同草稿（contract_drafts）的存取与"打开草稿接着填"逻辑。

为什么要有这组用例（2026-12-06 用户口径）：
业务员先在系统里填完、**存下来**，再从草稿出 Word。草稿存不住或存串了，
等于让他每次重填一遍；打开旧草稿时旧值把新值盖掉，等于把刚改的价改回去。
这两件事都必须有可复现的测试，不能靠"看着像对的"。
"""

from datetime import UTC, date, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tests.conftest import SyncSessionAsAsync, make_engine

from app.core.errors import AppError
from app.modules.company.model import CompanySubject
from app.modules.contract.model import ContractDraft
from app.modules.contract.router import _apply_draft
from app.modules.contract.schema import ContractDocxDraft


@pytest.fixture
def db():
    """内存库：只建这组用例用到的表（全量 create_all 会撞 PG 专有索引）。"""
    engine = make_engine()
    CompanySubject.__table__.create(engine, checkfirst=True)
    ContractDraft.__table__.create(engine, checkfirst=True)
    with Session(engine) as session:
        yield session


def _draft(session, **kwargs) -> ContractDraft:
    now = datetime.now(UTC)
    row = ContractDraft(
        customer_id=kwargs.pop("customer_id", 1),
        subject_id=kwargs.pop("subject_id", 1),
        quote_version_id=kwargs.pop("quote_version_id", None),
        doc_no=kwargs.pop("doc_no", None),
        sign_date=kwargs.pop("sign_date", None),
        fields=kwargs.pop("fields", {}),
        items=kwargs.pop("items", []),
        created_by=kwargs.pop("created_by", 7),
        created_at=now,
        updated_at=now,
        **kwargs,
    )
    session.add(row)
    session.commit()
    session.refresh(row)
    return row


def test_draft_keeps_what_was_typed(db):
    """存进去的每个字都要原样出来：中文键、金额字符串、明细行顺序。"""
    fields = {
        "甲方信用代码": "91330782MA2JXXXX1A",
        "甲方法定代表人": "陈海",
        "税点": "8",
        "生产天数": "40",
    }
    items = [
        {"产品名称": "定制充气游泳圈", "不含税单价": 12.5, "数量": 1000},
        {"产品名称": "充气手臂圈", "不含税单价": 3.2, "数量": 2000},
    ]
    row = _draft(db, fields=fields, items=items, doc_no="HT-2026-0007", sign_date=date(2026, 12, 6))

    got = db.get(ContractDraft, row.id)
    assert got.fields == fields
    assert got.items == items
    assert got.doc_no == "HT-2026-0007"
    assert got.sign_date == date(2026, 12, 6)
    assert got.last_exported_at is None  # 还没导出过


def test_soft_deleted_draft_disappears_from_list(db):
    """删掉的草稿不能再出现在列表里，但行还在（能排查"谁删的、原来填了什么"）。"""
    kept = _draft(db, fields={"税点": "8"})
    removed = _draft(db, fields={"税点": "13"})
    removed.deleted_at = datetime.now(UTC)
    db.commit()

    rows = db.execute(
        select(ContractDraft).where(ContractDraft.deleted_at.is_(None))
    ).scalars().all()
    assert [r.id for r in rows] == [kept.id]
    # 行还在：软删不是硬删
    assert db.get(ContractDraft, removed.id) is not None


@pytest.mark.anyio
async def test_open_draft_fills_missing_only(db):
    """打开草稿再导出：请求体没给的就用草稿；给了的一律以请求体为准。

    这是"旧草稿把新改的价盖回去"这类事故的守门测试。
    """
    row = _draft(
        db,
        quote_version_id=35,
        doc_no="HT-1",
        sign_date=date(2026, 12, 6),
        fields={"税点": "8", "生产天数": "40"},
    )
    session = SyncSessionAsAsync(db)

    # 情形一：前端只带 draft_id 和客户/主体，其余沿用草稿
    empty = ContractDocxDraft(draft_id=row.id, customer_id=1, subject_id=1)
    filled = await _apply_draft(empty, session)
    assert filled.fields == {"税点": "8", "生产天数": "40"}
    assert filled.quote_version_id == 35
    assert filled.doc_no == "HT-1"
    assert filled.sign_date == date(2026, 12, 6)

    # 情形二：这次改了税点，草稿里的旧值不能覆盖它
    changed = ContractDocxDraft(
        draft_id=row.id, customer_id=1, subject_id=1, fields={"税点": "13"}
    )
    filled2 = await _apply_draft(changed, session)
    assert filled2.fields == {"税点": "13"}


@pytest.mark.anyio
async def test_draft_of_another_customer_is_rejected(db):
    """草稿和客户对不上时必须报错：否则会把 A 客户的条款出到 B 客户合同上。"""
    row = _draft(db, customer_id=1, fields={"税点": "8"})
    session = SyncSessionAsAsync(db)

    wrong = ContractDocxDraft(draft_id=row.id, customer_id=2, subject_id=1)
    with pytest.raises(AppError) as exc:
        await _apply_draft(wrong, session)
    assert "对不上" in str(exc.value)
