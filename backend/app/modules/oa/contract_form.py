"""Use the active OA contract definition for CRM submission fields."""
from sqlalchemy import select
from app.core.errors import AppError, ErrorCode
from app.modules.oa import client, service
from app.modules.file.model import BusinessFile, FileRecord
from app.modules.file.storage import absolute_path

# Facts fixed when uploading the contract or derived from its formal business basis.
LOCKED = {'applicant_name', 'department', 'contract_name', 'contract_files', 'start_type',
          'contract_number', 'contract_number_rule_type', 'contract_number_rule_fix',
          'contract_amount', 'contract_amount_type', 'contract_mine_info', 'contract_opposite_info',
          'contract_biz_id', 'contract_operation_status', 'contract_performance_status', 'generated_number'}


SOURCE_CODE = 'form-dccc0c7614584d1692414c167221b0cd'
PARTIES = {
    'our_parties': ('contract_mine_info', 'mine_company_name'),
    'other_parties': ('contract_opposite_info', 'opposite_company_name'),
}
SOURCE_FIELDS = {
    'contract_classify_cascade': 'file_category', 'contract_number_rule_type': 'number_method',
    'contract_number': 'manual_number', 'contract_number_rule_fix': 'number_rule',
    'contract_amount_type': 'amount_type', 'contract_term_type': 'term_type',
    'contract_period_start_date': 'start_date', 'contract_period_end_date': 'end_date',
    'contract_archive': 'archiver', 'contract_description': 'contract_note',
    'contract_attachments': 'additional_files', 'contract_mine_info': 'our_parties',
    'contract_opposite_info': 'other_parties', 'contract_seal_type': 'seal_types',
    'contract_sign_mode': 'sign_method', 'contract_sign_date': 'signed_on',
}


def contract_party_rows(value, primary_name, *, require_names=False):
    """Keep the CRM contract's primary party and preserve additional OA rows."""
    if not isinstance(value, list) or not 1 <= len(value) <= 100:
        raise AppError(ErrorCode.PARAM_ERROR, '每方合同主体须有 1 至 100 条信息', 422)
    result = []
    for index, row in enumerate(value):
        if not isinstance(row, dict):
            raise AppError(ErrorCode.PARAM_ERROR, '合同主体信息格式无效', 422)
        name = primary_name if index == 0 else row.get('name', '')
        contact = row.get('contact', '')
        if (not isinstance(name, str) or not isinstance(contact, str)
                or len(name) > 10000 or len(contact) > 10000):
            raise AppError(ErrorCode.PARAM_ERROR, '合同主体或联系人格式无效', 422)
        if require_names and not name.strip():
            raise AppError(ErrorCode.REQUIRED_FIELD_MISSING, f'请填写第 {index + 1} 条签约主体名称', 422)
        result.append({'name': name.strip(), 'contact': contact.strip()})
    return result


def locked_fields(template):
    return ({SOURCE_FIELDS.get(key, key) for key in LOCKED}
            if template.get('code') == SOURCE_CODE else LOCKED)


def source_defaults(template, defaults):
    if template.get('code') != SOURCE_CODE:
        return defaults
    mapped = {SOURCE_FIELDS.get(key, key): value for key, value in defaults.items()}
    if mapped.get('file_category') in {'销售合同', '采购合同'}:
        mapped['file_category'] = '合同 / ' + mapped['file_category']
    for key, old in [('our_parties', 'mine_company_name'), ('other_parties', 'opposite_company_name')]:
        mapped[key] = [{'name': row.get(old, ''), 'contact': row.get('contact', '')}
                       for row in defaults.get('contract_mine_info' if key == 'our_parties' else 'contract_opposite_info', [])]
    return {field['id']: mapped[field['id']] for field in template['fields']
            if field['id'] in mapped
            and (field['id'] != 'file_category' or mapped['file_category'] in field.get('options', []))}


async def active_template(user, *, applicant=None, actor=None):
    identity, code = service._template_config()
    if applicant is None:
        applicant = await client.resolve_applicant(user, actor=actor)
    if not applicant:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "请联系管理员为当前账号绑定天初 OA 人员", 422)
    try:
        templates = await client.list_templates(applicant)
    except (client.OaError, client.OaNotConfigured, client.OaUnknownOutcome) as exc:
        raise AppError(ErrorCode.EXTERNAL_ERROR, '天初 OA 合同表单暂时无法读取，请稍后重试', 502) from exc
    matches = [t for t in templates if (t['id'] == identity if identity else t['code'] == code)]
    if not matches:
        raise AppError(ErrorCode.NOT_FOUND, '天初 OA 合同模板不存在或无发起权限', 422)
    return max(matches, key=lambda t: t['version'])


def form_fields(template, *, has_amount=False):
    locked = locked_fields(template)
    if not has_amount:
        locked = locked - {'amount_type', 'contract_amount_type', 'contract_amount'}
    return [{**field, 'locked': field['id'] in locked,
             'editable_contact': template.get('code') == SOURCE_CODE and field['id'] in PARTIES}
            for field in template['fields']]


