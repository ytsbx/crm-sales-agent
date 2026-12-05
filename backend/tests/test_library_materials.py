"""培训资料库：独立列表、软删进回收站、恢复后原文件仍在。"""

from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from app.core.base import Base
from app.modules.contract import service as contract_service
from app.modules.contract.model import ContractTemplate
from app.modules.file.model import BusinessFile, FileRecord
from app.modules.library import service as library_service
from app.modules.user.model import User
from tests.conftest import SyncSessionAsAsync


def _prepare(db_session):
    Base.metadata.create_all(
        db_session.get_bind(),
        tables=[
            model.__table__
            for model in (ContractTemplate, FileRecord, BusinessFile, User)
        ],
    )
    db_session.add(
        User(
            id=101,
            name="培训管理员",
            username="trainer",
            password_hash="x",
            department_id=None,
            status="active",
            created_at=datetime.now(UTC),
        )
    )
    db_session.add(
        FileRecord(
            id=21,
            storage_provider="local",
            object_key="training-21",
            file_name="新品销售话术培训.pptx",
            mime_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
            size=10240,
            uploaded_by=101,
            created_at=datetime.now(UTC),
        )
    )
    db_session.flush()
    return SyncSessionAsAsync(db_session)


@pytest.mark.anyio
async def test_training_material_is_separate_from_contract_templates(db_session):
    session = _prepare(db_session)
    template, file_row, created = await library_service.create_material(
        session, title="新品销售话术培训", file_id=21, user_id=101
    )
    assert created is True
    assert template.doc_type == "training"
    assert file_row.file_name.endswith(".pptx")

    # 合同资料库默认看不到培训资料；资料库只看培训资料
    assert await contract_service.list_templates(session) == []
    training = await contract_service.list_templates(session, doc_type="training")
    assert [row["id"] for row in training] == [template.id]
    assert training[0]["name"] == "新品销售话术培训"

    link = db_session.execute(select(BusinessFile)).scalar_one()
    assert link.category == "training"


@pytest.mark.anyio
async def test_training_material_moves_to_recycle_bin_and_back(db_session):
    session = _prepare(db_session)
    template, _, _ = await library_service.create_material(
        session, title="产品知识培训", file_id=21, user_id=101
    )

    deleted = await library_service.delete_material(
        session, material_id=template.id, user_id=101, is_admin=False
    )
    assert deleted.deleted_at is not None
    assert await library_service.list_materials(session) == []

    deleted_rows, total = await library_service.list_deleted_templates(
        session, page=1, page_size=20
    )
    assert total == 1
    assert deleted_rows[0]["id"] == template.id
    assert deleted_rows[0]["doc_type_label"] == "培训资料"
    assert deleted_rows[0]["file"]["file_name"].endswith(".pptx")

    restored = await library_service.restore_material(
        session, material_id=template.id, user_id=101, is_admin=False
    )
    assert restored.deleted_at is None
    active = await library_service.list_materials(session)
    assert [row["id"] for row in active] == [template.id]
    # 恢复后原文件仍然在，不是只剩一条空记录
    assert active[0]["file"]["file_id"] == 21


@pytest.mark.anyio
async def test_contract_template_also_goes_to_the_same_recycle_bin(db_session):
    """合同资料库里的合同模板也要能删、能在同一个回收站恢复。"""
    session = _prepare(db_session)
    db_session.add(
        FileRecord(
            id=22,
            storage_provider="local",
            object_key="contract-22",
            file_name="销售合同标准模板.pdf",
            mime_type="application/pdf",
            size=100,
            uploaded_by=101,
            created_at=datetime.now(UTC),
        )
    )
    db_session.flush()
    template, _, created = await contract_service.create_file_template(
        session,
        payload=type("Payload", (), {"doc_type": "contract", "name": "销售合同标准模板", "file_id": 22})(),
        user_id=101,
    )
    assert created is True

    deleted = await contract_service.soft_delete_template(
        session,
        template.id,
        user_id=101,
        is_admin=False,
        doc_types={"contract", "monthly"},
    )
    assert deleted.deleted_at is not None

    rows, total = await library_service.list_deleted_templates(
        session, page=1, page_size=20
    )
    assert total == 1
    assert rows[0]["doc_type"] == "contract"
    assert rows[0]["doc_type_label"] == "销售合同"

    restored = await contract_service.restore_template(
        session,
        template.id,
        user_id=101,
        is_admin=False,
        doc_types={"contract", "monthly"},
    )
    assert restored.deleted_at is None
    assert [row["id"] for row in await contract_service.list_templates(session)] == [template.id]

