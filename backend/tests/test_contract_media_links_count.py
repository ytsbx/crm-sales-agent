"""合同台账的「有视频」标记：media_link_count 的取值口径。

为什么要有这组用例（2026-12-07 主人要求台账标出"这单有视频"）：
台账是业务员找合同的入口，标记错了就给假信号——标了"视频 2"点开却是空的，
或者明明传过视频却不标，等于让人再传一遍。两个地方最容易算错：

1. **软删的链接算不算**：几个月前删掉的错链接，不该还挂在台账上；
2. **按什么维度分组**：要按文档分组，一单有多条链接时给的是这一单的条数，
   不是"有多少份合同带视频"。
"""

import asyncio
from datetime import UTC, datetime

import pytest
from sqlalchemy.orm import Session

from tests.conftest import SyncSessionAsAsync, make_engine

from app.modules.contract import service as svc
from app.modules.contract.model import ContractDocument, ContractMediaLink
from app.modules.customer.model import Customer
from app.modules.order.model import SalesOrder


@pytest.fixture
def db():
    """内存库：只建这组用例碰到的表。

    不设 owner_id：`Customer.after_insert` 会把历史 owner 补成跟进人，
    那样还得额外建 `customer_followers`，和本用例要验的东西无关。
    """
    engine = make_engine()
    for table in (
        Customer.__table__,
        SalesOrder.__table__,
        ContractDocument.__table__,
        ContractMediaLink.__table__,
    ):
        table.create(engine, checkfirst=True)
    with Session(engine) as session:
        session.add(Customer(id=1, name="测试客户", pool_status="public"))
        session.commit()
        yield session


def _doc(session, doc_no: str) -> ContractDocument:
    row = ContractDocument(
        doc_no=doc_no,
        doc_type="contract",
        title=f"合同 {doc_no}",
        customer_id=1,
        content_snapshot="",
        filled_data={},
        status="draft",
        created_by=1,
        created_at=datetime.now(UTC),
    )
    session.add(row)
    session.commit()
    session.refresh(row)
    return row


def _link(session, doc_id: int, url: str, *, deleted: bool = False) -> None:
    now = datetime.now(UTC)
    session.add(
        ContractMediaLink(
            document_id=doc_id,
            title="签约现场",
            url=url,
            created_by=1,
            created_at=now,
            deleted_at=now if deleted else None,
        )
    )
    session.commit()


def test_list_documents_counts_only_active_links(db):
    """一单 2 条有效 + 1 条软删 → 报 2；另一单 1 条 → 报 1。"""
    first = _doc(db, "CTMEDIA001")
    second = _doc(db, "CTMEDIA002")
    _link(db, first.id, "https://example.com/a.mp4")
    _link(db, first.id, "https://example.com/b.mp4")
    _link(db, first.id, "https://example.com/removed.mp4", deleted=True)
    _link(db, second.id, "\\\\NAS-SERVER\\合同\\c.mp4")

    items, total = asyncio.run(
        svc.list_documents(
            SyncSessionAsAsync(db),
            owner_ids=None,
            customer_id=None,
            status=None,
            viewer_id=None,
        )
    )

    counts = {row["doc_no"]: row["media_link_count"] for row in items}
    assert total == 2
    assert counts == {"CTMEDIA001": 2, "CTMEDIA002": 1}


def test_document_without_links_reports_zero(db):
    """没传视频的合同必须明确给 0，前端据此决定不渲染标记。"""
    _doc(db, "CTMEDIA003")

    items, _total = asyncio.run(
        svc.list_documents(
            SyncSessionAsAsync(db),
            owner_ids=None,
            customer_id=None,
            status=None,
            viewer_id=None,
        )
    )

    assert items[0]["media_link_count"] == 0