async def submission_form(session, actor, doc):
    from app.modules.user.model import User
    from app.modules.oa.inquiry import _department_name
    user = await session.get(User, actor.id)
    template = await active_template(user, actor=actor)
    # 归属部门以天初为准：天初里每位申请人都有完整部门，CRM 的部门表可能没有对应项。
    identity = template.get('applicant') or {}
    department = identity.get('department_name') or await _department_name(session, user)
    filled = doc.filled_data or {}
    amount = await service._contract_amount(session, doc)
    defaults = {f['id']: f['default'] for f in template['fields'] if 'default' in f}
    defaults.update({
        'applicant_name': identity.get('name') or user.name, 'department': department,
        'contract_name': doc.title, 'contract_files': '已上传的合同正文原文件',
        'start_type': '上传文件发起',
        'contract_number': filled.get('_contract_number') or doc.doc_no,
        'contract_number_rule_type': '选择已有合同编号规则' if filled.get('_contract_number_rule_type') == 'rule' else '手动填写',
        'contract_number_rule_fix': filled.get('_contract_number_rule_fix') or '系统默认规则',
        'contract_amount_type': '' if amount is None else '收入',
        'contract_amount': '' if amount is None else str(amount),
        'contract_term_type': '固定期限' if doc.expiry_date else '',
        'contract_period_start_date': str(doc.effective_date or ''),
        'contract_period_end_date': str(doc.expiry_date or ''),
        'contract_mine_info': [{'mine_company_name': filled.get('_our_company') or ''}],
        'contract_opposite_info': [{'opposite_company_name': filled.get('_counterparty_name') or ''}],
        'contract_classify_cascade': '月结协议' if doc.doc_type == 'monthly' else '销售合同',
        'contract_biz_id': '审批生成后自动带入', 'contract_operation_status': '待审批',
        'contract_performance_status': '尚未履约',
    })
    from app.modules.contract.amounts import SOURCE_KEY
    fields = form_fields(template, has_amount=amount is not None and filled.get(SOURCE_KEY) != 'oa_manual')
    locked = {field['id'] for field in fields if field['locked']}
    defaults = source_defaults(template, defaults)
    saved_fields = filled.get('_oa_fields') or {}
    defaults.update({k: v for k, v in saved_fields.items() if k not in locked})
    if template.get('code') == SOURCE_CODE:
        for key in PARTIES:
            if key in saved_fields and defaults.get(key):
                defaults[key] = contract_party_rows(saved_fields[key], defaults[key][0]['name'])
    return {**client.template_metadata(template), 'fields': fields, 'defaults': defaults,
            'people': template.get('people', [])}


async def apply_extra_fields(session, user, doc, payload, extras, *, uploads=None, template=None, applicant=None):
    template = template if template is not None else await active_template(user, applicant=applicant)
    definitions = {f['id']: f for f in template['fields']}
    editable_parties = set(PARTIES) & set(definitions) if template.get('code') == SOURCE_CODE else set()
    invalid = set(extras) - ((set(definitions) - locked_fields(template)) | editable_parties)
    if invalid:
        raise AppError(ErrorCode.PARAM_ERROR, '不可修改的合同字段：' + '、'.join(sorted(invalid)), 422)
    for key, value in extras.items():
        if key in editable_parties:
            source_key, name_key = PARTIES[key]
            primary = payload['fields'][source_key][0][name_key]
            payload['fields'][key] = contract_party_rows(value, primary, require_names=True)
            continue
        if definitions[key]['type'] == 'attachment':
            if not isinstance(value, list) or any(type(v) is not int for v in value) or len(value) > 30:
                raise AppError(ErrorCode.PARAM_ERROR, '附件选择无效', 422)
            ids = list(dict.fromkeys(value))
            rows = (await session.execute(select(FileRecord).join(BusinessFile, BusinessFile.file_id == FileRecord.id).where(
                BusinessFile.business_type == 'contract', BusinessFile.business_id == doc.id, FileRecord.id.in_(ids)))).scalars().unique().all()
            if {row.id for row in rows} != set(ids):
                raise AppError(ErrorCode.PARAM_ERROR, '所选附件不属于当前合同', 422)
            attachments = []
            if rows and applicant is None:
                applicant = await client.resolve_applicant(user)
            for row in rows:
                path = absolute_path(row.object_key)
                if not path.is_file() or path.stat().st_size != row.size:
                    raise AppError(ErrorCode.PARAM_ERROR, '合同附件缺失或不完整，请重新上传', 422)
                if uploads is None:
                    saved = await client.upload_file(applicant, row.file_name, path.read_bytes(), row.mime_type)
                else:
                    saved = await uploads.stage(applicant, row.file_name, path, row.mime_type)
                attachments.append(str(saved['id']))
            payload['attachment_ids'].extend(attachments)
            value = attachments
        payload['fields'][key] = value
