"""产品大类、款式分类的删除规则。

主人 2026-12-07 拍板：分类先停用，停用之后可以选择删除。
删除前必须确认没有产品还在引用，否则恢复回收站里的产品时会留下找不到显示名的 code。
"""

from datetime import UTC, datetime

import pytest
from sqlalchemy.orm import Session
from starlette.requests import Request

from app.core.audit import AuditLog
from app.core.errors import AppError
from app.modules.product.model import Product
from app.modules.settings.model import DictionaryItem
from app.modules.settings.router import delete_dictionary
from conftest import SyncSessionAsAsync, make_engine, make_user


class DeleteSession(SyncSessionAsAsync):
    async def delete(self, row):
        self._session.delete(row)


@pytest.mark.anyio
async def test_product_dictionary_delete_requires_disabled_and_unreferenced():
    engine = make_engine()
    for model in (AuditLog, DictionaryItem, Product):
        model.__table__.create(engine, checkfirst=True)

    with Session(engine) as db:
        db.add_all([
            DictionaryItem(id=1, type="product_category", code="PC_OPEN", label="未停用大类", enabled=True),
            DictionaryItem(id=2, type="product_category", code="PC_USED", label="被引用大类", enabled=False),
            DictionaryItem(id=3, type="product_style_category", code="SC_USED", label="被引用款式", enabled=False),
            DictionaryItem(id=4, type="product_category", code="PC_FREE", label="可删大类", enabled=False),
            DictionaryItem(id=5, type="product_style_category", code="SC_FREE", label="可删款式", enabled=False),
            DictionaryItem(id=6, type="product_category", code="PC_TRASH", label="回收站引用大类", enabled=False),
        ])
        db.add(Product(id=1, name="带大类的产品", product_category_code="PC_USED", status="active"))
        db.add(Product(id=2, name="带款式的产品", style_category_code="SC_USED", status="active"))
        db.add(Product(id=3, name="回收站里的产品", product_category_code="PC_TRASH",
                       status="active", deleted_at=datetime.now(UTC)))
        db.commit()

        request = Request({"type": "http", "headers": []})
        user = make_user(101, roles=("admin",))
        session = DeleteSession(db)

        with pytest.raises(AppError, match="请先停用该产品大类"):
            await delete_dictionary(1, request, user, session)
        with pytest.raises(AppError, match="仍被 1 个产品使用"):
            await delete_dictionary(2, request, user, session)
        with pytest.raises(AppError, match="仍被 1 个产品使用"):
            await delete_dictionary(3, request, user, session)
        with pytest.raises(AppError, match="仍被 1 个产品使用（含回收站）"):
            await delete_dictionary(6, request, user, session)

        await delete_dictionary(4, request, user, session)
        await delete_dictionary(5, request, user, session)
        assert db.get(DictionaryItem, 4) is None
        assert db.get(DictionaryItem, 5) is None
        # 被引用的产品一个字段都没动，避免“删分类顺手把产品分类清空”。
        assert db.get(Product, 1).product_category_code == "PC_USED"
        assert db.get(Product, 2).style_category_code == "SC_USED"
    engine.dispose()
