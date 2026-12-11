import { useState } from 'react'
import { Link, useLocation, useNavigate, useSearchParams } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Banner, Button, Modal, Pagination, Select, Tag, TextArea, Toast } from '@douyinfe/semi-ui'

import PageHeader from '../../shared/components/PageHeader'
import { useRememberedPageSize } from '../../shared/components/AppPagination'
import SectionCard from '../../shared/components/SectionCard'
import EmptyState from '../../shared/components/EmptyState'
import FormLabel from '../../shared/components/FormLabel'
import { formatBeijingTime } from '../../shared/beijing-time'
import type { WeComTransferPeopleSelection } from '../../shared/api/wecom'
import { getCustomer, getCustomerMergePreview, listDuplicateCases, mergeCustomers, resolveDuplicateCase, type DuplicateCase } from '../../shared/api/customer'
import { usePermissions } from '../../shared/hooks/permissions'
import type { Customer } from '../../shared/types'
import './DuplicateCasePage.css'

const DECISIONS = {
  keep_both: {
    label: '不同客户，各自保留',
    description: '结案后，两条档案各自的跟进人、待办和单据保持不变。',
  },
  merge: {
    label: '同一客户，合并档案',
    description: '请选择保留的档案，再核对合并影响。',
  },
}
type Decision = keyof typeof DECISIONS

const DECISION_OPTIONS = Object.entries(DECISIONS).map(([value, { label }]) => ({ value, label }))
const SOURCE_LABELS: Record<string, string> = { import: '批量导入', create: '新建档案', manual: '手动检查' }
const EMPTY_FORM = { decision: undefined as Decision | undefined, targetId: undefined as number | undefined, remark: '' }

function CaseCustomers({ record, customers }: { record: DuplicateCase; customers?: Customer[] }) {
  const pair = [
    { title: '本次核查的档案', id: record.customer_id, name: record.customer_name },
    { title: '疑似重复的已有档案', id: record.candidate_id, name: record.candidate_name },
  ]
  return (
    <div className="duplicate-case-pair">
      {pair.map((entry, index) => {
        const detail = customers?.[index]
        return (
          <div className="duplicate-case-customer" key={entry.id}>
            <span>{entry.title}</span>
            <Link to={`/customers/${entry.id}`}>{detail?.name ?? entry.name ?? `客户编号 ${entry.id}`}</Link>
            {detail && <span>{detail.region || '未填写地区'} · {(detail.followers ?? []).map((item) => item.name).join('、') || '暂无跟进人'}</span>}
          </div>
        )
      })}
    </div>
  )
}

function CaseEvidence({ record }: { record: DuplicateCase }) {
  return (
    <div className="duplicate-case-evidence">
      <strong>{record.score == null ? '查重依据' : `相似度 ${record.score} 分`}</strong>
      <span>{record.evidence?.reasons?.join('、') || '这条记录没有保存具体的匹配依据。'}</span>
    </div>
  )
}

