from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.core.errors import AppError
from app.modules.company.model import CompanySubject
from app.modules.contract.ledger import bind_export
from app.modules.contract.model import ContractDocument, ContractDraft, ContractExport, ContractMediaLink
from app.modules.contract.service import list_documents
from app.modules.customer.model import Customer
from app.modules.dingtalk.model import OaInstance
from tests.conftest import SyncSessionAsAsync


@pytest.mark.anyio
async def test_ledger_lifecycle(db_session):
    raw = db_session
    for cls in (ContractDocument, ContractDraft, ContractExport, ContractMediaLink, CompanySubject, OaInstance):
        cls.__table__.create(raw.get_bind(), checkfirst=True)
    db = SyncSessionAsAsync(raw)
    now = datetime.now(UTC)
    raw.add(Customer(id=1, name="隔离客户", owner_id=7))
    raw.add(CompanySubject(id=1, name="隔离主体"))
    raw.add(ContractDraft(id=1, customer_id=1, subject_id=1, created_by=7, created_at=now, updated_at=now))
    raw.flush()

    async def page(owners=None, combined=True, index=1):
        return await list_documents(db, owner_ids=owners, customer_id=None, status=None, viewer_id=7,
                                    include_preparation=combined, page=index, page_size=1)

    assert (await page())[0][0]["status_label"] == "草稿"
    assert (await page([8]))[1] == 0
    assert (await page(combined=False))[1] == 0
    for i in [1, 2, 3]:
        raw.add(ContractExport(id=i, customer_id=1, subject_id=1, file_id=i, file_name=f"export-{i}.docx",
                               draft_id=1 if i < 3 else None, created_at=now+timedelta(seconds=i)))
    raw.flush()
    rows, total = await page([7])
    assert total == 2 and rows[0]["preparation"]["export_id"] == 3
    assert (await page([7], index=2))[0][0]["preparation"] == dict(export_id=2, draft_id=1, subject="隔离主体")
    assert (await page([8]))[1] == 0
    source = SimpleNamespace(ledger_export_id=1, customer_id=1, quote_version_id=None)
    with pytest.raises(AppError):
        await bind_export(db, source, {})
    source.ledger_export_id = 2
    source.customer_id = 8
    with pytest.raises(AppError):
        await bind_export(db, source, {})
    source.customer_id = 1
    draft = raw.get(ContractDraft, 1)
    draft.last_exported_at = now
    draft.updated_at = now + timedelta(seconds=4)
    raw.flush()
    assert (await page(index=2))[0][0]["status_label"] == "待重新导出"
    with pytest.raises(AppError):
        await bind_export(db, source, {})
    draft.last_exported_at = draft.updated_at
    raw.flush()
    filled = {}
    await bind_export(db, source, filled)
    doc = ContractDocument(id=1, doc_no="TEST", title="合同", customer_id=1, created_by=7,
                           content_snapshot="", filled_data=filled, created_at=now+timedelta(seconds=5))
    raw.add(doc)
    raw.flush()
    rows, total = await page()
    assert total == 2 and rows[0]["id"] == 1 and "preparation" not in rows[0]
    assert (await page(combined=False))[1] == 1
    with pytest.raises(AppError):
        await bind_export(db, source, {})
    doc.deleted_at = now
    raw.flush()
    assert (await page(index=2))[0][0]["preparation"]["export_id"] == 2
