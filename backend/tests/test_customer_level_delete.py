import pytest
from sqlalchemy.orm import Session
from starlette.requests import Request

from app.main import app
from app.core.audit import AuditLog
from app.core.errors import AppError
from app.modules.approval.model import ApprovalRule, ApprovalRuleVersion
from app.modules.customer.model import Customer
from app.modules.pricing.model import PriceRule
from app.modules.quote.model import QuoteItem
from app.modules.settings.model import DictionaryItem, PublicPoolRecycleCandidate, PublicPoolRule, TaskRule
from app.modules.settings.router import delete_dictionary
from conftest import SyncSessionAsAsync, make_engine, make_user


class DeleteSession(SyncSessionAsAsync):
    async def delete(self, row):
        self._session.delete(row)


@pytest.mark.anyio
async def test_delete_only_disabled_unreferenced_customer_level():
    assert "/api/v1/dictionaries/{item_id}" in app.openapi()["paths"]
    engine = make_engine()
    for model in (AuditLog, ApprovalRule, ApprovalRuleVersion, PriceRule, QuoteItem,
                  DictionaryItem, PublicPoolRecycleCandidate, PublicPoolRule, TaskRule):
        model.__table__.create(engine, checkfirst=True)
    with Session(engine) as db:
        db.add_all([
            DictionaryItem(id=index, type="customer_level", code=code, label=code, enabled=index == 1)
            for index, code in enumerate(("OPEN", "USED", "RULE", "FREE"), 1)
        ])
        db.add(Customer(id=1, name="客户", level="USED", owner_id=101))
        db.add(ApprovalRule(id=1, name="测试规则", kind="auto_pass",
                            conditions=[{"field": "customer_level", "op": "in", "value": ["RULE"]}]))
        db.commit()
        request = Request({"type": "http", "headers": []})
        session = DeleteSession(db)
        for item_id, reason in ((1, "先停用"), (2, "客户档案"), (3, "报价审批规则")):
            with pytest.raises(AppError, match=reason):
                await delete_dictionary(item_id, request, make_user(101, roles=("admin",)), session)

        await delete_dictionary(4, request, make_user(101, roles=("admin",)), session)
        assert db.get(DictionaryItem, 4) is None
        assert db.get(Customer, 1).level == "USED"
    engine.dispose()
