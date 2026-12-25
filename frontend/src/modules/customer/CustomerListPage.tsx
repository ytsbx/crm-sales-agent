import ShipmentClaimQueue from '../shipment/ShipmentClaimQueue'
import { UNRATED_OPTION, customerLevelLabel } from '../../shared/customer-level'
import { useEffect, useState } from 'react'
import { useDebouncedValue } from '../../shared/use-debounced-value'
import PageHeader from '../../shared/components/PageHeader'
import HelpTip from '../../shared/components/HelpTip'
import { useNavigate, useSearchParams } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import { emptyText } from '../../shared/hooks/emptyText'
import { Banner, Button, Input, Modal, Pagination, Select, Table, Tabs, Toast, TextArea } from '@douyinfe/semi-ui'
import { IconDownload, IconLink, IconPlus, IconRefresh, IconSearch } from '@douyinfe/semi-icons'
import './customer-list.css'

import {
  batchTagCustomers,
  batchTransferCustomers,
  exportCustomersFiltered,
  listCustomers,
  listStageDistribution,
  listTags,
  type CustomerBatchTransferResult,
  type CustomerExportPurpose,
} from '../../shared/api/customer'
import UserSearchSelect from '../../shared/components/UserSearchSelect'
import { listDictionaries } from '../../shared/api/settings'
import { useAuthStore } from '../../shared/store/auth'
import { usePermissions } from '../../shared/hooks/permissions'
import type { Customer } from '../../shared/types'
import { BUSINESS_TIME_ZONE, formatBeijingDateTime, parseBusinessTime } from '../../shared/beijing-time'
import CreateQuoteDialog from '../quote/CreateQuoteDialog'
import SectionCard from '../../shared/components/SectionCard'
import CustomerCreateModal from './CustomerCreateModal'
import GuardedButton from '../../shared/components/GuardedButton'

type Scope = 'mine' | 'pool' | 'all'

const SCOPE_OPTIONS = [
  { value: 'mine', label: '我跟进的' },
  { value: 'pool', label: '公海客户' },
  { value: 'all', label: '全部客户' },
]

const CUSTOMER_EXPORT_PURPOSES: Array<{ value: CustomerExportPurpose; label: string }> = [
  { value: 'customer_follow_up', label: '客户跟进' },
  { value: 'business_analysis', label: '经营分析' },
  { value: 'management_report', label: '管理汇报' },
  { value: 'data_reconciliation', label: '数据核对' },
  { value: 'historical_migration', label: '历史数据迁移' },
  { value: 'other', label: '其他' },
]

/**
 * 没有「客户导出」权限时给用户看的那句话。
 *
 * 为什么要有这句：`customer:export` 是**独立权限**，与其他查看权限分开，
 * 而四种内置角色一个都没有它。从前的写法是「没权限就整个按钮不渲染」，
 * 用户看到的是**工具栏上根本没有导出**，只会得出"这个功能没做"的结论 ——
 * 主人 2026-10-12 的原话就是「点又点不了，又不给提示为什么点不了，类似的情况都要修」。
 * 权限本身没有放松（判据仍是同一个 `can('customer:export')`），只是把"为什么没有"说出来。
 */
const CUSTOMER_EXPORT_PERMISSION_REASON =
  '导出需要单独授权，请联系管理员开通「客户导出」权限'

// 客户列表里的「最近跟进」按北京时间自然日算今天/昨天/N天前，超过 30 天显示日期。
const BEIJING_DAY = new Intl.DateTimeFormat('en-CA', {
  timeZone: BUSINESS_TIME_ZONE, year: 'numeric', month: '2-digit', day: '2-digit',
})
const beijingDayNumber = (date: Date) => {
  const [year, month, day] = BEIJING_DAY.format(date).split('-').map(Number)
  return Math.floor(Date.UTC(year, month - 1, day) / 86_400_000)
}
function formatFollowUpDay(value: string | null | undefined): string {
  const date = parseBusinessTime(value)
  if (!date) return '未跟进'
  const diff = beijingDayNumber(new Date()) - beijingDayNumber(date)
  if (diff <= 0) return '今天'
  if (diff === 1) return '昨天'
  if (diff <= 30) return `${diff}天前`
  const day = BEIJING_DAY.format(date)
  const today = BEIJING_DAY.format(new Date())
  return day.slice(0, 4) === today.slice(0, 4) ? day.slice(5) : day
}

// 六阶段文字色（参考稿：阶段用纯色文字表达，不再加圆点/色块）
const STAGE_TEXT_COLOR: Record<string, string> = {
  understanding: 'var(--crm-text-2)',
  quote: '#6944d8',
  sample: '#0b7f90',
  first_order: '#0e8a56',
  repeat: '#1c55dc',
  stable: '#c12b67',
}

