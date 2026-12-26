"""隔离 CRM 报价审批验收。仅使用一次性测试库、测试服务和初始化的账号及 SKU。

覆盖条件求值、规则管理与发布、试算、普通人工审批及拒绝、权限和有效约定价。
实际超权的报价无论金额和整单毛利均需人工审批，送审时无需填写运费。
"""

import asyncio
import json
import sys
import time
import urllib.error
import urllib.request
from _test_support import require_api_base, require_isolated_db

require_isolated_db()

BASE = require_api_base()
RUN = str(int(time.time()))[-6:]
FAILURES = []


def check(label, actual, expected):
    good = actual == expected
    print(f'  {"OK  " if good else "FAIL"} {label}: {actual!r}（期望 {expected!r}）')
    if not good:
        FAILURES.append(label)


def check_true(label, condition, detail=''):
    print(f'  {"OK  " if condition else "FAIL"} {label}{f"：{detail}" if detail else ""}')
    if not condition:
        FAILURES.append(label)


def call(method, path, token=None, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method)
    req.add_header('Content-Type', 'application/json')
    if token:
        req.add_header('Authorization', 'Bearer ' + token)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        text = e.read().decode('utf-8', 'replace')
        try:
            return e.code, json.loads(text)
        except json.JSONDecodeError:
            return e.code, {'code': None, 'message': text[:200]}


def login(username, password):
    return call('POST', '/auth/login', body={'username': username, 'password': password})[1]['data']['access_token']


# ---------------------------------------------------------------- 第 1 节：纯函数（不碰库）

def test_evaluate_conditions():
    from app.modules.approval import rules_engine

    print()
    print('=== 1. 条件求值纯函数 ===')
    ctx = {'gross_margin': 26.5, 'total_amount': 80000, 'customer_level': 'A',
           'customer_has_overdue': False}
    hit, detail = rules_engine.evaluate_conditions(
        [{'field': 'gross_margin', 'op': 'gte', 'value': 25},
         {'field': 'total_amount', 'op': 'lte', 'value': 100000}], ctx)
    check('全中', hit, True)
    check('明细条数', len(detail), 2)
    check('边界相等算命中', rules_engine.evaluate_conditions(
        [{'field': 'gross_margin', 'op': 'gte', 'value': 26.5}], ctx)[0], True)
    check('一条未中即未中', rules_engine.evaluate_conditions(
        [{'field': 'gross_margin', 'op': 'gte', 'value': 25},
         {'field': 'total_amount', 'op': 'lte', 'value': 50000}], ctx)[0], False)
    check('in 操作符', rules_engine.evaluate_conditions(
        [{'field': 'customer_level', 'op': 'in', 'value': ['A', 'B']}], ctx)[0], True)
    check('bool 相等', rules_engine.evaluate_conditions(
        [{'field': 'customer_has_overdue', 'op': 'eq', 'value': False}], ctx)[0], True)
    miss, miss_detail = rules_engine.evaluate_conditions(
        [{'field': 'concession_amount', 'op': 'lte', 'value': 1000}], ctx)
    check('缺字段视为未命中', miss, False)
    check('缺字段明细带说明', '视为未命中' in (miss_detail[0].get('note') or ''), True)
    check('未知字段未命中', rules_engine.evaluate_conditions(
        [{'field': 'not_a_field', 'op': 'gte', 'value': 1}], ctx)[0], False)
    check('账期识别：账期60天', rules_engine.payment_terms_days('账期60天，月结'), 60)
    check('账期识别：无数字', rules_engine.payment_terms_days('款到发货'), 0)


# ---------------------------------------------------------------- 清库

