"""在 backend 下运行 python -m scripts.align_quote_approval_policy 预览，显式 --apply 才写入。

只迁移已知的报价初始配置。遇到自定义启用规则、发布版本不符或配置漂移时整批停止。
"""

import argparse
import asyncio
import json
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import json_safe, write_audit
from app.modules.approval.model import ApprovalRule, ApprovalRuleVersion
from app.modules.pricing.model import PricePermission
from app.modules.settings.model import SystemSetting
from app.modules.settings.service import validate_setting_value
from app.modules.user.model import Role

# 两版历史 seed 固定在这里，不能随今后的默认值漂移。
_ROLE_DEFAULTS = {
    "admin": (Decimal("0"), None, "管理员不受价格限制（不设折扣上限）"),
    "sales_manager": (Decimal(".08"), Decimal(".15"), "占位值：主管可审批低价报价，折扣上限 15%"),
    "salesperson": (Decimal(".15"), Decimal(".10"), "占位值：业务员低于 15% 利润率或折扣超 10% 需审批"),
    "product_reviewer": (Decimal(".15"), Decimal(".10"), "占位值：评审岗不参与报价，按最严档位"),
}
_MANAGER = {"node": "manager", "label": "销售主管", "role_codes": ["sales_manager"], "max_amount": 50000}
_DIRECTOR = {"node": "director", "label": "销售经理", "role_codes": ["sales_manager"], "max_amount": None}
_SETTINGS = {
    "default_min_margin": (
        [{"ratio": 0.15}], {"ratio": 0},
        "角色未配价格权限时的最低利润率（0.15=15%）", "角色未配价格权限时的最低利润率",
    ),
    "approval_levels": (
        [{"levels": [_MANAGER]}, {"levels": [_MANAGER, _DIRECTOR]}],
        {"levels": [{**_MANAGER, "max_amount": None}]},
        "审批分级：报价总额不超过 max_amount 走到该级；max_amount 为 null 表示兜底",
        "报价超出价格权限时默认由销售主管审批，不设金额上限",
    ),
}


def _rule(name, kind, priority, conditions, action=None):
    return {
        "name": name, "kind": kind, "priority": priority, "action": action or {},
        "conditions": [{"field": k, "op": op, "value": v} for k, op, v in conditions],
    }


_NO_OVERDUE = ("customer_has_overdue", "eq", False)
_SMALL = ("concession_amount", "lte", 1000)
_HIGH = ("gross_margin", "gte", 25)
_RULE_DEFAULTS = [
    _rule("高毛利小额自动免审", "auto_pass", 10, [_HIGH, ("total_amount", "lte", 100000), _NO_OVERDUE]),
    _rule("小额让价极速通道", "express", 20, [("gross_margin", "gte", 22), _SMALL, _NO_OVERDUE]),
    _rule("小额让价极速通道", "express", 20, [
        ("gross_margin", "gt", 22), ("gross_margin", "lt", 25), _SMALL, _NO_OVERDUE,
    ]),
    _rule("小额让价极速通道（高毛利大额报价）", "express", 21, [
        _HIGH, ("total_amount", "gt", 100000), _SMALL, _NO_OVERDUE,
    ]),
    *[
        _rule("低毛利强制财务会签", "exception_route", 30, [("gross_margin", "lte", 22)],
              {"add_node_label": "财务会签", "veto": True, **route})
        for route in ({"add_node_role_codes": ["finance"]}, {"add_node_permission": "quote:finance_approve"})
    ],
]


def _matches(value, candidates):
    # JSON 布尔值与数字不能混同，如 False 和 0。
    return any(json.dumps(value, sort_keys=True) == json.dumps(c, sort_keys=True) for c in candidates)


