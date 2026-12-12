/**
 * 新建客户弹窗 —— 全系统唯一一份。
 *
 * 客户中心的「新建客户」和出货榜认领弹窗里的「新建客户」都渲染这个组件：
 * 字段、校验、查重、企微同名提醒只有一套。以前认领弹窗自己写了个四字段小表单，
 * 校验口径和客户中心不一致（2026-12-11 主人："为什么不跳转到真正的新建客户那边，非要自己造一套"）。
 * 以后改新建客户规则，只改这里。
 */
import { useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { AutoComplete, Banner, Button, Input, Modal, Select, TextArea, Toast } from '@douyinfe/semi-ui'

import {
  createCustomer,
  deduplicateCustomers,
  type CustomerContactPayload,
  type CustomerPayload,
  type DuplicateMatch,
} from '../../shared/api/customer'
import { ApiError } from '../../shared/api/client'
import { newRequestKey } from '../../shared/api/requestKey'
import { currentAuthEpoch } from '../../shared/store/auth'
import { listDictionaries } from '../../shared/api/settings'
import { listUnboundContacts } from '../../shared/api/wecom'
import { usePermissions } from '../../shared/hooks/permissions'
import { UNRATED_OPTION, customerLevelValue, customerLevelPayload } from '../../shared/customer-level'
import type { Customer } from '../../shared/types'
import './customer-create-modal.css'

// 常用来源只作为输入建议，不锁死取值：来源渠道会不断冒新的（小红书私信、拼多多私信…），
// 所以这一格是「可输入 + 建议」，不是下拉枚举；库里的 source 是 String(32)，最多 32 字。
const SOURCE_OPTIONS = [
  '展会', '官网询盘', '客户介绍', '电话开发', '企业微信',
  '阿里巴巴店铺', '导入', '老客复购', '电商平台私信',
]

/**
 * 与后端 `normalize_name_text` 保持同一套归一：NFKC（全角括号→半角、全角字母→半角）、
 * 去空白、英文转小写。只用来判断「企业全称是否完全一致」，不做模糊相似。
 */
const normalizeNameKey = (value?: string | null) => (value ?? '').normalize('NFKC').replace(/\s+/g, '').toLowerCase()

const EMPTY_FORM: CustomerPayload = {
  name: '',
  short_name: '',
  region: '',
  address: '',
  source: '电话开发',
  level: null,
  remark: '',
  phone: '',
  wechat: '',
  wangwang: '',
  email: '',
  alibaba_shop: '',
}

const EMPTY_CONTACT: CustomerContactPayload = {
  name: '',
  mobile: '',
  email: '',
  wechat: '',
  wangwang: '',
  alibaba: '',
}

function hasContactChannel(values: {
  mobile?: string | null
  wechat?: string | null
  wangwang?: string | null
  alibaba?: string | null
}): boolean {
  // 只认手机号/微信号/阿里巴巴/旺旺名称（2026-12-08 主人口径）。座机字段已整体移除。
  return [values.mobile, values.wechat, values.alibaba, values.wangwang]
    .some((value) => (value ?? '').trim())
}

function hasCustomerChannel(values: {
  phone?: string | null
  wechat?: string | null
  alibaba_shop?: string | null
  wangwang?: string | null
  source?: string | null
}): boolean {
  // 新建表单里店铺名只在来源为“阿里巴巴店铺”时提交；来源切走后
  // 残留的输入不能把校验骗过去。
  const alibabaShop = values.source && values.source !== '阿里巴巴店铺' ? '' : values.alibaba_shop
  return [values.phone, values.wechat, values.wangwang, alibabaShop]
    .some((value) => (value ?? '').trim())
}

export interface CustomerCreateModalProps {
  visible: boolean
  /** 关闭弹窗（取消、建完、点遮罩都走这里） */
  onCancel: () => void
  /** 创建成功回调：认领弹窗用它自动选中刚建的客户 */
  onCreated?: (customer: Pick<Customer, 'id' | 'name'>) => void
}

export default function CustomerCreateModal({ visible, ...props }: CustomerCreateModalProps) {
  return visible ? <CustomerCreateForm {...props} /> : null
}

function CustomerCreateForm({ onCancel, onCreated }: Omit<CustomerCreateModalProps, 'visible'>) {
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const { can } = usePermissions()

  const [form, setForm] = useState<CustomerPayload>(EMPTY_FORM)
  const [contactForm, setContactForm] = useState<CustomerContactPayload>(EMPTY_CONTACT)
  const open = useRef(true)
  const saving = useRef(false)
  const [authEpoch] = useState(currentAuthEpoch)
  const attempt = useRef<{ payload: CustomerPayload; requestKey: string } | null>(null)
  const [retryState, setRetryState] = useState<'retry' | 'blocked'>()

  // ---- 新建时的查重提示（PRD §6.3） ----
  const [duplicateResult, setDuplicateResult] = useState<{ key: string; matches: DuplicateMatch[]; failed: boolean }>()
  const customerType = form.customer_type ?? '企业'
  const duplicateCriteria = {
    name: form.name.trim(),
    customer_type: customerType,
    address: form.address || undefined,
    tax_no: form.tax_no || undefined,
  }
  const duplicateKey = JSON.stringify(duplicateCriteria)
  const duplicateCheck = () => ({ criteria: duplicateCriteria, key: duplicateKey })
  const dupMatches = duplicateResult?.key === duplicateKey ? duplicateResult.matches : []
  const [dupConfirmVisible, setDupConfirmVisible] = useState(false)
  /**
   * 查重结果里「企业全称完全一致」的那一条（2026-12-12 主人口径）：
   * 命中就不再给「仍然新建」——后端也会 409 拒绝，点了也是白点。
   */
  const [exactDuplicate, setExactDuplicate] = useState<DuplicateMatch | null>(null)
  /** 企业微信里同名/相似的待处理好友数（仅管理员/主管有 wecom:view 时查）。 */
  const [wecomPendingCount, setWecomPendingCount] = useState(0)

  const customerLevelsQuery = useQuery({
    queryKey: ['dictionaries', 'customer_level'],
    queryFn: () => listDictionaries('customer_level'),
  })
  const levelOptions = [
    UNRATED_OPTION,
    ...(customerLevelsQuery.data ?? []).map(({ code, label }) => ({ value: code, label })),
  ]

  const dedupMutation = useMutation({
    mutationFn: ({ criteria }: ReturnType<typeof duplicateCheck>) => deduplicateCustomers(criteria),
    onSuccess: (result, { key }) => {
      if (open.current) setDuplicateResult({ key, matches: result.matches ?? [], failed: false })
    },
    onError: (_, { key }) => {
      if (!open.current) return
      setDuplicateResult(previous => ({ key, matches: previous?.key === key ? previous.matches : [], failed: true }))
    },
  })
  const duplicateCheckFailed = duplicateResult?.key === duplicateKey && duplicateResult.failed

  const createPayload = (): CustomerPayload => {
    const payload: CustomerPayload = {
      ...form,
      source: (form.source ?? '').trim() || null,
      alibaba_shop: form.source === '阿里巴巴店铺' ? (form.alibaba_shop ?? '').trim() : '',
    }
    if (customerType === '企业') {
      // 企业客户本身不存联系人方式：手机/微信/旺旺都放联系人。
      // 从个人客户切换过来时表单里可能还有值，这里不提交。
      delete payload.phone
      delete payload.wechat
      delete payload.wangwang
      const hasContact = [contactForm.name, contactForm.mobile, contactForm.email, contactForm.wechat, contactForm.wangwang, contactForm.alibaba]
        .some((value) => (value ?? '').trim())
      payload.contact = hasContact
        ? {
            ...contactForm,
            mobile: contactForm.mobile?.trim() || null,
            email: contactForm.email?.trim() || null,
            wechat: contactForm.wechat?.trim() || null,
            wangwang: contactForm.wangwang?.trim() || null,
            alibaba: contactForm.alibaba?.trim() || null,
          }
        : null
    } else {
      payload.contact = null
    }
    return payload
  }

  const createMutation = useMutation({
    mutationFn: async ({ payload, requestKey }: { payload: CustomerPayload; requestKey: string; retry: boolean }) => {
      if (currentAuthEpoch() !== authEpoch) throw new Error('登录状态已变化，请重新打开表单。')
      const customer = await createCustomer(payload, requestKey)
      if (currentAuthEpoch() !== authEpoch) throw new Error('登录状态已变化，请重新打开表单。')
      return customer
    },
    onSuccess: (customer) => {
      open.current = false
      Toast.success(`客户「${customer.name}」已保存`)
      void queryClient.invalidateQueries({ queryKey: ['customers'] })
      void queryClient.invalidateQueries({ queryKey: ['workbench'] })
      if (onCreated) onCreated(customer)
      else onCancel()
    },
    onError: (error: Error, { retry }) => {
      void queryClient.invalidateQueries({ queryKey: ['customers'] })
      if (currentAuthEpoch() !== authEpoch) {
        setRetryState('blocked')
        Toast.error('登录状态已变化，请重新打开表单。')
        return
      }
      if (error instanceof ApiError) {
        // 幂等重试撞版本号：沿用原来的「阻断」，不算业务拒绝。
        if (error.code === 40902) {
          setRetryState('blocked')
          return
        }
        if (error.code === 40904) {
          attempt.current = null
          setRetryState(undefined)
          setExactDuplicate(null)
          Toast.error(error.message)
          return
        }
        const rejected = error.status === 400 || error.status === 401 || error.status === 403
          || error.status === 404 || error.status === 422
        if (rejected && retry) {
          setRetryState('blocked')
          return
        }
        if (rejected) {
          attempt.current = null
          Toast.error(error.message)
          return
        }
      }
      setRetryState('retry')
    },
    onSettled: () => { saving.current = false },
  })
  const busy = createMutation.isPending || dedupMutation.isPending

  const sendCreate = (payload: CustomerPayload) => {
    if (!open.current || saving.current) return
    const previous = attempt.current
    const submission = previous ?? { payload, requestKey: newRequestKey() }
    attempt.current = submission
    saving.current = true
    createMutation.mutate({ ...submission, retry: previous !== null })
  }

  /** 提交新建前查重：有疑似客户就先列出来让人选，而不是直接建。 */
  const submitCreate = async () => {
    if (busy || !open.current || retryState === 'blocked') return
    if (attempt.current) {
      if (retryState === 'retry') sendCreate(attempt.current.payload)
      return
    }
    if (!form.name.trim()) {
      Toast.warning('客户名称必填')
      return
    }
    if (form.source === '阿里巴巴店铺' && !(form.alibaba_shop ?? '').trim()) {
      Toast.warning('选择「阿里巴巴店铺」时请填写店铺名称')
      return
    }
    if (customerType === '个人' && !hasCustomerChannel(form)) {
      Toast.warning('手机号、微信号、阿里巴巴、旺旺名称至少填一项')
      return
    }
    if (customerType === '企业') {
      const hasContact = [contactForm.name, contactForm.mobile, contactForm.email, contactForm.wechat, contactForm.wangwang, contactForm.alibaba]
        .some((value) => (value ?? '').trim())
      if (hasContact && !contactForm.name.trim()) {
        Toast.warning('联系人姓名必填')
        return
      }
      if (hasContact && !hasContactChannel(contactForm) && !(form.source === '阿里巴巴店铺' ? (form.alibaba_shop ?? '').trim() : '')) {
        Toast.warning('手机号、微信号、阿里巴巴、旺旺名称至少填一项')
        return
      }
    }
    const payload = createPayload()
    const check = duplicateCheck()
    let matches = dupMatches
    if (duplicateResult?.key !== check.key || duplicateCheckFailed) {
      try {
        const result = await dedupMutation.mutateAsync(check)
        matches = result.matches ?? []
      } catch {
        return
      }
    }
    if (!open.current || attempt.current) return
    // 企业全称完全一致 → 不允许再建（后端同样会 409 兜住），只有「相似」才给仍然新建。
    const exact = customerType === '企业'
      ? matches.find((match) => match.customer_type !== '个人' && normalizeNameKey(match.name) === normalizeNameKey(form.name))
      : undefined
    setExactDuplicate(exact ?? null)
    let pending = 0
    if (can('wecom:view')) {
      try {
        pending = (await listUnboundContacts({ keyword: check.criteria.name, page: 1, page_size: 1 })).total
      } catch {
        pending = 0
      }
      if (!open.current || attempt.current) return
      setWecomPendingCount(pending)
    }
    if (matches.length || pending > 0) {
      setDupConfirmVisible(true)
      return
    }
    sendCreate(payload)
  }

  const createAnyway = () => {
    if (exactDuplicate) return
    if (busy || !open.current || attempt.current) return
    setDupConfirmVisible(false)
    sendCreate(createPayload())
  }

  return (
    <>
      <Modal
        title={
          <div className="modal-head">
            <span className="modal-head-icon" aria-hidden>
              <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round">
                <path d="M3 21h18" />
                <path d="M5 21V8l7-5 7 5v13" />
                <path d="M9.5 21v-5.5h5V21" />
              </svg>
            </span>
            <div>
              新建客户
              <div className="modal-subtitle">选择客户类型，填写名称即可创建</div>
            </div>
          </div>
        }
        // 宽度：Semi 默认 448 会把九个字段挤成一条竖线；600 也只够两列各 260，
        // 弹窗在 1280 屏上就是一根窄长条。拉到 900 后两列各 400 左右，
        // 小屏用 calc 兜住不溢出（2026-12-08 主人反馈「做这么窄长做什么」）。
        visible
        width="min(900px, calc(100vw - 32px))"
        onCancel={() => {
          if (saving.current) return
          open.current = false
          onCancel()
        }}
        onOk={() => void submitCreate()}
        confirmLoading={busy}
        okButtonProps={{ disabled: retryState === 'blocked' }}
        okText={retryState === 'retry' ? '重试' : '创建'}
        cancelText="取消"
      >
        {retryState && (
          <div className="form-tip" role="status">
            {retryState === 'retry' ? '暂未确认保存结果，请重试。' : '暂时无法继续保存，请到客户列表查看。'}
          </div>
        )}
        <div className="form-cards" inert={createMutation.isPending || !!retryState}>
          <section className="form-card">
            <div className="form-card-title">客户档案</div>
            <div className="form-card-grid">
              <div className="full">
                <div className="form-field-label">客户类型</div>
                <Select
                  aria-label="客户类型"
                  value={customerType}
                  optionList={[{ value: '企业', label: '企业客户' }, { value: '个人', label: '个人客户' }]}
                  onChange={(value) => {
                    setForm((current) => ({ ...current, customer_type: value === '个人' ? '个人' : undefined }))
                    setWecomPendingCount(0)
                  }}
                  style={{ width: '100%' }}
                />
              </div>
              <div className="full">
                <div className="form-field-label">{customerType === '个人' ? '客户姓名' : '企业名称'}<span className="req">*</span></div>
                <Input
                  aria-label={customerType === '个人' ? '客户姓名' : '企业名称'}
                  value={form.name}
                  onChange={(value) => {
                    setForm({ ...form, name: value })
                    setWecomPendingCount(0)
                  }}
                  onBlur={() => {
                    if (duplicateCriteria.name.length >= 2 && !dedupMutation.isPending && !createMutation.isPending) {
                      dedupMutation.mutate(duplicateCheck())
                    }
                  }}
                  placeholder={customerType === '个人' ? '例如：张女士' : '例如：宁波宏远包装制品有限公司'}
                />
              </div>

              {duplicateCheckFailed && (
                <div className="full">
                  <Banner type="warning" fullMode={false} closeIcon={null} description="客户查重未完成，请重试后再创建。">
                    <Button size="small" onClick={() => dedupMutation.mutate(duplicateCheck())}>重试查重</Button>
                  </Banner>
                </div>
              )}

              {/* PRD §6.3：新建时就提示疑似重复，而不是等导入时才拦 */}
              {dupMatches.length > 0 && (
                <div
                  className="full form-tip"
                  style={{ display: 'block', background: 'var(--crm-warning-soft)', color: 'var(--crm-warning)' }}
                >
                  <div style={{ fontWeight: 600, marginBottom: 4 }}>
                    发现 {dupMatches.length} 个疑似重复客户
                  </div>
                  {dupMatches.map((match) => (
                    <div key={match.id} style={{ fontSize: 12, lineHeight: 1.7 }}>
                      · {match.name}（相似度 {match.score}%：{match.reasons.join('、')}）
                    </div>
                  ))}
                  <div style={{ fontSize: 12, marginTop: 4 }}>
                    如确认是同一家，建议先取消，去已有客户里补资料；确实不同再继续创建。
                  </div>
                </div>
              )}

              {customerType === '个人' && (
                <div className="full" style={{ display: 'flex', gap: 12 }}>
                  <div style={{ flex: 1 }}>
                    <div className="form-field-label">手机号</div>
                    <Input
                      aria-label="个人客户手机号"
                      value={form.phone ?? ''}
                      onChange={(value) => setForm({ ...form, phone: value })}
                      placeholder="手机号"
                    />
                  </div>
                  <div style={{ flex: 1 }}>
                    <div className="form-field-label">微信号</div>
                    <Input
                      aria-label="个人客户微信号"
                      value={form.wechat ?? ''}
                      onChange={(value) => setForm({ ...form, wechat: value })}
                    />
                  </div>
                  <div style={{ flex: 1 }}>
                    <div className="form-field-label">旺旺名称</div>
                    <Input
                      aria-label="个人客户旺旺名称"
                      value={form.wangwang ?? ''}
                      onChange={(value) => setForm({ ...form, wangwang: value })}
                    />
                  </div>
                </div>
              )}

              <div>
                <div className="form-field-label">客户简称</div>
                <Input
                  value={form.short_name ?? ''}
                  onChange={(value) => setForm({ ...form, short_name: value })}
                  placeholder={customerType === '个人' ? '选填，如常用称呼' : '日常叫法，例如：宏远'}
                />
              </div>
              <div>
                <div className="form-field-label">客户等级</div>
                <Select
                  value={customerLevelValue(form.level)}
                  onChange={(value) => setForm({ ...form, level: customerLevelPayload(value) })}
                  optionList={levelOptions}
                  style={{ width: '100%' }}
                />
              </div>
              <div>
                <div className="form-field-label">省份 / 地区</div>
                <Input
                  value={form.region ?? ''}
                  onChange={(value) => setForm({ ...form, region: value })}
                  placeholder="浙江"
                />
              </div>
              <div>
                <div className="form-field-label">客户来源</div>
                <AutoComplete
                  aria-label="客户来源"
                  value={form.source ?? ''}
                  onChange={(value) => setForm({ ...form, source: String(value ?? '') })}
                  data={SOURCE_OPTIONS}
                  maxLength={32}
                  placeholder="选一个或直接输入，例如：小红书私信"
                  style={{ width: '100%' }}
                />
                {form.source === '阿里巴巴店铺' && (
                  <Input
                    aria-label="阿里巴巴店铺名称"
                    value={form.alibaba_shop ?? ''}
                    onChange={(value) => setForm({ ...form, alibaba_shop: value })}
                    maxLength={200}
                    placeholder="请输入具体店铺名称，例如：宏远包装旗舰店"
                    style={{ marginTop: 8 }}
                  />
                )}
              </div>
              {customerType === '企业' && (
                <div className="full form-tip">
                  企业客户本身不填联系方式；联系人信息请在下方「联系人信息」里填写。
                </div>
              )}
              <div className="full">
                <div className="form-field-label">详细地址</div>
                <Input
                  value={form.address ?? ''}
                  onChange={(value) => setForm({ ...form, address: value })}
                  placeholder="省市区 + 街道门牌，收货地址以订单为准"
                />
              </div>
              <div className="full">
                <div className="form-field-label">备注</div>
                <TextArea
                  rows={2}
                  value={form.remark ?? ''}
                  onChange={(value) => setForm({ ...form, remark: value })}
                  placeholder="偏好、忌讳、结算习惯……"
                />
              </div>
            </div>
          </section>

          {customerType === '企业' && (
            <section className="form-card">
              <div className="form-card-title">联系人信息</div>
              <div className="form-card-grid">
                <div className="full">
                  <div className="form-field-label">联系人姓名</div>
                  <Input
                    aria-label="联系人姓名"
                    value={contactForm.name}
                    onChange={(value) => setContactForm({ ...contactForm, name: value })}
                    maxLength={64}
                    placeholder="对方公司的采购、技术、老板等"
                  />
                </div>
                <div className="full" style={{ display: 'flex', gap: 12 }}>
                  <div style={{ flex: 1 }}>
                    <div className="form-field-label">手机号</div>
                    <Input
                      aria-label="联系人手机号"
                      value={contactForm.mobile ?? ''}
                      onChange={(value) => setContactForm({ ...contactForm, mobile: value })}
                      placeholder="手机号"
                    />
                  </div>
                  <div style={{ flex: 1 }}>
                    <div className="form-field-label">微信号</div>
                    <Input
                      aria-label="联系人微信号"
                      value={contactForm.wechat ?? ''}
                      onChange={(value) => setContactForm({ ...contactForm, wechat: value })}
                    />
                  </div>
                  <div style={{ flex: 1 }}>
                    <div className="form-field-label">阿里巴巴</div>
                    <Input
                      aria-label="联系人阿里巴巴"
                      value={contactForm.alibaba ?? ''}
                      onChange={(value) => setContactForm({ ...contactForm, alibaba: value })}
                    />
                  </div>
                  <div style={{ flex: 1 }}>
                    <div className="form-field-label">旺旺名称</div>
                    <Input
                      aria-label="联系人旺旺名称"
                      value={contactForm.wangwang ?? ''}
                      onChange={(value) => setContactForm({ ...contactForm, wangwang: value })}
                    />
                  </div>
                </div>
                <div className="full form-tip">
                  手机号、微信号、阿里巴巴、旺旺名称至少填一项；本次不填也可以，创建后到客户详情的联系人里补。
                </div>
              </div>
            </section>
          )}
        </div>
      </Modal>

      <Modal
        title={
          exactDuplicate
            ? '这家企业已经存在'
            : dupMatches.length ? '发现疑似重复客户' : '企业微信里有同名待处理好友'
        }
        visible={dupConfirmVisible}
        onCancel={() => setDupConfirmVisible(false)}
        footer={
          exactDuplicate ? (
            <div className="workflow-modal-actions">
              <Button theme="borderless" onClick={() => setDupConfirmVisible(false)}>返回修改</Button>
              <Button type="primary" onClick={() => {
                setDupConfirmVisible(false)
                onCancel()
                navigate(`/customers/${exactDuplicate.id}`)
              }}>
                打开已有客户
              </Button>
            </div>
          ) : (
            <div className="workflow-modal-actions">
              <Button onClick={() => setDupConfirmVisible(false)}>返回修改</Button>
              <Button theme="outline" type="primary" loading={createMutation.isPending} onClick={createAnyway}>
                仍然新建
              </Button>
            </div>
          )
        }
      >
        <div className="receivable-picker">
          {exactDuplicate ? (
            <div className="dup-exact">
              <p className="dup-exact__lead">已存在同名企业客户，不能重复建档：</p>
              <div className="dup-exact__card">
                <div className="dup-exact__info">
                  <strong>{exactDuplicate.name}</strong>
                  <span className="dup-exact__meta">
                    {[
                      exactDuplicate.owner_name ? `负责人 ${exactDuplicate.owner_name}` : '未分配负责人',
                      exactDuplicate.level ? `${exactDuplicate.level} 级` : null,
                    ].filter(Boolean).join(' · ')}
                  </span>
                </div>
              </div>
              <p className="dup-exact__hint">分公司请返回并把全称写完整，如「××有限公司苏州分公司」。</p>
            </div>
          ) : dupMatches.length > 0 ? (
            <>
              <p className="receivable-picker-guide">
                输入的名称与以下 {dupMatches.length} 个客户相似，建议先确认是不是同一家：
              </p>
              {dupMatches.map((match) => (
                <div key={match.id} style={{ display: 'flex', alignItems: 'center', gap: 12, marginBottom: 8 }}>
                  <div style={{ flex: 1 }}>
                    <strong>{match.name}</strong>
                    <div style={{ fontSize: 12, fontWeight: 500, color: 'var(--crm-text-3)' }}>
                      相似度 {match.score}%{match.reasons.length ? ` · ${match.reasons.join('、')}` : ''}
                    </div>
                  </div>
                  <Button size="small" theme="borderless" onClick={() => {
                    setDupConfirmVisible(false)
                    onCancel()
                    navigate(`/customers/${match.id}`)
                  }}>
                    打开这个客户
                  </Button>
                </div>
              ))}
            </>
          ) : null}
          {!exactDuplicate && wecomPendingCount > 0 && (
            <Banner
              type="info"
              fullMode={false}
              closeIcon={null}
              title={`企业微信里还有 ${wecomPendingCount} 位同名/相似待处理好友`}
              description="可以先去企业微信核对；这些好友需要先生成线索，再在「线索中心」转成客户。确定是新的，也可以先新建这家客户。"
            >
              <Button size="small" theme="outline" onClick={() => {
                setDupConfirmVisible(false)
                onCancel()
                navigate(`/wecom?keyword=${encodeURIComponent(form.name.trim())}`)
              }}>
                查看待处理好友
              </Button>
            </Banner>
          )}
          {!exactDuplicate && (
            <p className="receivable-picker-guide">确认不是同一家，再点「仍然新建」；新建客户不会自动关联企微好友。</p>
          )}
        </div>
      </Modal>
    </>
  )
}
