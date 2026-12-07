/**
 * 我方签约主体档案（2026-12-06）。
 *
 * 为什么要有这一页：合同抬头上的「乙方名称 / 统一社会信用代码 / 开户行 / 账号」
 * 以前是经办人每次手打，31 家主体来回切，打错一个数字就是一份错合同。
 * 现在档案存一次，合同页选一下就能带出来。
 *
 * 这一页只管"档案"：增、改、设默认、停用。合同怎么用不在这里。
 */

import { useState, type ReactNode } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Button, Input, Modal, Popconfirm, Table, TextArea, Toast } from '@douyinfe/semi-ui'
import type { TagTone } from '../../shared/types'
import StatusDot from '../../shared/components/StatusDot'
import { ApiError } from '../../shared/api/client'
import {
  createCompanySubject,
  listCompanySubjects,
  setDefaultCompanySubject,
  updateCompanySubject,
  type CompanySubject,
  type CompanySubjectInput,
} from '../../shared/api/company'

/** 弹窗里的一张表单。空串统一转 null，避免库里出现""和 NULL 两套空值。 */
type SubjectForm = {
  name: string
  short_name: string
  credit_code: string
  address: string
  phone: string
  legal_person: string
  bank_name: string
  bank_account: string
  remark: string
  is_default: boolean
}

const EMPTY_FORM: SubjectForm = {
  name: '',
  short_name: '',
  credit_code: '',
  address: '',
  phone: '',
  legal_person: '',
  bank_name: '',
  bank_account: '',
  remark: '',
  is_default: false,
}

function toForm(row: CompanySubject): SubjectForm {
  return {
    name: row.name,
    short_name: row.short_name ?? '',
    credit_code: row.credit_code ?? '',
    address: row.address ?? '',
    phone: row.phone ?? '',
    legal_person: row.legal_person ?? '',
    bank_name: row.bank_name ?? '',
    bank_account: row.bank_account ?? '',
    remark: row.remark ?? '',
    is_default: row.is_default,
  }
}

function trimOrNull(value: string): string | null {
  const text = value.trim()
  return text ? text : null
}