async def align(session: AsyncSession, *, apply: bool = False) -> list[dict]:
    """调用方持有独立事务。全部检查通过后才允许修改和写审计。"""
    if session.get_bind().dialect.name == "postgresql":
        if apply:
            # 配置表很小，短时锁表同时防止并发新增规则或同角色重复配置，普通查询仍可读。
            await session.execute(text("SET LOCAL lock_timeout = '5s'"))
            await session.execute(text(
                "LOCK TABLE roles, price_permissions, system_settings, approval_rules, "
                "approval_rule_versions IN SHARE ROW EXCLUSIVE MODE"
            ))
        else:
            await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))

    changes = []

    def plan(row, kind, identity, **updates):
        before = {key: getattr(row, key) for key in updates}
        if before != updates:
            changes.append((row, updates, {
                "business_type": kind, "business_id": row.id,
                "before": json_safe({**identity, **before}), "after": json_safe({**identity, **updates}),
            }))

    seen = set()
    rules = await session.scalars(select(ApprovalRule).where(ApprovalRule.enabled.is_(True)).order_by(ApprovalRule.id))
    for rule in rules:
        versions = (await session.scalars(select(ApprovalRuleVersion).where(
            ApprovalRuleVersion.rule_id == rule.id
        ))).all()
        spec = {k: getattr(rule, k) for k in ("name", "kind", "priority", "conditions", "action")}
        if (
            rule.name in seen or rule.published_version_no != 1
            or len(versions) != 1 or versions[0].version_no != 1
            or not _matches(versions[0].payload, [{**spec, "description": rule.description}])
            or not _matches(spec, _RULE_DEFAULTS)
        ):
            raise ValueError(f"启用规则「{rule.name}」与初始发布配置不符，已停止")
        seen.add(rule.name)
        plan(rule, "approval_rule", {**spec, "published_version_no": 1}, enabled=False)

    roles = (await session.execute(
        select(Role, PricePermission).join(PricePermission, Role.id == PricePermission.role_id)
        .where(Role.code.in_(_ROLE_DEFAULTS)).order_by(Role.code)
    )).all()
    if sorted(role.code for role, _ in roles) != sorted(_ROLE_DEFAULTS):
        raise ValueError("初始角色价格权限缺失或重复，已停止")
    for role, permission in roles:
        margin, discount, remark = _ROLE_DEFAULTS[role.code]
        current = permission.minimum_margin, permission.discount_limit
        if (role.status != "active" or permission.status != "active"
                or current not in ((margin, discount), (Decimal("0"), None))):
            raise ValueError(f"角色「{role.code}」价格权限已变更，已停止")
        plan(permission, "price_permission", {"role_code": role.code, "can_approve": permission.can_approve},
             minimum_margin=Decimal("0"), discount_limit=None,
             **({"remark": None} if permission.remark == remark else {}))

    for key, (old, target, old_description, description) in _SETTINGS.items():
        setting = await session.scalar(select(SystemSetting).where(SystemSetting.key == key))
        if setting is None or not _matches(setting.value, [*old, target]):
            raise ValueError(f"系统设置「{key}」缺失或已变更，已停止")
        await validate_setting_value(session, key, target)
        plan(setting, "setting", {"key": key}, value=target,
             **({"description": description} if setting.description == old_description else {}))

    if apply:
        for row, updates, audit in changes:
            for key, value in updates.items():
                setattr(row, key, value)
            if isinstance(row, SystemSetting):
                row.updated_at, row.updated_by = datetime.now(UTC), None
            await write_audit(session, operator_id=None, source="SYSTEM", action="align_quote_approval_policy", **audit)
        await session.flush()
    return [audit for _, _, audit in changes]


async def _main(apply: bool):
    from app.core.database import SessionLocal, engine

    try:
        async with SessionLocal.begin() as session:
            changes = await align(session, apply=apply)
        print(json.dumps({"applied": apply, "count": len(changes), "changes": changes}, ensure_ascii=False, indent=2))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--apply", action="store_true", help="核对并在同一事务内应用配置，默认仅预览")
    asyncio.run(_main(parser.parse_args().apply))
