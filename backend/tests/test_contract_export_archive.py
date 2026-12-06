"""合同导出留底（contract_exports）：对外形状 + 失败补偿的判据。

为什么要这组用例（2026-12-06 用户拍板"留底"）：
文件一下到业务员本机就脱离系统了，没有这份留底，"上个月给某客户出的那份"
就再也找不回来。留底本身不难，容易改坏的是两件很小的事：

1. 列表上给人看的脸——金额几位小数、没编号显示什么；
2. 写库失败时的清理——**不能把已经提交成功的那份删掉**。
   "记录在、文件没了"比留个孤儿文件更糟：点下载才发现 404，
   而列表还理直气壮地说"导出过"。
"""

from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import Session

from tests.conftest import SyncSessionAsAsync, make_engine

from app.core.config import settings
from app.modules.contract.router import _discard_uncommitted_export, _export_brief
from app.modules.file import storage
from app.modules.file.model import FileRecord


def _row(**overrides):
    """一条留底记录的替身：只带 _export_brief 真正会读的字段。"""
    base = dict(
        id=11,
        customer_id=2,
        subject_id=3,
        draft_id=None,
        quote_version_id=None,
        doc_no=None,
        sign_date=date(2026, 12, 6),
        file_id=9,
        file_name="HT-1-客户.docx",
        total_with_tax=Decimal("13500.00"),
        item_count=2,
        pending_red_hints=0,
        created_by=7,
        created_at=datetime(2026, 12, 6, 10, 30, tzinfo=UTC),
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_export_brief_shape():
    """金额两位小数、金额为空不写成 "None"、没编号写"待编号"。"""
    brief = _export_brief(_row(), customer_name="客户甲", subject_name="主体乙", creator_name="张三")

    assert brief["total_with_tax"] == "13500.00"
    assert brief["doc_no"] == "待编号"
    assert brief["sign_date"] == "2026-12-06"
    assert brief["created_at"].startswith("2026-12-06T10:30")
    assert brief["customer_name"] == "客户甲"
    assert brief["subject_name"] == "主体乙"
    assert brief["creator_name"] == "张三"

    empty = _export_brief(_row(total_with_tax=None))
    assert empty["total_with_tax"] is None


@pytest.fixture
def db(tmp_path, monkeypatch):
    """只建 files 表（清理判据只查它），存储根指到临时目录。"""
    monkeypatch.setattr(settings, "file_root", str(tmp_path / "files"))
    engine = make_engine()
    FileRecord.__table__.create(engine, checkfirst=True)
    with Session(engine) as session:
        yield session


@pytest.mark.anyio
async def test_discard_removes_only_unregistered(db):
    """没提交 → 删；已提交 → 留着。

    第二条是这条纪律的核心：`commit()` 抛异常 **不等于** 事务没提交，
    提交成功但回执丢了时库里记录是全的。这时删文件就是亲手把原件弄丢。
    """
    session = SyncSessionAsAsync(db)

    # 情形一：库里没有登记 = 确实没提交，删掉，不留孤儿
    orphan_key, _, _ = await storage.save_bytes(b"orphan-bytes", ".docx")
    orphan_path = storage.absolute_path(orphan_key)
    assert orphan_path.exists()
    await _discard_uncommitted_export(session, orphan_key)
    assert not orphan_path.exists()

    # 情形二：库里已登记 = 事务其实提交了，必须保留
    kept_key, size, checksum = await storage.save_bytes(b"kept-bytes", ".docx")
    kept_path = storage.absolute_path(kept_key)
    db.add(
        FileRecord(
            storage_provider="local",
            object_key=kept_key,
            file_name="HT-1-客户.docx",
            mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            size=size,
            checksum=checksum,
            uploaded_by=7,
            created_at=datetime.now(UTC),
        )
    )
    db.commit()

    await _discard_uncommitted_export(session, kept_key)
    assert kept_path.exists()