export default function CompanySubjectsPanel() {
  const queryClient = useQueryClient()
  const [keyword, setKeyword] = useState('')
  const [editing, setEditing] = useState<CompanySubject | null>(null)
  const [creating, setCreating] = useState(false)
  const [form, setForm] = useState<SubjectForm>(EMPTY_FORM)
  const [saving, setSaving] = useState(false)

  const listQuery = useQuery({
    queryKey: ['company-subjects', 'all'],
    queryFn: () => listCompanySubjects(true),
  })

  const rows = (listQuery.data ?? []).filter((row) => {
    const text = keyword.trim()
    if (!text) return true
    return [row.name, row.short_name, row.credit_code].some((v) => (v ?? '').includes(text))
  })

  const refreshed = () => {
    queryClient.invalidateQueries({ queryKey: ['company-subjects'] })
  }

  const defaultMutation = useMutation({
    mutationFn: (id: number) => setDefaultCompanySubject(id),
    onSuccess: () => {
      Toast.success('已设为默认主体')
      refreshed()
    },
    onError: (error: unknown) => {
      Toast.error(error instanceof ApiError ? error.message : '设置默认失败')
    },
  })

  const statusMutation = useMutation({
    mutationFn: (row: CompanySubject) =>
      updateCompanySubject(row.id, { status: row.status === 'active' ? 'disabled' : 'active' }),
    onSuccess: () => {
      Toast.success('已更新状态')
      refreshed()
    },
    onError: (error: unknown) => {
      Toast.error(error instanceof ApiError ? error.message : '更新失败')
    },
  })

  const openCreate = () => {
    setForm(EMPTY_FORM)
    setEditing(null)
    setCreating(true)
  }

  const openEdit = (row: CompanySubject) => {
    setForm(toForm(row))
    setEditing(row)
    setCreating(false)
  }

  const closeModal = () => {
    setCreating(false)
    setEditing(null)
  }

  const submit = async () => {
    if (!form.name.trim()) {
      Toast.warning('公司全称必须填：合同抬头上没有全称就没法用')
      return
    }
    const payload: CompanySubjectInput = {
      name: form.name.trim(),
      short_name: trimOrNull(form.short_name),
      credit_code: trimOrNull(form.credit_code),
      address: trimOrNull(form.address),
      phone: trimOrNull(form.phone),
      legal_person: trimOrNull(form.legal_person),
      bank_name: trimOrNull(form.bank_name),
      bank_account: trimOrNull(form.bank_account),
      remark: trimOrNull(form.remark),
      is_default: form.is_default,
    }
    setSaving(true)
    try {
      if (editing) {
        await updateCompanySubject(editing.id, payload)
        Toast.success('已保存')
      } else {
        await createCompanySubject(payload)
        Toast.success('已新增主体')
      }
      refreshed()
      closeModal()
    } catch (error) {
      Toast.error(error instanceof ApiError ? error.message : '保存失败')
    } finally {
      setSaving(false)
    }
  }

  const columns = [
    {
      title: '公司全称',
      dataIndex: 'name',
      render: (name: string, row: CompanySubject) => (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
          <span style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
            {name}
            {row.is_default && <StatusDot tone={'green' as TagTone} label="默认" />}
            {row.status === 'disabled' && <StatusDot tone={'grey' as TagTone} label="已停用" />}
          </span>
          <span style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
            {row.short_name ? `${row.short_name} · ` : ''}
            {row.credit_code ?? '税号未填'}
          </span>
        </div>
      ),
    },
    {
      title: '开户行 / 账号',
      width: 260,
      render: (_: unknown, row: CompanySubject) => (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
          <span style={{ fontSize: 13 }}>{row.bank_name ?? '—'}</span>
          <span style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>{row.bank_account ?? '—'}</span>
        </div>
      ),
    },
    {
      title: '联系信息',
      width: 200,
      render: (_: unknown, row: CompanySubject) => (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
          <span style={{ fontSize: 13 }}>{row.legal_person ? `法人 ${row.legal_person}` : '法人未填'}</span>
          <span style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>{row.phone ?? '电话未填'}</span>
        </div>
      ),
    },
    {
      title: '操作',
      width: 190,
      render: (_: unknown, row: CompanySubject) => (
        <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
          <Button theme="borderless" size="small" onClick={() => openEdit(row)}>
            编辑
          </Button>
          {!row.is_default && row.status === 'active' && (
            <Button
              theme="borderless"
              size="small"
              loading={defaultMutation.isPending && defaultMutation.variables === row.id}
              onClick={() => defaultMutation.mutate(row.id)}
            >
              设为默认
            </Button>
          )}
          <Popconfirm
            title={row.status === 'active' ? '停用这个主体？' : '重新启用这个主体？'}
            content={
              row.status === 'active'
                ? '停用后合同页不再出现在下拉里，已导出的合同不受影响。'
                : '启用后合同页可以重新选到这一家。'
            }
            onConfirm={() => statusMutation.mutate(row)}
          >
            <Button theme="borderless" size="small" type="danger">
              {row.status === 'active' ? '停用' : '启用'}
            </Button>
          </Popconfirm>
        </div>
      ),
    },
  ]

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 12, flexWrap: 'wrap' }}>
        <Input
          placeholder="搜公司全称、简称或税号"
          value={keyword}
          onChange={setKeyword}
          style={{ width: 280 }}
          showClear
        />
        <span style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
          共 {rows.length} 家；合同页只会列出启用状态的主体
        </span>
        <span style={{ flex: 1 }} />
        <Button theme="solid" onClick={openCreate}>
          新增主体
        </Button>
      </div>

      <Table
        rowKey="id"
        columns={columns}
        dataSource={rows}
        loading={listQuery.isLoading}
        pagination={false}
        size="small"
        empty={
          <div style={{ padding: '24px 0', color: 'var(--crm-text-3)', fontSize: 13 }}>
            还没有签约主体。点右上角「新增主体」，或让管理员跑一次《公司主体信息》导入。
          </div>
        }
      />

      <Modal
        title={editing ? '编辑签约主体' : '新增签约主体'}
        visible={creating || Boolean(editing)}
        onCancel={closeModal}
        onOk={submit}
        confirmLoading={saving}
        okText="保存"
        cancelText="取消"
        width={640}
      >
        <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 12 }}>
          <Field label="公司全称" required span={2}>
            <Input
              value={form.name}
              placeholder="与营业执照一致"
              onChange={(value) => setForm((prev) => ({ ...prev, name: value }))}
            />
          </Field>
          <Field label="内部简称">
            <Input
              value={form.short_name}
              placeholder="下拉里显示的短名，可空"
              onChange={(value) => setForm((prev) => ({ ...prev, short_name: value }))}
            />
          </Field>
          <Field label="统一社会信用代码">
            <Input
              value={form.credit_code}
              placeholder="18 位"
              onChange={(value) => setForm((prev) => ({ ...prev, credit_code: value }))}
            />
          </Field>
          <Field label="法定代表人">
            <Input
              value={form.legal_person}
              onChange={(value) => setForm((prev) => ({ ...prev, legal_person: value }))}
            />
          </Field>
          <Field label="联系电话">
            <Input
              value={form.phone}
              onChange={(value) => setForm((prev) => ({ ...prev, phone: value }))}
            />
          </Field>
          <Field label="开户行" span={2}>
            <Input
              value={form.bank_name}
              placeholder="例如：中国银行义乌市支行"
              onChange={(value) => setForm((prev) => ({ ...prev, bank_name: value }))}
            />
          </Field>
          <Field label="基本户账号" span={2}>
            <Input
              value={form.bank_account}
              onChange={(value) => setForm((prev) => ({ ...prev, bank_account: value }))}
            />
          </Field>
          <Field label="注册/通讯地址" span={2}>
            <Input
              value={form.address}
              onChange={(value) => setForm((prev) => ({ ...prev, address: value }))}
            />
          </Field>
          <Field label="备注" span={2}>
            <TextArea
              value={form.remark}
              autosize={{ minRows: 1, maxRows: 3 }}
              onChange={(value) => setForm((prev) => ({ ...prev, remark: value }))}
            />
          </Field>
        </div>
        <label style={{ display: 'flex', alignItems: 'center', gap: 8, marginTop: 14, fontSize: 13 }}>
          <input
            type="checkbox"
            checked={form.is_default}
            onChange={(event) => setForm((prev) => ({ ...prev, is_default: event.target.checked }))}
          />
          设为默认主体（全局只能有一家；合同页打开时默认选它）
        </label>
      </Modal>
    </div>
  )
}

/** 表单小标签：左侧标题 + 右侧控件，出错时不用靠 placeholder 才看得出是什么字段。 */
function Field({
  label,
  required,
  span,
  children,
}: {
  label: string
  required?: boolean
  span?: number
  children: ReactNode
}) {
  return (
    <label style={{ gridColumn: span === 2 ? '1 / -1' : undefined, display: 'block' }}>
      <span style={{ display: 'block', fontSize: 12, color: 'var(--crm-text-3)', marginBottom: 4 }}>
        {label}
        {required && <span style={{ color: 'var(--crm-danger, #d4380d)', marginLeft: 2 }}>*</span>}
      </span>
      {children}
    </label>
  )
}