export default function DuplicateCasePage() {
  const { can } = usePermissions()
  const canArbitrate = can('customer:assign')
  const canMerge = can('customer:update')
  const queryClient = useQueryClient()
  const [params, setParams] = useSearchParams()
  const location = useLocation()
  const navigate = useNavigate()
  const transferOrigin = location.state as {
    fromWeComTransfer?: boolean
    selection?: WeComTransferPeopleSelection
  } | null
  const returnToTransfer = transferOrigin?.fromWeComTransfer && (
    <Button type="primary" theme="outline" onClick={() => navigate('/wecom', {
      state: { resumeWeComTransfer: transferOrigin.selection ?? {} },
    })}>返回离职交接</Button>
  )
  const customerId = Number(params.get('customer_id')) || undefined
  const status = params.get('status') === 'resolved' ? 'resolved' : 'pending'
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useRememberedPageSize()
  const [record, setRecord] = useState<DuplicateCase | null>(null)
  const [form, setForm] = useState(EMPTY_FORM)
  const [resolutions, setResolutions] = useState<Record<string, string>>({})
  const isReviewing = Boolean(record?.status === 'pending' && canArbitrate)

  const query = useQuery({
    queryKey: ['duplicate-cases', status, customerId, page, pageSize],
    queryFn: () => listDuplicateCases({ status, customer_id: customerId, page, page_size: pageSize }),
  })
  const customersQuery = useQuery({
    queryKey: ['duplicate-case-customers', record?.customer_id, record?.candidate_id],
    queryFn: () => Promise.all([getCustomer(record!.customer_id), getCustomer(record!.candidate_id)]),
    enabled: isReviewing,
    staleTime: 0,
  })
  const isMerging = form.decision === 'merge'
  const sourceId = form.targetId === record?.customer_id ? record?.candidate_id : record?.customer_id
  const mergePreviewQuery = useQuery({
    queryKey: ['customer-merge-preview', sourceId, form.targetId],
    queryFn: () => getCustomerMergePreview(sourceId!, form.targetId!),
    enabled: Boolean(isReviewing && canMerge && isMerging && sourceId && form.targetId),
  })
  const preview = mergePreviewQuery.data
  const movedItems = preview?.targets.filter((item) => item.count > 0) ?? []
  const hasUnresolvedConflicts = preview?.blocking.some((key) => !preview.conflicts
    .find((conflict) => conflict.key === key)?.options.some((option) => option.value === resolutions[key]))

  function showStatus(nextStatus: string) {
    const next = new URLSearchParams(params)
    if (nextStatus === 'resolved') next.set('status', 'resolved')
    else next.delete('status')
    setParams(next, { state: location.state })
    setPage(1)
  }

  function openRecord(item: DuplicateCase) {
    resolveMutation.reset()
    setRecord(item)
    setForm(EMPTY_FORM)
    setResolutions({})
  }

  const resolveMutation = useMutation({
    mutationFn: async (item: DuplicateCase) => {
      const remark = form.remark.trim()
      if (isMerging) {
        if (!preview) throw new Error('请先读取合并影响')
        await mergeCustomers({
          source_customer_id: preview.source.id,
          target_customer_id: preview.target.id,
          duplicate_case_id: item.id,
          reason: remark || undefined,
          resolutions,
        })
        return { target: preview.target }
      }
      const result = await resolveDuplicateCase(item.id, { decision: 'keep_both', remark: remark || null })
      return { result }
    },
    onSuccess: ({ target, result }, item) => {
      setRecord(result ?? null)
      showStatus('resolved')
      Toast.success(target ? `已合并，保留「${target.name}」` : '裁定已登记')
      for (const key of [
        ['duplicate-cases'], ['duplicate-case-customers'], ['customers'], ['customer-merge-preview'],
        ['customer', item.customer_id], ['customer', item.candidate_id], ['workbench'],
      ]) {
        void queryClient.invalidateQueries({ queryKey: key })
      }
    },
    onError: () => {
      void query.refetch()
      void customersQuery.refetch()
      if (isMerging) void mergePreviewQuery.refetch()
    },
  })
  const canSubmit = Boolean(isReviewing && customersQuery.isSuccess && !customersQuery.isFetching && (
    form.decision === 'keep_both' || (isMerging && canMerge && form.targetId &&
      mergePreviewQuery.isSuccess && !mergePreviewQuery.isFetching && !hasUnresolvedConflicts)
  ))
  const rows = query.data?.items ?? []

  return (
    <div className="page-container duplicate-case-page">
      <PageHeader title="撞单裁定" subtitle="核对疑似重复的客户档案，确认是否属于同一客户。"
        extra={returnToTransfer || undefined} />

      <SectionCard style={{ flex: '0 0 auto' }} title={query.isSuccess ? `撞单记录（${query.data.total} 条）` : '撞单记录'} extra={
        <Select
          aria-label="裁定状态"
          value={status}
          onChange={(value) => showStatus(value as string)}
          optionList={[{ value: 'pending', label: '待裁定' }, { value: 'resolved', label: '已裁定' }]}
          style={{ width: 122 }}
        />
      }>
        {customerId && (
          <div className="duplicate-case-scope">
            <span>当前只看客户 <Link to={`/customers/${customerId}`}>#{customerId}</Link> 相关的记录</span>
            <Button size="small" theme="borderless" onClick={() => {
              const next = new URLSearchParams(params)
              next.delete('customer_id')
              setParams(next, { state: location.state })
              setPage(1)
            }}>查看全部记录</Button>
          </div>
        )}
        {query.isError ? (
          <EmptyState title="暂时无法读取撞单记录" action={
            <Button size="small" onClick={() => void query.refetch()}>重新读取</Button>
          } />
        ) : query.isPending ? (
          <div role="status">正在读取撞单记录…</div>
        ) : rows.length === 0 ? (
          <EmptyState title={status === 'pending' ? '没有待裁定的撞单' : '没有已裁定的记录'}
            hint={status === 'pending'
              ? transferOrigin?.fromWeComTransfer
                ? '可返回离职交接重新看清单。如果客户仍冻结，请联系能查看两条档案的管理员。'
                : '新建、导入或手动检查时发现疑似重复的档案，会列在这里。'
              : undefined} />
        ) : (
          <ul className="duplicate-case-list">
            {rows.map((item) => (
              <li className="duplicate-case-row" key={item.id}>
                <CaseCustomers record={item} />
                <CaseEvidence record={item} />
                <div className="duplicate-case-action">
                  <div>
                    <Tag size="small" color={item.status === 'pending' ? 'orange' : 'green'}>{item.status === 'pending' ? '待裁定' : '已裁定'}</Tag>
                    <span>{SOURCE_LABELS[item.source] ?? item.source}</span>
                  </div>
                  <Button size="small" theme="outline" type="primary" onClick={() => openRecord(item)}>
                    {item.status === 'resolved' ? '查看裁定结果' : canArbitrate ? '核对并裁定' : '查看撞单依据'}
                  </Button>
                </div>
              </li>
            ))}
          </ul>
        )}
        {((query.data?.total ?? 0) > 0) && (
          <div className="duplicate-case-pagination">
            <Pagination currentPage={page} pageSize={pageSize} total={query.data?.total ?? 0} onPageChange={setPage}
              showSizeChanger pageSizeOpts={[10, 20, 50, 100]} onPageSizeChange={(value) => {
                setPageSize(value)
                setPage(1)
              }} />
          </div>
        )}
      </SectionCard>

      <Modal
        width="min(640px, calc(100vw - 24px))"
        className="workflow-scroll-modal"
        title={record?.status === 'resolved' ? '裁定结果' : isReviewing ? '核对客户档案' : '撞单依据'}
        visible={Boolean(record)}
        onCancel={() => { if (!resolveMutation.isPending) setRecord(null) }}
        footer={<div className="workflow-modal-actions">
          <Button disabled={resolveMutation.isPending} onClick={() => setRecord(null)}>{isReviewing ? '取消' : '关闭'}</Button>
          {record?.status === 'resolved' && returnToTransfer}
          {isReviewing && <Button theme="outline" type="primary" disabled={!canSubmit} loading={resolveMutation.isPending}
            onClick={() => resolveMutation.mutate(record!)}>{isMerging ? '确认合并' : '提交裁定'}</Button>}
        </div>}
      >
        {record && <div className="duplicate-case-modal">
          <CaseCustomers record={record} customers={isReviewing ? customersQuery.data : undefined} />
          <CaseEvidence record={record} />
          {record.status === 'resolved' ? (
            <div className="duplicate-case-summary">
              <strong>{record.decision_label ?? '已裁定'}</strong>
              {record.resolved_at && <span>{formatBeijingTime(record.resolved_at)}</span>}
              {record.resolved_owner_id && <span>裁定接手人 员工编号 {record.resolved_owner_id}</span>}
              <div>{record.remark || '没有登记备注。'}</div>
              {transferOrigin?.fromWeComTransfer && <span>返回离职交接，重新核对清单和接手人后再执行。</span>}
            </div>
          ) : isReviewing ? (
            <>
              {customersQuery.isPending && <div role="status">正在读取客户资料…</div>}
              {customersQuery.isError && <Banner type="warning" closeIcon={null} description={
                <span>暂时无法读取两条客户资料。<Button size="small" onClick={() => void customersQuery.refetch()}>重新读取资料</Button></span>
              } />}
              <div>
                <FormLabel required>裁定方式</FormLabel>
                <Select aria-label="裁定方式" value={form.decision} placeholder="请选择裁定方式"
                  disabled={resolveMutation.isPending}
                  optionList={DECISION_OPTIONS.map((option) => ({ ...option, disabled: option.value === 'merge' && !canMerge }))}
                  onChange={(value) => {
                    setForm({ ...form, decision: value as Decision, targetId: undefined })
                    setResolutions({})
                  }} style={{ width: '100%' }} />
                {!canMerge && <p className="duplicate-case-hint">合并档案需要「编辑客户」权限。</p>}
                {form.decision && <p className="duplicate-case-hint">{DECISIONS[form.decision].description}</p>}
              </div>
              {isMerging && <>
                <div>
                  <FormLabel required>保留哪条档案</FormLabel>
                  <Select aria-label="保留哪条档案" value={form.targetId} placeholder="请选择要保留的客户档案"
                    disabled={resolveMutation.isPending || !customersQuery.isSuccess}
                    optionList={(customersQuery.data ?? []).map((customer, index) => ({
                      value: customer.id,
                      label: `${customer.name}（${index === 0 ? '本次核查' : '已有档案'}）`,
                    }))}
                    onChange={(value) => {
                      setForm({ ...form, targetId: value as number })
                      setResolutions({})
                    }} style={{ width: '100%' }} />
                </div>
                {form.targetId && mergePreviewQuery.isFetching && <div role="status">正在读取合并影响…</div>}
                {mergePreviewQuery.isError && <Banner type="warning" closeIcon={null} description={
                  <span>暂时无法读取合并影响。<Button size="small" onClick={() => void mergePreviewQuery.refetch()}>重试</Button></span>
                } />}
                {preview && <div className="duplicate-case-summary">
                  <strong>合并后保留「{preview.target.name}」</strong>
                  <span>「{preview.source.name}」的关联资料将转入保留档案，共 {preview.total_links} 条。合并不可撤销。</span>
                  {movedItems.length > 0 && (
                    <span>{movedItems.map((item) => `${item.label} ${item.count}`).join('、')}</span>
                  )}
                </div>}
                {preview?.conflicts.map((conflict) => <div key={conflict.key}>
                  <FormLabel required={preview.blocking.includes(conflict.key)}>{conflict.label}</FormLabel>
                  <p className="duplicate-case-hint">{conflict.detail}</p>
                  {conflict.options.length > 0 && <Select
                    aria-label={conflict.label} value={resolutions[conflict.key]}
                    disabled={resolveMutation.isPending} placeholder="请选择处理方式" optionList={conflict.options}
                    onChange={(value) => setResolutions((current) => ({ ...current, [conflict.key]: value as string }))}
                    style={{ width: '100%', marginTop: 6 }} />}
                </div>)}
              </>}
              <div>
                <FormLabel>裁定备注</FormLabel>
                <TextArea aria-label="裁定备注" placeholder="可记录核对结果，供之后查阅" value={form.remark}
                  rows={2} maxLength={255} disabled={resolveMutation.isPending} onChange={(remark) => setForm({ ...form, remark })} />
              </div>
              {resolveMutation.isError && <Banner type="warning" closeIcon={null}
                description={resolveMutation.error.message} />}
            </>
          ) : (
            <div className="duplicate-case-hint">请联系有「分配客户」权限的同事核对并登记裁定。</div>
          )}
        </div>}
      </Modal>
    </div>
  )
}