export default function CustomerListPage() {
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const currentUser = useAuthStore((state) => state.user)
  // 批量转移需要 customer:assign，前端先隐藏按钮，避免点了才吃 403
  const { can } = usePermissions()

  /* 1024 宽内容区只有约 700px，九列合计 975px，「标签 / 负责人 / 状态」
     全被推到卡片外。窄屏切紧凑档：负责人并进客户名称第二行，
     「近12月项目 + 历史有效订单」并成一列两行，其余列宽收紧。
     1340 以下切紧凑档：宽屏新增「商机 / 跟进」后，1280 笔记本也要避免横向挤压。 */
  const [compact, setCompact] = useState(() => window.innerWidth < 1340)
  useEffect(() => {
    const onResize = () => setCompact(window.innerWidth < 1340)
    window.addEventListener('resize', onResize)
    return () => window.removeEventListener('resize', onResize)
  }, [])

  const [keywordInput, setKeywordInput] = useState('')
  const [keyword, setKeyword] = useState('')
  const [level, setLevel] = useState<string | undefined>()
  const [stage, setStage] = useState<string>()
  const [activity, setActivity] = useState<string | undefined>()
  const [searchParams, setSearchParams] = useSearchParams()
  const requestedScope = searchParams.get('scope')
  const defaultScope: Scope = currentUser?.data_scope === 'all' ? 'all' : 'mine'
  // 默认范围跟着数据权限走：管理员看全部，业务员看自己的——
  // 否则管理员打开客户中心会是一片空白（他名下本来就没有客户）。
  // `scope` 参数只认这三个值：工作台的「公海客户」卡要直达公海池，不能落在默认范围。
  const [scope, setScope] = useState<Scope>(
    requestedScope === 'mine' || requestedScope === 'pool' || requestedScope === 'all'
      ? requestedScope
      : defaultScope,
  )
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(20)

  const [modalVisible, setModalVisible] = useState(false)
  const [exportModalOpen, setExportModalOpen] = useState(false)
  const [exportPurpose, setExportPurpose] = useState<CustomerExportPurpose | undefined>()
  const [exportPurposeNote, setExportPurposeNote] = useState('')
  const [exporting, setExporting] = useState(false)

  // 「导出」这一路的两处说明，共用同一个判据（判据本身没动，只是把原因写出来）：
  // 工具栏和确认弹窗各自解释权限或缺少的输入。
  const [claimOpen, setClaimOpen] = useState(false)
  const canExport = can('customer:export')
  const exportBlockedReasons = [
    ...(!exportPurpose ? ['请选择导出用途'] : []),
    // 用途选「其他」时后端要求写清具体用途（schema 里有最小长度校验），
    // 只把「其他」两个字交上去会被拒 —— 先说清楚，别让人白点一次。
    ...(exportPurpose === 'other' && !exportPurposeNote.trim()
      ? ['选择「其他」时必须填写导出用途说明']
      : []),
  ]

  // ---- 批量操作（03-API §7 的 batch-tag / batch-transfer） ----
  const [selectedIds, setSelectedIds] = useState<number[]>([])
  const [selectedNames, setSelectedNames] = useState<Record<number, string>>({})
  const [batchTagOpen, setBatchTagOpen] = useState(false)
  const [batchTagIds, setBatchTagIds] = useState<number[]>([])
  const [batchTagMode, setBatchTagMode] = useState<'add' | 'replace' | 'remove'>('add')
  const [batchTransferOpen, setBatchTransferOpen] = useState(false)
  const [batchOwner, setBatchOwner] = useState<{ id: number; name: string } | null>(null)
  const [batchReceipt, setBatchReceipt] = useState<(CustomerBatchTransferResult & { ownerName: string }) | null>(null)


  const customerLevelsQuery = useQuery({
    queryKey: ['dictionaries', 'customer_level'],
    queryFn: () => listDictionaries('customer_level'),
  })
  const levelOptions = [
    UNRATED_OPTION,
    ...(customerLevelsQuery.data ?? []).map(({ code, label }) => ({ value: code, label })),
  ]
  const tagsQuery = useQuery({
    queryKey: ['tags'],
    queryFn: () => listTags(false),
    enabled: batchTagOpen,
  })
  const isDistributor = searchParams.get('tab') === 'distribution'
  const canQuoteDistributor = isDistributor && can('quote:manage') && can('customer:view')
  const [quoteTarget, setQuoteTarget] = useState<{ value: number; label: string }>()
  useEffect(() => setQuoteTarget(undefined), [isDistributor, currentUser?.id])
  const filters = {
    is_distributor: isDistributor,
    keyword: keyword || undefined, level, activity,
    mine: scope === 'mine' ? true : undefined,
    pool_status: scope === 'pool' ? 'public' : undefined,
  }
  useEffect(() => {
    setSelectedIds([])
    setSelectedNames({})
    setBatchTagOpen(false)
    setBatchTransferOpen(false)
    setBatchOwner(null)
    setExportModalOpen(false)
    setClaimOpen(false)
    setPage(1)
  }, [isDistributor, keyword, level, scope, activity, stage, currentUser?.id])
  const stageDistQuery = useQuery({
    queryKey: ['customer-stage-distribution', filters, currentUser?.id],
    queryFn: () => listStageDistribution(filters),
  })
  const selectStage = (next?: string) => {
    setStage(next === stage ? undefined : next)
    setPage(1)
    setSelectedIds([])
    setSelectedNames({})
  }

  const refreshList = () => {
    void queryClient.invalidateQueries({ queryKey: ['customer-stage-distribution'] })
    void queryClient.invalidateQueries({ queryKey: ['customers'] })
    setSelectedIds([])
    setSelectedNames({})
  }

  const batchTagMutation = useMutation({
    mutationFn: () =>
      batchTagCustomers({ customer_ids: selectedIds, tag_ids: batchTagIds, mode: batchTagMode }),
    onSuccess: (result) => {
      Toast.success(`已处理 ${result.affected} 个客户`)
      setBatchTagOpen(false)
      setBatchTagIds([])
      refreshList()
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  const batchTransferMutation = useMutation({
    mutationFn: ({ owner, ids }: { owner: { id: number; name: string }; ids: number[] }) =>
      batchTransferCustomers({ customer_ids: ids, owner_id: owner.id }),
    onSuccess: (result, { owner, ids }) => {
      setBatchReceipt({ ...result, ownerName: owner.name })
      setBatchTransferOpen(false)
      setBatchOwner(null)
      for (const id of ids) {
        void queryClient.invalidateQueries({ queryKey: ['customer', id] })
      }
      refreshList()
    },
  })


  const query = useQuery({
    queryKey: ['customers', { ...filters, stage, page, pageSize, userId: currentUser?.id }],
    queryFn: () => listCustomers({ ...filters, stage, page, page_size: pageSize }),
  })

  // 非企微的历史导入、联系时间未知的客户只在列表顶部汇总，不再逐行重复「待补核」；
  // 企业微信导入是同步联系人，没有历史联系时间可补；这批客户占绝大多数，
  // 逐行重复「企业微信」来源没有信息量，行内不再显示，其他来源仍保留。
  // 只统计当前可见数量，跳过客户明细、联系人和订单统计。
  const unknownContactQuery = useQuery({
    queryKey: ['customers', 'unknown-contact', { scope, isDistributor, userId: currentUser?.id }],
    queryFn: () =>
      listCustomers({
        count_only: true, activity: 'unknown_contact', is_distributor: isDistributor,
        page: 1,
        page_size: 1,
        mine: scope === 'mine' ? true : undefined,
        pool_status: scope === 'pool' ? 'public' : undefined,
      }),
  })
  const unknownContactCount = unknownContactQuery.data?.total ?? 0

  /* 刚创建成功、需要在列表里闪一下的客户 id（1.5 秒后清空） */
  const [flashCustomerId, setFlashCustomerId] = useState<number | null>(null)
  /** 新建弹窗建完之后：关窗 + 把列表里刚建的那一行亮一下（表单与查重都在弹窗组件内部） */
  const handleCustomerCreated = (customer: Pick<Customer, 'id'>) => {
    setModalVisible(false)
    refreshList()
    setFlashCustomerId(customer.id)
    window.setTimeout(() => setFlashCustomerId((cur) => (cur === customer.id ? null : cur)), 1500)
  }

  const handleSearch = () => {
    setKeyword(keywordInput.trim())
    setPage(1)
  }
  /* 输入即查（2026-12-08 主人）：输入停 300ms 自动提交，不用回车或点查询 */
  const debouncedKeyword = useDebouncedValue(keywordInput)
  useEffect(() => {
    setKeyword(debouncedKeyword.trim())
    setPage(1)
  }, [debouncedKeyword])

  const handleExport = async () => {
    if (!exportPurpose || (exportPurpose === 'other' && !exportPurposeNote.trim())) return
    setExporting(true)
    try {
      await exportCustomersFiltered({
        ...filters,
        stage,
        purpose: exportPurpose,
        purpose_note: exportPurpose === 'other' ? exportPurposeNote.trim() : undefined,
      })
      Toast.success('客户数据已导出，导出用途已记入审计')
      setExportModalOpen(false)
      setExportPurpose(undefined)
      setExportPurposeNote('')
    } catch {
      Toast.error('导出失败，请检查权限或筛选范围后重试')
    } finally {
      setExporting(false)
    }
  }

  // 计数格：有值主色加粗，0 用浅灰；带上量词，避免单列一个数字看起来太空。
  const countCell = (value?: number, unit?: string) => {
    const count = value ?? 0
    return (
      <span
        style={{
          fontWeight: count > 0 ? 600 : 400,
          color: count > 0 ? 'var(--crm-text)' : 'var(--crm-text-3)',
        }}
      >
        {count}
        {unit && (
          <span style={{ marginLeft: 2, fontSize: 12, fontWeight: 400, color: 'var(--crm-text-3)' }}>
            {unit}
          </span>
        )}
      </span>
    )
  }

  // 「活跃状态」原本是独立一列，现在并进客户名称的下方小字。
  // `unknown` 统一显示「未跟进」：没跟进过就是没跟进，不因为来源是企微就藏起来。
  // 来源不再进列表：客户来源统一放到客户详情页的固定字段，列表只保留地区/状态这类
  // 行内补充信息，避免几千行重复来源名。
  const activityLabel = (record: Customer) => {
    const value = record.activity_status
    if (value === 'active') return '活跃'
    if (value === 'stale') return '沉睡'
    if (value === 'watch') return '关注'
    if (value === 'unknown' || !value) return '未跟进'
    return ''
  }

  const columns = [
    {
      title: '客户名称',
      dataIndex: 'name',
      align: 'left' as const,
      // 两行：上面公司名，下面「地区 · 来源 · 活跃状态」。
      // 那三列各自只有几个字却各占 90-120px，合到名字下面能省掉三列，
      // 顺带把横向滚动条也去掉（14 列 → 10 列）。
      // 260 → 210：实测这一列 268 时整表 1180 > 内容区 1130，横向滚动条又回来了
      // （2026-11-16 全站表格扫描）。210 仍够放「宁波家电01厂【演示造数】」。
      width: compact ? 215 : 210,
      render: (text: string, record: Customer) => {
        // 企微客户优先我自己填的备注名（后端算好放在 display_name），
        // 没备注才用昵称；`name` 仍留给编辑/查重，不在这里改。
        const shown = record.display_name || text
        // 同一个人给多个客户写了同样的备注名时，软件分不出谁是谁，
        // 只能把「重名」摆出来，让本人回企微补一个能区分的备注（2026-12-04）
        const duplicate = record.display_name_duplicate_count ?? 0
        return (
        <div style={{ width: '100%', minWidth: 0, textAlign: 'left' }}>
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'flex-start', gap: 4, minWidth: 0 }}>
            <button type="button" className="crm-text-action"
              style={{ color: 'var(--crm-primary)', display: 'inline-block', maxWidth: '100%', minWidth: 0, textAlign: 'left', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', fontWeight: 400 }}
              onClick={() => navigate(`/customers/${record.id}`)}
              title={shown}
            >
              {shown}
            </button>
            {duplicate > 1 && (
              <span
                title={`你有 ${duplicate} 个客户都叫「${shown}」，请在企微备注中补充公司、地区或职位，以便系统区分同名客户`}
                style={{
                  flex: 'none', padding: '0 4px', fontSize: 12, fontWeight: 500, lineHeight: '18px',
                  color: '#b26a00', background: '#fff4e5', border: '1px solid #ffd8a8',
                  borderRadius: 3, cursor: 'help', whiteSpace: 'nowrap',
                }}
              >
                重名
              </span>
            )}
          </div>
          <div
            title={[record.region, activityLabel(record), compact ? (record.pool_status === 'public' ? '公海' : `跟进人 ${record.follower_count ?? 0}`) : ''].filter(Boolean).join(' · ')}
            style={{ marginTop: 2, color: 'var(--crm-text-3)', fontSize: 12, fontWeight: 400, textAlign: 'left', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}
          >
            {compact ? `${customerLevelLabel(record.level)} · ` : ''}
            {[record.region, activityLabel(record)]
              .filter(Boolean)
              .join(' · ')}
            {compact ? ` · ${record.pool_status === 'public' ? '公海' : `跟进人 ${record.follower_count ?? 0}`}` : ''}
          </div>
        </div>
        )
      },
    },
    ...(compact
      ? []
      : [{
      title: (
        <span className="crm-help-label">
          等级
          <HelpTip forLabel="等级" text="根据合作价值分为核心、重要和一般。尚未评定的客户显示未分级" />
        </span>
      ),
      dataIndex: 'level',
      // 96 而不是 80：描边标签（未分级）比实心标签宽，80 时末尾会多出一个省略号
      width: 70,
      render: (value: string | null) =>
        value ? (
          // A 绿 / B 蓝 / C 橙：字母本身已经够辨识，不必再套一个色块。
          // 一列十几行色块叠在一起，整张表就是"彩灯"。
          <span
            style={{
              fontWeight: 600,
              color:
                value === 'A'
                  ? 'var(--crm-success)'
                  : value === 'B'
                    ? 'var(--crm-primary)'
                    : 'var(--crm-warning)',
            }}
          >
            {customerLevelLabel(value)}
          </span>
        ) : (
          // 「未分级」是**还没评**，不是一种等级：灰字即可
          <span style={{ color: 'var(--crm-text-3)' }}>未分级</span>
        ),
    }]),
    {
      // 领导六阶段：由订单/打样/报价事实自动推导（customer/stage.py），不占销售一分钟
      title: (
        <span className="crm-help-label">
          阶段
          <HelpTip forLabel="阶段" text="这里显示客户达到的最高阶段。上方按各项记录独立筛选" />
        </span>
      ),
      dataIndex: 'stage',
      width: compact ? 96 : 70,
      render: (_: unknown, record: Customer) =>
        record.stage ? (
          <span style={{ color: STAGE_TEXT_COLOR[record.stage] ?? 'var(--crm-text-2)' }}>
            {record.stage_label ?? record.stage}
          </span>
        ) : (
          '-'
        ),
    },
    // 三个计数列共用：**有值才上色加粗**，0 保持浅灰。
    // 全是同一种灰时，一列扫过去分不出「这家有 3 个商机」和「这家啥也没有」。
    ...(compact
      ? []
      : [{
          title: (
            <span className="crm-help-label">
              近12月项目
              <HelpTip forLabel="近12月项目" text="按聚水潭原单下单时间统计近 12 个月已关联的有效订单。拆单只算一次，未取得原单日期的暂不计入" />
            </span>
          ),
          dataIndex: 'recent_order_count',
          align: 'center' as const,
          width: 98,
          render: (value: number | undefined) => countCell(value, '单'),
        }]),
    {
      title: compact ? '项目 / 订单' : (
        <span className="crm-help-label">
          历史有效订单
          <HelpTip forLabel="历史有效订单" text="只统计已关联的聚水潭订单。分批出库、拆单只算一次，取消单不算" />
        </span>
      ),
      dataIndex: 'historical_order_count',
      align: 'center' as const,
      width: compact ? 118 : 110,
      render: (value: number | undefined, record: Customer) =>
        compact ? (
          /* 窄屏把「近12月项目」并到这一列：上一行近12月、下一行历史 */
          <div style={{ display: 'grid', gap: 2, justifyItems: 'center' }}>
            <span style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
              近12月 {countCell(record.recent_order_count, '单')}
            </span>
            <span style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
              历史 {countCell(value, '单')}
            </span>
          </div>
        ) : (
          countCell(value, '单')
        ),
    },
    ...(compact
      ? []
      : [{
          // 订单数旁边补两行常用信息：当前开放商机数 + 最近一次跟进时间。
          // 这两项接口本来就带，原来没展示，列表右侧只剩一串孤零零的数字显得很空。
          title: (
            <span className="crm-help-label">
              商机 / 跟进
              <HelpTip forLabel="商机 / 跟进" text="上行是当前仍开放的商机数量；下行是最近一次跟进时间，约定下次跟进已到期时会标为逾期" />
            </span>
          ),
          key: 'opportunity-followup',
          align: 'center' as const,
          width: 112,
          render: (_: unknown, record: Customer) => {
            const opportunities = record.current_opportunity_count ?? 0
            const followDate = parseBusinessTime(record.last_followup_at)
            const nextDate = parseBusinessTime(record.next_followup_at)
            const overdue = !!nextDate && beijingDayNumber(nextDate) < beijingDayNumber(new Date())
            const lastText = followDate ? formatBeijingDateTime(record.last_followup_at) : '未跟进'
            const nextText = nextDate
              ? `；约定下次跟进：${formatBeijingDateTime(record.next_followup_at)}${overdue ? '（已到期）' : ''}`
              : ''
            return (
              <div style={{ display: 'grid', gap: 2, justifyItems: 'center', lineHeight: '18px', whiteSpace: 'nowrap' }}>
                <span title="当前仍开放的商机数量" style={{ fontSize: 12, color: 'var(--crm-text-2)' }}>
                  商机 {countCell(opportunities)}
                </span>
                <span
                  title={`最近跟进：${lastText}${nextText}`}
                  style={{
                    fontSize: 12,
                    color: overdue ? 'var(--crm-warning)' : followDate ? 'var(--crm-text-2)' : 'var(--crm-text-3)',
                  }}
                >
                  {formatFollowUpDay(record.last_followup_at)}{overdue ? ' · 逾期' : ''}
                </span>
              </div>
            )
          },
        }]),
    {
      // PRD §6.1：客户列表要能直接看到标签
      title: '标签',
      dataIndex: 'tags',
      // 180 → 140：标签本来就会折行，收窄后空间让给客户名称
      width: compact ? 110 : 125,
      render: (tags: Customer['tags']) => {
        const list = tags ?? []
        if (list.length === 0) {
          return <span style={{ color: 'var(--crm-text-3)' }}>-</span>
        }
        // 标签不再一个个套灰胶囊：两个胶囊就折成两行，行高被撑、整表节奏被拉乱。
        // 改成一行灰字、「·」分隔，最多两个，多出来的收成「+N」。
        return (
          <span
            title={list.map((tag) => tag.name).join('·')}
            style={{ fontSize: 12, color: 'var(--crm-text-2)', whiteSpace: 'nowrap' }}
          >
            {list
              .slice(0, 2)
              .map((tag) => tag.name)
              .join('·')}
            {list.length > 2 && ` +${list.length - 2}`}
          </span>
        )
      }
    },
    ...(compact
      ? []
      : [{
          title: '跟进人',
          dataIndex: 'follower_count',
          align: 'center' as const,
          width: 115,
          render: (_v: unknown, record: Customer) => {
            if (record.pool_status === 'public') return '公海'
            const names = (record.followers ?? []).map((item) => item.name)
            if (!names.length) return '-'
            return `${names.slice(0, 2).join('、')}${names.length > 2 ? ` +${names.length - 2}` : ''}`
          },
        }]),
    {
      title: '状态',
      dataIndex: 'status',
      align: 'center' as const,
      width: compact ? 66 : 85,
      render: (v: string) => (v === 'active' ? (
        <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
          <span style={{ width: 6, height: 6, borderRadius: '50%', background: '#0e8a56', flexShrink: 0 }} />
          <span style={{ color: 'var(--crm-text)' }}>正常</span>
        </span>
      ) : (
        <span style={{ color: 'var(--crm-text-3)' }}>{v}</span>
      )),
    },
    ...(canQuoteDistributor ? [{
      title: '操作',
      key: 'distribution-quote',
      align: 'center' as const,
      width: 106,
      fixed: 'right' as const,
      render: (_: unknown, record: Customer) => (
        <Button size="small" theme="outline" type="primary"
          onClick={() => setQuoteTarget({ value: record.id, label: record.name })}>
          分销报价
        </Button>
      ),
    }] : []),
  ]

  return (
    <div className="page-container">
      {canQuoteDistributor && quoteTarget && (
        <CreateQuoteDialog key={quoteTarget.value} fixedCustomer={quoteTarget}
          onClose={() => setQuoteTarget(undefined)} />
      )}
      {claimOpen && <ShipmentClaimQueue initial={{kind:'customer', channel: isDistributor ? 'supply' : 'offline'}} onClose={() => setClaimOpen(false)} />}
      <PageHeader
        title="客户中心"
        subtitle={isDistributor ? '按聚水潭分销商编号归档，同名未关联订单请核对后认领' : '管理客户档案、联系人与跟进记录'}
        extra={
          <>
            {can('order:view') && (can('customer:update') || can('customer:assign')) && (
              <Button theme="borderless" icon={<IconLink />} onClick={() => setClaimOpen(true)}>
                {isDistributor ? '认领分销订单' : '关联历史订单'}
              </Button>
            )}
            {/* 导出独立授权；提示统一由 GuardedButton 渲染，整行显示在按钮下方。 */}
            <GuardedButton
              theme="borderless"
              icon={<IconDownload />}
              disabled={!canExport}
              blockedReasons={[CUSTOMER_EXPORT_PERMISSION_REASON]}
              action="导出"
              onClick={() => setExportModalOpen(true)}
            >
              导出
            </GuardedButton>
            {!isDistributor && (
              <Button type="primary" theme="solid" icon={<IconPlus />} onClick={() => setModalVisible(true)}>
                新建客户
              </Button>
            )}
          </>
        }
      />

      <SectionCard>
        <div className="customer-tabs-row">
          <Tabs type="line" activeKey={isDistributor ? 'distribution' : 'ordinary'}
            tabList={[{ tab: '普通客户', itemKey: 'ordinary' }, { tab: '分销客户', itemKey: 'distribution' }]}
            onChange={key => {
              setPage(1)
              setSelectedIds([])
              setSelectedNames({})
              setSearchParams(previous => {
                const next = new URLSearchParams(previous)
                if (key === 'distribution') next.set('tab', key)
                else next.delete('tab')
                return next
              })
            }}
          />
          <div className="customer-tabs-tools">
            <Input
              prefix={<IconSearch />}
              placeholder="搜索客户名称 / 简称 / 店铺名 / 联系人 / 联系方式"
              value={keywordInput}
              onChange={setKeywordInput}
              onEnterPress={handleSearch}
              style={{ width: 280 }}
              showClear
            />
            <Select
              borderless
              placeholder="客户等级"
              value={level}
              onChange={(value) => {
                setLevel(value as string | undefined)
                setPage(1)
              }}
              optionList={levelOptions}
              style={{ width: 104 }}
              showClear
            />
            <Select
              borderless
              value={scope}
              onChange={(value) => {
                setScope(value as Scope)
                setPage(1)
              }}
              optionList={SCOPE_OPTIONS}
              style={{ width: 104 }}
            />
            {/* 查询统一空心蓝边（主人 2026-12-08：不要实心、不用图标）；输入即查后它是立即查一次的兜底 */}
            <Button type="primary" theme="outline" onClick={handleSearch}>查询</Button>
          </div>
        </div>
        <div className="customer-list-body">
        {unknownContactCount > 0 && (
          <div
            style={{
              display: 'flex',
              alignItems: 'center',
              gap: 8,
              flexWrap: 'wrap',
              marginBottom: 10,
              padding: '8px 12px',
              background: 'var(--crm-surface-low)',
              border: '1px solid var(--crm-hairline)',
              borderRadius: 6,
              fontSize: 13,
              lineHeight: 1.6,
              color: 'var(--crm-text-2)',
            }}
          >
            <span>
              有 <strong style={{ color: 'var(--crm-text)' }}>{unknownContactCount}</strong>{' '}
              位历史导入客户没有联系时间，请补录真实跟进时间
            </span>
            <button
              type="button"
              className="crm-text-action"
              style={{ fontSize: 13, flex: '0 0 auto' }}
              onClick={() => {
                setActivity(activity === 'unknown_contact' ? undefined : 'unknown_contact')
                setPage(1)
              }}
            >
              {activity === 'unknown_contact' ? '清除筛选' : '查看'}
            </button>
          </div>
        )}
        {activity === 'unknown_contact' && (
          <div style={{ fontSize: 12, color: 'var(--crm-text-3)', marginBottom: 10 }}>
            仅显示非企微来源、联系时间未知且无跟进或业务进展的历史导入客户，补录跟进或导入联系日期后自动移出
          </div>
        )}

        <div className="customer-chips-row" role="group" aria-label="客户业务筛选">
          <span className="customer-chips-label">
            客户记录
            <HelpTip forLabel="客户记录" text="同一客户可出现在多项中，全部按客户去重。报价含可见草稿，打样含寄样。近365天有效订单达到1、2、3单，分别计入首单、返单、稳定复购。了解表示暂无上述记录。" />
          </span>
          <Button
            size="small"
            className={`stage-chip stage-chip--all${!stage ? ' is-active' : ''}`}
            aria-pressed={!stage}
            onClick={() => selectStage()}
          >
            全部 <span className="stage-chip-count">{stageDistQuery.data?.[0]?.total ?? 0}</span>
          </Button>
          {stageDistQuery.data?.map(item => (
            <Button
              key={item.stage}
              size="small"
              className={`stage-chip stage-chip--${item.stage}${stage === item.stage ? ' is-active' : ''}`}
              aria-pressed={stage === item.stage}
              onClick={() => selectStage(item.stage)}
            >
              {item.label}
              <span className="stage-chip-count">{item.count}</span>
            </Button>
          ))}
          {stageDistQuery.isError && (
            <Button size="small" theme="borderless" onClick={() => void stageDistQuery.refetch()}>
              重新加载客户统计
            </Button>
          )}
          <div style={{ flex: 1 }} />
          <Button
            theme="borderless"
            icon={<IconRefresh />}
            aria-label="刷新客户列表"
            title="刷新"
            onClick={refreshList}
          />
        </div>

        {batchReceipt && (
          <Banner fullMode={false} type={batchReceipt.unavailable || batchReceipt.documents_skipped ? 'warning' : 'success'}
            onClose={() => setBatchReceipt(null)} description={<div>
              <strong>{batchReceipt.affected
                ? `已将 ${batchReceipt.affected} 个客户转给${batchReceipt.ownerName}`
                : '本次没有变更客户跟进人'}</strong>
              {batchReceipt.already_assigned > 0 && <div>{batchReceipt.already_assigned} 个客户原本已有该同事跟进</div>}
              {batchReceipt.unavailable > 0 && <div>{batchReceipt.unavailable} 个客户已不可用</div>}
              {batchReceipt.documents_moved > 0 && <div>随同交接了 {batchReceipt.documents_moved} 项单据或生成文件</div>}
              {batchReceipt.documents_skipped > 0 && <div>{batchReceipt.documents_skipped} 项单据或生成文件已由其他同事接手，保留其归属</div>}
            </div>} />
        )}
        {selectedIds.length > 0 && (
          <div
            className="toolbar"
            style={{
              background: 'var(--crm-primary-softer)',
              border: '1px solid var(--crm-primary-soft)',
              padding: '8px 12px',
              borderRadius: 6,
              alignItems: 'center',
            }}
          >
            <span style={{ fontWeight: 600 }}>已选 {selectedIds.length} 个客户</span>
            {/* ⚠️ 必须与后端同码（2026-10-14 审查修）。
                后端 `POST /customers/batch-tag` 要 `customer:update`
                （`customer/tags_router.py`），而这里原来**没有任何判据** ——
                紧邻的「批量转移负责人」判了 `customer:assign`，只有这个漏了。
                内置的**财务**角色权限是 [customer:view, quote:view, order:view,
                payment:view, payment:manage, order:manage]，**没有 `customer:update`**，
                于是财务勾完客户、选好标签、点确认才吃 403 —— 正是本文件
                :98 注释自己反对的"点了才吃 403"。 */}
            {can('customer:update') && (
              <Button size="small" onClick={() => setBatchTagOpen(true)}>
                批量打标签
              </Button>
            )}
            {can('customer:assign') && (
              <Button size="small" onClick={() => {
                setBatchOwner(null)
                batchTransferMutation.reset()
                setBatchTransferOpen(true)
              }}>
                批量转交
              </Button>
            )}
            <div style={{ flex: 1 }} />
            <Button size="small" theme="borderless" onClick={() => { setSelectedIds([]); setSelectedNames({}) }}>
              取消选择
            </Button>
          </div>
        )}

        <Table<Customer>
          rowClassName={(row?: Customer) => (row && row.id === flashCustomerId ? 'flash-updated' : '')}
          className="customers-table"
          columns={columns}
          dataSource={query.data?.items ?? []}
          loading={query.isLoading}
          rowKey="id"
          size="middle"
          // 原来写死 1180，比内容区（1130）宽 50 —— 横向滚动条常驻，右边
          // 「操作」被切一半（2026-11-16 全站表格扫描抓到）。
          // 改成跟容器走：列多时按比例压缩，宁可略微挤一点也不横滚。
          scroll={{ x: '100%' }}
          empty={emptyText(query, '没有符合条件的客户', '请调整筛选条件')}
          rowSelection={can('customer:update') || can('customer:assign') ? {
            selectedRowKeys: selectedIds,
            onChange: (keys) => {
              const ids = (keys ?? []) as number[]
              const visibleNames = new Map(query.data?.items.map((customer) => [customer.id, customer.name]))
              setSelectedNames((previous) => Object.fromEntries(ids.map((id) => [
                id, visibleNames.get(id) ?? previous[id] ?? `客户编号 ${id}`,
              ])))
              setSelectedIds(ids)
            },
          } : undefined}
          pagination={false}
        />
        {(query.data?.total ?? 0) > 0 && (
          <div className="crm-table-pager">
            <span className="crm-table-pager-total">
              第 {(page - 1) * pageSize + 1}–{Math.min(page * pageSize, query.data?.total ?? 0)} 条，共 {query.data?.total ?? 0} 条
            </span>
            <div className="crm-table-pager-right">
              <Pagination
                currentPage={page}
                pageSize={pageSize}
                total={query.data?.total ?? 0}
                onPageChange={(nextPage: number) => setPage(nextPage)}
              />
              <Select
                size="small"
                borderless
                value={pageSize}
                optionList={[10, 20, 50, 100].map((size) => ({ value: size, label: `${size} 条 / 页` }))}
                onChange={(value) => {
                  setPageSize(value as number)
                  setPage(1)
                }}
              />
            </div>
          </div>
        )}
        </div>
      </SectionCard>

      <Modal
        width={520}
        title="导出客户"
        visible={exportModalOpen}
        onCancel={() => setExportModalOpen(false)}
        footer={
          <div className="workflow-modal-actions">
            <Button type="tertiary" onClick={() => setExportModalOpen(false)}>取消</Button>
            <GuardedButton type="primary" theme="solid" loading={exporting}
              disabled={exportBlockedReasons.length > 0} blockedReasons={exportBlockedReasons}
              onClick={() => void handleExport()}
            >确认导出</GuardedButton>
          </div>
        }
      >
        <div style={{ display: 'grid', gap: 12 }}>
          <div style={{ fontSize: 13, color: 'var(--crm-text-2)' }}>
            仅导出当前筛选范围内有权查看的客户，导出用途将记录在审计日志中
          </div>
          <Select
            value={exportPurpose}
            placeholder="请选择导出用途（必填）"
            optionList={CUSTOMER_EXPORT_PURPOSES}
            onChange={(value) => setExportPurpose(value as CustomerExportPurpose)}
            style={{ width: '100%' }}
          />
          {exportPurpose === 'other' && (
            <TextArea
              value={exportPurposeNote}
              placeholder="请说明具体用途（必填，最多 200 字）"
              maxLength={200}
              autosize={{ minRows: 2, maxRows: 4 }}
              onChange={setExportPurposeNote}
            />
          )}

        </div>
      </Modal>

      {/* 批量打标签 */}
      <Modal
        width={520}
        title={`批量打标签（已选 ${selectedIds.length} 个客户）`}
        visible={batchTagOpen}
        onCancel={() => setBatchTagOpen(false)}
        onOk={() => batchTagMutation.mutate()}
        confirmLoading={batchTagMutation.isPending}
        okText="确认"
        okButtonProps={{ disabled: batchTagIds.length === 0 }}
      >
        <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
          <div>
            <div style={{ fontSize: 12, color: 'var(--crm-text-3)', marginBottom: 4 }}>
              操作方式
            </div>
            <Select
              style={{ width: '100%' }}
              value={batchTagMode}
              onChange={(value) => setBatchTagMode(value as 'add' | 'replace' | 'remove')}
              optionList={[
                { value: 'add', label: '追加（保留原有标签）' },
                { value: 'replace', label: '覆盖（先清空原有标签）' },
                { value: 'remove', label: '摘除（移除选中的标签）' },
              ]}
            />
          </div>
          <div>
            <div style={{ fontSize: 12, color: 'var(--crm-text-3)', marginBottom: 4 }}>标签</div>
            <Select
              multiple
              style={{ width: '100%' }}
              placeholder="选择一个或多个标签"
              value={batchTagIds}
              onChange={(value) => setBatchTagIds((value as number[]) ?? [])}
              loading={tagsQuery.isLoading}
              optionList={(tagsQuery.data ?? []).map((tag) => ({
                value: tag.id,
                label: `${tag.name}（${tag.type}）`,
              }))}
            />
            {(tagsQuery.data ?? []).length === 0 && !tagsQuery.isLoading && (
              <div style={{ marginTop: 6, fontSize: 12, color: 'var(--crm-text-3)' }}>
                暂无标签，请前往<button type="button" className="crm-text-action" style={{ margin: '0 4px' }} onClick={() => { setBatchTagOpen(false); navigate('/settings?tab=tags') }}>「系统设置 › 客户标签」</button>建一个
              </div>
            )}
          </div>
        </div>
      </Modal>

      <Modal
        title="批量转交客户"
        className="workflow-scroll-modal"
        width="min(500px, calc(100vw - 24px))"
        visible={batchTransferOpen}
        onCancel={() => { if (!batchTransferMutation.isPending) setBatchTransferOpen(false) }}
        onOk={() => {
          if (batchOwner && selectedIds.length && !batchTransferMutation.isPending) {
            batchTransferMutation.mutate({ owner: batchOwner, ids: selectedIds })
          }
        }}
        okButtonProps={{ disabled: !batchOwner || !selectedIds.length }}
        confirmLoading={batchTransferMutation.isPending}
        okText="确认转交"
      >
        <div className="customer-handover">
          <div className="customer-handover-context">
            <strong>已选 {selectedIds.length} 个客户</strong>
            <ul className="customer-handover-selection">
              {selectedIds.map((id) => <li key={id}>{selectedNames[id] ?? `客户编号 ${id}`}</li>)}
            </ul>
          </div>
          <UserSearchSelect
            queryScope="customer-batch-transfer"
            activeOnly
            enabled={batchTransferOpen}
            disabled={batchTransferMutation.isPending}
            style={{ width: '100%' }}
            placeholder="按姓名或登录账号搜索接手人"
            value={batchOwner?.id}
            onChange={(id, name) => setBatchOwner(id && name ? { id, name } : null)}
          />
          <div className="customer-handover-context">
            只转交你名下的客户：接手人会加入跟进人，你从跟进人里移除；
            你名下未完成的待办和单据会跟着交给接手人
          </div>
          {batchTransferMutation.isError && <Banner type="warning" closeIcon={null} fullMode={false} description={batchTransferMutation.error.message} />}
        </div>
      </Modal>

      {/* 新建客户弹窗：与客户中心共用 CustomerCreateModal，字段/校验/查重只有一份 */}
      <CustomerCreateModal
        visible={modalVisible}
        onCancel={() => setModalVisible(false)}
        onCreated={handleCustomerCreated}
      />
    </div>
  )
}