async def clean(verbose=False):
    from sqlalchemy import text

    from app.core.database import SessionLocal

    statements = [
        # 六阶段自动留痕/通知**必须排在最前面**：它们的判据是"挂在本套件 CHK 客户
        # 的报价/订单上"，而下面第 5、6 条就会把那些报价单删掉——一旦父表先没了，
        # 这几个子查询就查空、通知一条都删不掉（真踩过：每跑一轮留一批"待审批报价"）。
        ('自动留痕', f"delete from followups where followup_type='系统' and customer_id in (select id from customers where name like 'CHK{RUN}%')"),
        ('自动通知', "delete from notifications where business_id in "
                 "(select id from quotes where customer_id in "
                 f"(select id from customers where name like 'CHK{RUN}%')) "
                 "or business_id in "
                 "(select id from quote_versions where quote_id in "
                 "(select id from quotes where customer_id in "
                 f"(select id from customers where name like 'CHK{RUN}%'))) "
                 "or business_id in "
                 "(select id from sales_orders where customer_id in "
                 f"(select id from customers where name like 'CHK{RUN}%'))"),
        ('审批记录', "delete from approval_records where approval_instance_id in "
                 "(select id from approval_instances where business_id in "
                 "(select id from quote_versions where quote_id in "
                 f"(select id from quotes where customer_id in (select id from customers where name like 'CHK{RUN}%'))))"),
        ('审批实例', "delete from approval_instances where business_id in "
                 "(select id from quote_versions where quote_id in "
                 f"(select id from quotes where customer_id in (select id from customers where name like 'CHK{RUN}%')))"),
        ('报价明细', "delete from quote_items where quote_version_id in "
                 "(select id from quote_versions where quote_id in "
                 f"(select id from quotes where customer_id in (select id from customers where name like 'CHK{RUN}%')))"),
        # ⚠️ 发送记录与附加费用都要**先删**：前者指向版本（本套件有发送步骤），
        # 后者是本套件新增的"确认运费"夹具 —— 两者都有外键指向版本。
        ('发送记录', "delete from quote_send_logs where quote_version_id in "
                 "(select id from quote_versions where quote_id in "
                 f"(select id from quotes where customer_id in (select id from customers where name like 'CHK{RUN}%')))"),
        # 附加费用同上
        # 再提交审批，而 quote_charges.quote_version_id 有外键指向版本 ——
        # 少了这一段，删版本会撞 quote_charges_quote_version_id_fkey（实测）。
        # 这类「夹具多插了一张表就得同步清理」的连带，是套件最容易漏的地方。
        ('附加费用', "delete from quote_charges where quote_version_id in "
                 "(select id from quote_versions where quote_id in "
                 f"(select id from quotes where customer_id in (select id from customers where name like 'CHK{RUN}%')))"),
        ('报价版本', "delete from quote_versions where quote_id in "
                 f"(select id from quotes where customer_id in (select id from customers where name like 'CHK{RUN}%'))"),
        ('报价单', f"delete from quotes where customer_id in (select id from customers where name like 'CHK{RUN}%')"),
        ('客户特殊价', f"delete from customer_price_rules where remark = 'CHK{RUN}保护价'"),
        # 仅清理本次的测试规则，保留其他用例的数据。
        ('测试规则版本', "delete from approval_rule_versions where rule_id in "
                     f"(select id from approval_rules where name like 'CHK{RUN}%')"),
        ('测试规则', f"delete from approval_rules where name like 'CHK{RUN}%'"),
        ('通知', f"delete from notifications where title like '%CHK{RUN}%' or content like '%CHK{RUN}%'"),
        ('客户归属历史', f"delete from customer_owner_history where customer_id in (select id from customers where name like 'CHK{RUN}%')"),
        ('客户', f"delete from customers where name like 'CHK{RUN}%'"),
    ]
    async with SessionLocal() as s:
        for label, sql in statements:
            result = await s.execute(text(sql))
            if verbose and result.rowcount:
                print(f'  {result.rowcount:>4}  {label}')
        await s.commit()


# ---------------------------------------------------------------- 主流程

