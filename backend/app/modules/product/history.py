"""产品卡只返回可展示的差异，不把通用审计快照发送给产品查看者。"""
from decimal import Decimal

from sqlalchemy import or_, select

from app.core.audit import AuditLog
from app.modules.settings.model import DictionaryItem
from app.modules.user.model import Department, User

FIELDS = {
    'name': '名称', 'short_name': '简称', 'remark': '产品备注', 'department_id': '归属部门',
    'product_category_code': '产品分类', 'style_category_code': '款式分类',
    'sku_code': '商品编码', 'specification': '规格', 'color': '颜色', 'material': '材质',
    'standard_package': '标配清单', 'carton_qty': '装箱数',
    'carton_weight': '整箱毛重（kg）', 'unit_gross_weight': '单件毛重（kg）',
    'unit_net_weight': '单件净重（kg）', 'moq': '起订量', 'lead_time_days': '交期（天）',
    'selling_point_1': '卖点 1', 'selling_point_2': '卖点 2', 'selling_point_3': '卖点 3',
    'usage_scenario': '适用场景', 'competitor_diff': '对标竞品／差异点', 'reviewer': '审核人',
}
DIMENSIONS = {f'{prefix}_{key}': f'{box}{label}（cm）'
              for prefix, box in [('bulk', '内箱'), ('carton', '外箱')]
              for key, label in [('length', '长'), ('width', '宽'), ('height', '高')]}
FIELDS.update(DIMENSIONS)
ACTIONS = {'create': '新建', 'update': '修改资料', 'clear_sku_code': '删除编码',
           'enable': '启用', 'disable': '停用', 'restore': '恢复', 'jst_photo': '回传商品图'}


CATEGORY_TYPES = {'product_category_code': 'product_category', 'style_category_code': 'product_style_category'}


def display(key, value, departments, categories):
    if value is None or value == '':
        return '未维护'
    if key in CATEGORY_TYPES:
        return categories.get((CATEGORY_TYPES[key], value)) or '分类名称已不可用'
    if key == 'department_id':
        return departments.get(str(value), '原部门已不可用')
    if key in DIMENSIONS:
        return format((Decimal(str(value)) / 10).normalize(), 'f')
    return str(value)


async def card_history(session, product_id, sku_id, page, size):
    scope = [(AuditLog.business_type == 'product') & (AuditLog.business_id == product_id)]
    if sku_id is not None:
        scope.append((AuditLog.business_type == 'sku') & (AuditLog.business_id == sku_id))
    stmt = (select(AuditLog, User.name).outerjoin(User, User.id == AuditLog.operator_id)
            .where(or_(*scope), AuditLog.action.in_(ACTIONS))
            .order_by(AuditLog.id.desc()).offset((page - 1) * size).limit(size + 1))
    rows = (await session.execute(stmt)).all()
    ids = {int(data['department_id']) for log, _ in rows
           for data in (log.before_data, log.after_data)
           if isinstance(data, dict) and str(data.get('department_id')).isdigit()}
    departments = {}
    if ids:
        departments = {str(i): name for i, name in (await session.execute(
            select(Department.id, Department.name).where(Department.id.in_(ids)))).all()}
    # 历史记录也解析已停用分类，每页只查询一次。
    codes = {data[key] for log, _ in rows[:size] for data in (log.before_data, log.after_data)
             for key in CATEGORY_TYPES if isinstance(data, dict) and data.get(key)}
    categories = {}
    if codes:
        query = select(DictionaryItem.type, DictionaryItem.code, DictionaryItem.label).where(
            DictionaryItem.type.in_(list(CATEGORY_TYPES.values())), DictionaryItem.code.in_(codes))
        categories = {(kind, code): label for kind, code, label in (await session.execute(query)).all()}
    items = []
    for log, name in rows[:size]:
        before, after = log.before_data or {}, log.after_data or {}
        action = ACTIONS[log.action]
        changes = []
        if log.action == 'jst_photo':
            action += '（已确认）' if after.get('result') == 'confirmed' else '（未确认）'
        if log.action in ('update', 'clear_sku_code'):
            for key, label in FIELDS.items():
                if key not in after or key not in before or before[key] == after[key]:
                    continue
                old, new = (display(key, data[key], departments, categories) for data in (before, after))
                if old != new or key in CATEGORY_TYPES:
                    changes.append(dict(label=label, old=old, new=new))
        items.append(dict(id=log.id, time=log.created_at, operator=name or (
            '系统' if log.operator_id is None else '原操作人已不可用'),
            scope='产品' if log.business_type == 'product' else '当前规格',
            action=action, changes=changes))
    return dict(items=items, has_more=len(rows) > size)
