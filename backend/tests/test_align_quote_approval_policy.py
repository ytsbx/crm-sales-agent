"""在内存 SQLite 验证两套历史初始配置，不触碰实际库。"""

from copy import deepcopy
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.core.audit import AuditLog
from app.modules.approval.model import ApprovalRule, ApprovalRuleVersion
from app.modules.pricing.model import PricePermission
from app.modules.settings.model import SystemSetting
from app.modules.user.model import Role
from scripts import align_quote_approval_policy as policy
from tests.conftest import SyncSessionAsAsync, _register_sqlite_bigint_as_integer

pytestmark = pytest.mark.anyio


@pytest.fixture
def db():
    _register_sqlite_bigint_as_integer()
    engine = create_engine("sqlite://")
    for cls in (Role, PricePermission, ApprovalRule, ApprovalRuleVersion, SystemSetting, AuditLog):
        cls.__table__.create(engine)
    with Session(engine, expire_on_commit=False) as session:
        yield session
    engine.dispose()


def seed(db, newer=False):
    for i in ([0, 2, 3, 5] if newer else [0, 1, 4]):
        spec = {**deepcopy(policy._RULE_DEFAULTS[i]), "description": "初始说明"}
        rule = ApprovalRule(**spec, enabled=True, published_version_no=1)
        db.add(rule)
        db.flush()
        db.add(ApprovalRuleVersion(rule_id=rule.id, version_no=1, payload=deepcopy(spec)))
    db.add(ApprovalRule(name="自定义未启用", kind="express", enabled=False))
    for code, (margin, discount, remark) in policy._ROLE_DEFAULTS.items():
        role = Role(code=code, name=code)
        db.add(role)
        db.flush()
        db.add(PricePermission(
            role_id=role.id, minimum_margin=margin, discount_limit=discount,
            can_approve=code == "sales_manager", remark="人工维护" if code == "salesperson" else remark,
        ))
    levels = [{"node": "manager", "label": "销售主管", "role_codes": ["sales_manager"], "max_amount": 50000}]
    if newer:
        levels.append({"node": "director", "label": "销售经理", "role_codes": ["sales_manager"], "max_amount": None})
    db.add_all([
        SystemSetting(key="default_min_margin", value={"ratio": .15},
                      description="角色未配价格权限时的最低利润率（0.15=15%）"),
        SystemSetting(key="approval_levels", value={"levels": levels}, description="保留说明"),
        SystemSetting(key="default_target_margin", value={"ratio": .32}),
    ])
    db.commit()


@pytest.mark.parametrize("newer", [False, True])
async def test_preview_apply_and_repeat(db, newer):
    seed(db, newer)
    session = SyncSessionAsAsync(db)
    versions = deepcopy(db.scalars(select(ApprovalRuleVersion.payload)).all())
    preview = await policy.align(session)
    assert len(preview) == len(versions) + 4 + 2
    assert not db.new and not db.dirty
    assert db.scalar(select(ApprovalRule.enabled).where(ApprovalRule.id == 1))
    assert db.scalar(select(AuditLog)) is None
    assert await policy.align(session, apply=True) == preview
    db.commit()
    db.expire_all()
    assert db.scalar(select(ApprovalRule).where(ApprovalRule.enabled)) is None
    assert db.scalars(select(ApprovalRuleVersion.payload)).all() == versions
    assert db.scalar(select(ApprovalRule).where(ApprovalRule.name == "自定义未启用"))
    for role, permission in db.execute(select(Role, PricePermission).join(PricePermission)):
        assert permission.minimum_margin == 0 and permission.discount_limit is None
        assert permission.can_approve == (role.code == "sales_manager")
        assert permission.remark == ("人工维护" if role.code == "salesperson" else None)
    rows = {row.key: row for row in db.scalars(select(SystemSetting))}
    assert rows["default_min_margin"].value == {"ratio": 0}
    assert rows["default_min_margin"].description == "角色未配价格权限时的最低利润率"
    assert rows["approval_levels"].value == {"levels": [
        {"node": "manager", "label": "销售主管", "max_amount": None, "role_codes": ["sales_manager"]}
    ]}
    assert rows["approval_levels"].description == "保留说明"
    assert rows["default_target_margin"].value == {"ratio": .32}
    assert await policy.align(session, apply=True) == []
    logs = db.scalars(select(AuditLog).order_by(AuditLog.id)).all()
    assert len(logs) == len(preview)
    for log, plan in zip(logs, preview, strict=True):
        assert log.before_data == plan["before"] and log.after_data == plan["after"]
        assert log.source == "SYSTEM" and log.action == "align_quote_approval_policy"


@pytest.mark.parametrize("changed", [
    "version", "draft", "published", "unknown", "permission", "duplicate", "missing", "threshold", "levels",
])
async def test_drift_rejects_batch_before_any_writes(db, changed):
    seed(db)
    rule = db.get(ApprovalRule, 1)
    version = db.get(ApprovalRuleVersion, 1)
    if changed == "version":
        rule.published_version_no = 2
    elif changed == "draft":
        rule.description = "未发布修改"
    elif changed == "published":
        version.payload = {**version.payload, "priority": 11}
    elif changed == "unknown":
        rule.conditions = [*rule.conditions[:-1], {**rule.conditions[-1], "value": 0}]
        version.payload = {**version.payload, "conditions": rule.conditions}
    elif changed == "permission":
        db.get(PricePermission, 2).minimum_margin = Decimal(".07")
    elif changed == "duplicate":
        db.add(PricePermission(role_id=2))
    elif changed == "missing":
        db.delete(db.get(SystemSetting, 1))
    elif changed == "threshold":
        db.get(SystemSetting, 1).value = {"ratio": .12}
    elif changed == "levels":
        db.get(SystemSetting, 2).value = {"levels": [dict(policy._MANAGER, max_amount=1234)]}
    db.commit()
    for apply in (False, True):
        with pytest.raises(ValueError, match="已停止"):
            await policy.align(SyncSessionAsAsync(db), apply=apply)
        assert not db.new and not db.dirty
        assert db.scalar(select(AuditLog)) is None and rule.enabled


async def test_audit_failure_rolls_back_entire_transaction(db, monkeypatch):
    seed(db)

    async def fail(*args, **kwargs):
        if kwargs["business_type"] == "setting":
            raise RuntimeError("audit failed")
        await original(*args, **kwargs)

    original = policy.write_audit
    monkeypatch.setattr(policy, "write_audit", fail)
    with pytest.raises(RuntimeError, match="audit failed"), db.begin():
        await policy.align(SyncSessionAsAsync(db), apply=True)
    assert db.get(ApprovalRule, 1).enabled
    assert db.get(PricePermission, 2).minimum_margin == Decimal(".08")
    assert db.get(SystemSetting, 1).value == {"ratio": .15}
    assert db.scalar(select(AuditLog)) is None