async def main():
    admin = login('admin', 'admin123')
    zhangsan = login('zhangsan', '123456')
    lisi = login('lisi', '123456')
    wangwu = login('wangwu', '123456')

    test_evaluate_conditions()

    print()
    print('=== 2. 规则目录 / 列表 / 沙盒 ===')
    status, res = call('GET', '/approval-rules/condition-fields', token=admin)
    check('条件字段目录', res.get('code'), 0)
    fields = {f['field'] for f in res['data']}
    check_true('字段目录齐', {'total_amount', 'gross_margin', 'customer_level',
                          'customer_has_overdue', 'concession_amount'} <= fields, str(fields))

    status, res = call('GET', '/approval-rules', token=admin)
    check('规则列表', res.get('code'), 0)
    enabled = [r['name'] for r in res['data'] if r['enabled']]
    check('默认没有生效的自动审批或加签规则', enabled, [])
    if enabled:
        return

    # 张三无 settings:manage，不能改规则；但能看（沙盒要用）
    status, res = call('POST', '/approval-rules', token=zhangsan,
                       body={'name': f'CHK{RUN}越权', 'kind': 'auto_pass', 'conditions': [
                           {'field': 'gross_margin', 'op': 'gte', 'value': 1}]})
    check('无 settings:manage 不能建规则', res.get('code'), 40301)

    print()
    print('=== 3. 规则 CRUD / 发布 / 版本 ===')
    status, res = call('POST', '/approval-rules', token=admin, body={
        'name': f'CHK{RUN}测试规则', 'kind': 'auto_pass', 'priority': 99,
        'conditions': [{'field': 'gross_margin', 'op': 'gte', 'value': 30}, {'field': 'customer_has_overdue', 'op': 'eq', 'value': True}],
        'description': '回归测试用'})
    check('建草稿', res.get('code'), 0)
    rule_id = res['data']['id']
    check('草稿未发布', res['data']['published_version_no'], 0)

    status, res = call('PATCH', f'/approval-rules/{rule_id}/enabled', token=admin, body={'enabled': True})
    check('未发布不能启用', res.get('code'), 40002)

    status, res = call('POST', f'/approval-rules/{rule_id}/publish?confirm=true', token=admin)
    check('发布 V1', res['data']['published_version_no'], 1)
    status, res = call('PATCH', f'/approval-rules/{rule_id}', token=admin, body={
        'name': f'CHK{RUN}测试规则', 'kind': 'auto_pass', 'priority': 98,
        'conditions': [{'field': 'gross_margin', 'op': 'gte', 'value': 35}, {'field': 'customer_has_overdue', 'op': 'eq', 'value': True}]})
    check_true('改草稿后标记有变更', res['data']['has_draft_changes'] is True, '')
    status, res = call('POST', f'/approval-rules/{rule_id}/publish?confirm=true', token=admin)
    check('发布 V2', res['data']['published_version_no'], 2)
    status, res = call('GET', f'/approval-rules/{rule_id}/versions', token=admin)
    check('版本历史两条', len(res['data']), 2)
    check_true('当前版本标记', res['data'][0]['is_current'] is True, '')

    status, res = call('POST', '/approval-rules', token=admin, body={
        'name': f'CHK{RUN}坏规则', 'kind': 'no_such_kind',
        'conditions': [{'field': 'gross_margin', 'op': 'gte', 'value': 1}]})
    check('未知 kind 被拒', res.get('code'), 40001)
    status, res = call('POST', '/approval-rules', token=admin, body={
        'name': f'CHK{RUN}坏条件', 'kind': 'auto_pass',
        'conditions': [{'field': 'gross_margin', 'op': 'in', 'value': 1}]})
    check('字段不支持的操作符被拒', res.get('code'), 40001)

    status, res = call('DELETE', f'/approval-rules/{rule_id}', token=admin)
    check('删除测试规则', res.get('code'), 0)

    # ------------------------------------------------ 准备报价材料
    print()
    print('=== 4. 造报价材料（客户/保护价/报价）===')
    status, res = call('POST', '/customers', token=admin,
                       body={'name': f'CHK{RUN}审批规则客户', 'level': 'A', 'region': '浙江'})
    check('建 A 级客户', res.get('code'), 0)
    customer_id = res['data']['id']

    # 客户转移给张三：报价以张三身份创建，必须他自己可见
    status, res = call('GET', '/users?keyword=zhangsan', token=admin)
    zhangsan_id = res['data']['items'][0]['id']
    status, res = call('POST', f'/customers/{customer_id}/transfer', token=admin,
                       body={'to_user_id': zhangsan_id})
    check('客户转移给张三', res.get('code'), 0)

    # seed 的 CR-500-3 出厂价 10 元，使用客户专属的保护价，不改动公共价格数据。
    status, res = call('GET', '/skus?keyword=CR-500-3&page_size=100', token=admin)
    sku = next(s for s in res['data']['items'] if s.get('sku_code') == 'CR-500-3')
    sku_id = sku['id']
    status, res = call('POST', '/customer-price-rules', token=admin, body={
        'customer_id': customer_id, 'sku_id': sku_id,
        'agreed_price': 110, 'minimum_price': 111, 'remark': f'CHK{RUN}保护价'})
    check('设客户保护价', res.get('code'), 0)
    price_rule_id = res['data']['id'] if res.get('code') == 0 else None

    def make_quote(price, qty):
        _, result = call('POST', '/quotes', token=zhangsan, body={
            'customer_id': customer_id, 'stock_lines': [
                {'sku_id': sku_id, 'quantity': qty, 'quoted_price': price}
            ],
        })
        check(f'创建报价 {price} × {qty}', result.get('code'), 0)
        if result.get('code') != 0:
            raise AssertionError(result.get('message'))
        return result['data']['version_id']

    # 高毛利小单、高毛利大单和亏损单都低于保护价，不能用整单毛利抵消。
    version_a = make_quote(100, 50)
    version_b = make_quote(8, 100)
    version_c = make_quote(100, 1200)

    def submit_and_fetch(version_id, reason):
        _, result = call('POST', f'/quote-versions/{version_id}/submit-approval',
                         token=zhangsan, body={'reason': reason})
        check('运费空白可提交审批', result.get('code'), 0)
        if result.get('code') != 0:
            raise AssertionError(result.get('message'))
        return result['data']

    # ------------------------------------------------ 沙盒
    print()
    print('=== 5. 沙盒试算（单 B：低毛利）===')
    status, res = call('POST', '/approval-rules/sandbox', token=zhangsan,
                       body={'quote_version_id': version_b})
    check('沙盒可跑', res.get('code'), 0)
    sandbox_b = res['data']
    check_true('上下文带综合毛利率', 'gross_margin' in sandbox_b['context'],
               str(sandbox_b['context'])[:160])
    check('无命中规则', [r['name'] for r in sandbox_b['rules'] if r['fired']], [])

    print('=== 6. 超权时一次人工审批，覆盖同意、拒绝及审批权限 ===')
    from urllib.parse import quote as urlquote
    for version_id, label, approve in [
        (version_a, '小额高毛利', True),
        (version_b, '低于成本', True),
        (version_c, '大额高毛利', True),
        (make_quote(8, 80), '低价拒绝', False),
    ]:
        submission = submit_and_fetch(version_id, label)
        check(f'{label}不可免审', submission.get('auto_passed'), False)
        path = f"/approvals/{submission['approval_id']}"
        _, result = call('GET', path, token=admin)
        check(f'{label}待人工审批', result['data']['status'], 'pending')
        check('主管处理', result['data']['current_node'], 'manager')
        check('没有附加财务节点', result['data']['summary'].get('co_sign'), None)
        if version_id == version_b:
            for who, token in [('财务', wangwu), ('申请业务员', zhangsan)]:
                _, denied = call('POST', path + '/approve', token=token)
                check(f'{who}不能代批主管节点', denied.get('code'), 40301)
        action = '/approve' if approve else '/reject?comment=' + urlquote('价格过低')
        _, result = call('POST', path + action, token=lisi)
        check('主管处理成功', result.get('code'), 0)
        expected = 'approved' if approve else 'rejected'
        _, result = call('GET', path, token=admin)
        check('一次审批结束', result['data']['status'], expected)
        check_true('无免审或会签记录', all(
            r['action'] != 'auto_pass' and r.get('node_code') != 'co_sign'
            for r in result['data']['records']
        ))
        _, result = call('GET', f'/quote-versions/{version_id}', token=zhangsan)
        check('报价同步审批结果', result['data']['version']['approval_status'], expected)

    print('=== 7. 有效客户约定价无需审批 ===')
    agreed_version = make_quote(110, 1)
    agreed = submit_and_fetch(agreed_version, '按客户约定报价')
    _, result = call('GET', f'/quote-versions/{agreed_version}', token=zhangsan)
    check('约定价报价已确认', result['data']['version']['approval_status'], 'approved')
    check('不生成审批单', agreed.get('approval_id'), None)
    check('无需规则自动批准', agreed.get('auto_passed'), False)

    # ------------------------------------------------ 清理保护价
    if price_rule_id:
        status, res = call('DELETE', f'/customer-price-rules/{price_rule_id}', token=admin)
        check('清理客户保护价', res.get('code'), 0)


if __name__ == '__main__':
    async def _driver():
        print('=== 清库（跑前）===')
        await clean(verbose=True)
        print()
        try:
            await main()
        finally:
            print()
            print('=== 清库（跑后）===')
            await clean(verbose=True)

    asyncio.run(_driver())
    print()
    if FAILURES:
        print(f'FAILED（{len(FAILURES)}）: {FAILURES}')
        sys.exit(1)
    print('全部通过')
