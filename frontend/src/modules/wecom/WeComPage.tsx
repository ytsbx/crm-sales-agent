import { formatBeijingTime, formatBeijingDate } from '../../shared/beijing-time'
import { humanizeBackendText } from '../../shared/humanize-text'
import { useEffect, useMemo, useRef, useState } from 'react'
import { useDebouncedValue } from '../../shared/use-debounced-value'
import { Link, useLocation, useSearchParams } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Banner, Button, Dropdown, Empty, Input, Modal, Popconfirm, Select, Table, Tag, Toast } from '@douyinfe/semi-ui'

import KpiStrip from '../../shared/components/KpiStrip'
import PageHeader from '../../shared/components/PageHeader'
import { usePermissions } from '../../shared/hooks/permissions'
import {
  previewWeComLeadImport,
  importWeComLeads,
  type WeComCompanyGroup,
  type WeComLeadImportPreview,
  getWeComReadiness,
  getWeComUnmatchedUserImpacts,
  getWeComTransferPreview,
  ignoreUnboundContact,
  listUnboundCompanyGroups,
  listUnboundContacts,
  listWeComSyncJobs,
  listWeComTransferItems,
  listWeComTransferPeople,
  retryWeComTransfer,
  syncWeComExternalContacts,
  syncWeComFollowRelations,
  syncWeComUsers,
  transferWeComRelations,
  type WeComSyncJob,
  type WeComTransferItem,
  type WeComTransferPeopleSelection,
  type WeComTransferPreview,
  type WeComUnboundContact,
  type WeComUnmatchedUserImpact,
  type WeComFollower,
} from '../../shared/api/wecom'
import { ApiError } from '../../shared/api/client'
import GuardedButton from '../../shared/components/GuardedButton'
import type { TagTone } from '../../shared/types'
import SectionCard from '../../shared/components/SectionCard'
import FormLabel from '../../shared/components/FormLabel'
import HelpTip from '../../shared/components/HelpTip'
import { optionMatcher } from '../../shared/components/optionMatch'
import './wecom-review.css'

/**
 * 企业微信待处理好友页面（左待处理 / 中企微详情 / 右候选公司）。
 *
 * 2026-12-05 起：企微好友统一先生成线索，不再直接建客户、也不再直接关联客户。
 * 这个页面只负责同步、核对、生成线索和离职交接；公司档案在线索中心「线索转客户」时才建。
 */

const JOB_STATUS_TONE: Record<string, TagTone> = {
  running: 'blue',
  success: 'green',
  partial: 'orange',
  failed: 'red',
}

const TRANSFER_RESULT_PAGE_SIZE = 10

/** 待处理说明用暖米色底 + 细琥珀色左边线，避免整块砖红/红棕文字压在白底上。 */
function ReviewHoldNotice({
  title,
  children,
  style,
}: {
  title: React.ReactNode
  children: React.ReactNode
  style?: React.CSSProperties
}) {
  return (
    <div
      style={{
        padding: '9px 11px',
        borderRadius: 'var(--crm-radius-sm)',
        background: '#FCFAF5',
        border: '1px solid #E8DFCF',
        borderLeft: '3px solid #D9A441',
        color: 'var(--crm-text-1)',
        ...style,
      }}
    >
      <div style={{ display: 'flex', gap: 8, alignItems: 'flex-start' }}>
        <span
          aria-hidden
          style={{
            width: 6,
            height: 6,
            borderRadius: '50%',
            background: '#D9A441',
            marginTop: 7,
            flex: '0 0 6px',
          }}
        />
        <div style={{ minWidth: 0 }}>
          <div style={{ fontWeight: 600, fontSize: 12.5 }}>{title}</div>
          <div style={{ marginTop: 2, fontSize: 12.5, fontWeight: 500, lineHeight: 1.65, color: 'var(--crm-text-2)' }}>
            {children}
          </div>
        </div>
      </div>
    </div>
  )
}

function TransferResultItem({ item, reviewLink }: { item: WeComTransferItem; reviewLink?: React.ReactNode }) {
  return (
    <li className="wecom-transfer-result-item">
      <div className="wecom-transfer-result-heading">
        <strong>{item.label || '未命名事项'}</strong>
        <span>{item.kind_label}{item.to_owner_name && ` · 拟接手人 ${item.to_owner_name}`}</span>
      </div>
      {item.crm_status !== 'not_applicable' && (
        <div className="wecom-transfer-result-status">
          <span>CRM</span>
          <Tag size="small" color={item.crm_status === 'moved' ? 'green' : JOB_STATUS_TONE[item.crm_status] ?? (item.crm_status === 'frozen' || item.crm_taken ? 'orange' : 'grey')}>
            {item.crm_taken ? '已被同事接手' : item.crm_status_label}
          </Tag>
          {item.crm_error && <span>{humanizeBackendText(item.crm_error)}</span>}
          {item.crm_status === 'frozen' && <span>请先完成撞单裁定，再发起一次交接</span>}
          {reviewLink}
        </div>
      )}
      {item.wecom_status !== 'not_applicable' && (
        <div className="wecom-transfer-result-status">
          <span>企业微信</span>
          <Tag size="small" color={item.wecom_status === 'transferred' ? 'green' : JOB_STATUS_TONE[item.wecom_status] ?? 'grey'}>
            {item.wecom_status_label}
          </Tag>
          {item.wecom_error && <span>{isWeComIpDenied(item.wecom_error) ? WECOM_IP_DENIED_NOTICE : humanizeBackendText(item.wecom_error)}</span>}
        </div>
      )}
    </li>
  )
}

const SYNC_ACTIONS = {
  // 部门以天初 OA 为准（设置页「按天初对齐部门」），企微这边不再生成第二棵部门树。
  users: { label: '同步成员', description: '把企微员工与已有 CRM 账号对应起来', run: syncWeComUsers, scope: 'contact' },
  external: { label: '同步外部联系人', description: '拉取客户的昵称和企业名称，供建档前核对', run: syncWeComExternalContacts, scope: 'external' },
  follow: { label: '同步跟进关系', description: '同步企微好友的跟进员工', run: syncWeComFollowRelations, scope: 'external' },
} as const

const WECOM_IP_DENIED_NOTICE = '企业微信拒绝了当前服务器的连接，请联系管理员检查企微可信 IP 设置'

function isWeComIpDenied(message?: string | null) {
  return Boolean(message && /错误\s*60020\b|not allow to access from your ip/i.test(message))
}

function syncJobNotes(job: WeComSyncJob): string[] {
  if (job.job_type !== 'user') return []
  const { conflicts, not_returned: notReturned } = job.detail ?? {}
  const notes = []
  if (Array.isArray(conflicts) && conflicts.length) {
    notes.push(`${conflicts.length} 人的账号绑定有冲突，待人工核对`)
  }
  if (Array.isArray(notReturned) && notReturned.length) {
    const names = notReturned.slice(0, 5).join('、')
    notes.push(`本次未返回 ${notReturned.length} 人，原绑定保留（${names}${notReturned.length > 5 ? '等' : ''}）`)
  }
  return notes
}

/** 运行中的外部联系人同步：给用户一个真实进度，不再一直显示 0 成功 / 0 失败。 */
function syncProgressText(job: WeComSyncJob): string | null {
  if (job.status !== 'running' || !job.progress) return null
  const {
    contacts_fetched: contacts,
    contacts_total: totalContacts,
    batch_index: batch,
    batch_total: total,
  } = job.progress
  const parts: string[] = []
  if (typeof contacts === 'number') {
    const verb = job.job_type === 'follow_relation' ? '已核对' : '已拉取'
    const suffix = typeof totalContacts === 'number' && totalContacts > 0
      ? ` / ${totalContacts.toLocaleString()}`
      : ''
    parts.push(`${verb} ${contacts.toLocaleString()}${suffix} 位好友`)
  }
  if (typeof batch === 'number' && typeof total === 'number' && total > 0) {
    parts.push(`成员批次 ${batch}/${total}`)
  }
  return parts.length ? parts.join('，') : null
}

const UNNAMED_COMPANY_REASON = '只有公司简称，需确认公司全称'
const SHORT_COMPANY_REVIEW_REASON = '只有公司简称且存在同名记录，需人工确认'

/** 列表上只显示人话短标签，完整原因看详情。 */
const REVIEW_REASON_LABELS: Record<string, string> = {
  '有跟进员工没有对应的 CRM 账号': '添加人未绑定 CRM',
  '添加人没有对应的 CRM 账号': '添加人未绑定 CRM',
  '没有跟进员工，无法确定归属': '缺少跟进员工',
  '没有跟进员工，无法确定添加人': '缺少跟进员工',
  '客户在公海，请先领取后再导入': '同名客户在公海，没有跟进人',
  '联系人姓名为空或超长': '联系人姓名缺失或过长',
  '同一跟进人给多个客户写了相同备注，需先补区分': '客户备注重复',
  '客户名称超长': '公司名称过长',
  '公司名称疑似重复，需人工确认': '公司名疑似重复',
  '已有同来源联系人，请核对关联': '已有同来源联系人',
  '存在同名或不可用客户，需人工确认': '有同名或不可用客户',
  '已有同名个人客户，需确认是否同一人': '已有同名个人客户',
  '存在多条同名客户，需人工确认': '有多条同名客户',
  '存在同名但不可用的客户，需人工确认': '同名客户不可用',
}

function importReviewLabel(reason: string, peers: readonly string[] = []) {
  if (reason === UNNAMED_COMPANY_REASON) return '企微未提供公司名称，待核对'
  if (reason !== SHORT_COMPANY_REVIEW_REASON) return REVIEW_REASON_LABELS[reason] ?? reason

  const sameShortName = peers.some(peer => peer.startsWith('同简称联系人：'))
  const sameCrmName = peers.some(peer => peer.startsWith('已有客户：'))
  if (sameShortName && sameCrmName) return '企微简称相同，CRM 有同名客户档案'
  if (sameShortName) return '多位企微联系人使用相同公司简称'
  if (sameCrmName) return '企微简称与已有 CRM 客户同名'
  if (peers.some(peer => peer.startsWith('相似简称联系人：'))) return '企微联系人使用了相似的公司简称'
  return '企微公司简称待核对'
}

function companyGroupReviewLabel(group: WeComCompanyGroup) {
  return importReviewLabel(group.hold_reason, group.contacts.flatMap(contact => contact.import_hold_peers ?? []))
}

const IMPORT_REVIEW_GUIDANCE: Record<string, string> = {
  '有跟进员工没有对应的 CRM 账号': '请确认跟进员工有在用的 CRM 账号，并核对两边的手机号。同步成员后，系统会尝试匹配。',
  '添加人没有对应的 CRM 账号': '请确认跟进员工有在用的 CRM 账号，并核对两边的手机号。同步成员后，系统会尝试匹配。',
  '没有跟进员工，无法确定归属': '请同步跟进关系。如果仍未找到员工，请在企业微信核实这位好友由谁跟进。',
  '没有跟进员工，无法确定添加人': '请同步跟进关系。如果仍未找到员工，请在企业微信核实这位好友由谁跟进。',
  '客户在公海，请先领取后再导入': '请先在客户中心领取同名公海客户或指派跟进人，再在线索转客户时关联',
  [SHORT_COMPANY_REVIEW_REASON]: '请核实公司全称，完成账号绑定后按添加人生成线索，转为客户时可合并至同一企业',
  [UNNAMED_COMPANY_REASON]: '请确认客户类型，企业全称将作为线索的建议公司，转为客户时建立档案',
  '联系人姓名为空或超长': '请将企微好友备注改为 1 至 64 个字符，再同步跟进关系。没有备注时请核对好友昵称并同步外部联系人。',
  '同一跟进人给多个客户写了相同备注，需先补区分': '请在企微备注中补充公司、地区或职位以区分同名联系人，再重新同步',
  '客户名称超长': '请核对公司全称，修正企微资料后重新同步',
  '公司名称疑似重复，需人工确认': '请核对同名客户及联系人，转为客户时选择关联已有客户或新建客户',
  '已有同来源联系人，请核对关联': '请在客户中心核对联系人及所属客户，转为客户时关联',
  '存在同名或不可用客户，需人工确认': '请核对同名客户的档案状态，转为客户时选择对应记录',
  '已有同名个人客户，需确认是否同一人': '请核对联系人及企微身份，确认同一人后关联已有个人客户，否则新建客户',
  '存在多条同名客户，需人工确认': '请根据联系人、负责人和企微来源区分同名客户，转为客户时关联',
  '存在同名但不可用的客户，需人工确认': '请在客户中心核实同名客户是否已删除或停用，再决定关联或新建',
}

/** 逐条待处理只列“会卡住生成线索”的原因，与后端 lead_import 预览同一套判定。 */
const LEAD_REVIEW_REASONS = [
  '添加人没有对应的 CRM 账号',
  '没有跟进员工，无法确定添加人',
  '联系人姓名为空或超长',
] as const

/** 与后端 `grouping.COMPANY_REVIEW_REASONS` 保持一致：只有这些原因能按公司整组处理。 */
const COMPANY_REVIEW_REASONS = new Set([
  UNNAMED_COMPANY_REASON,
  SHORT_COMPANY_REVIEW_REASON,
  '公司名称疑似重复，需人工确认',
  '存在多条同名客户，需人工确认',
  '存在同名但不可用的客户，需人工确认',
])

/** 名单上一行放下「谁加了这个客户」：未开通 CRM 的直接标出来，方便判断归谁。 */
function followerSummary(followers: WeComFollower[]) {
  const active = followers.filter((follower) => follower.status === 'active')
  if (!active.length) return '无'
  return active
    .map((follower) => `${follower.name || follower.wecom_userid}${follower.crm_user_id ? '' : '（账号未匹配）'}`)
    .join('、')
}

const REVIEW_PEER_LABELS = new Map([
  ['同简称联系人', '同简称联系人'],
  ['相似简称联系人', '相似简称联系人'],
  ['已有客户', '已有客户'],
  ['待确认', '待处理公司'],
])

function ReviewPeers({ peers }: { peers: string[] }) {
  const groups = new Map<string, string[]>()
  for (const peer of peers) {
    const separator = peer.indexOf('：')
    const group = separator < 0 ? undefined : REVIEW_PEER_LABELS.get(peer.slice(0, separator))
    const label = group ?? '相关联系人'
    const name = group ? peer.slice(separator + 1).trim() : peer
    const names = groups.get(label) ?? []
    names.push(name)
    groups.set(label, names)
  }

  return (
    <dl aria-label="核对线索" style={{ display: 'grid', gap: 8, margin: '0 0 14px' }}>
      {[...groups].map(([label, names]) => (
        <div key={label} style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'baseline', gap: '4px 12px' }}>
          <dt style={{ fontWeight: 600, fontSize: 12, flex: '0 0 112px' }}>
            {label} <span style={{ color: 'var(--crm-text-3)', fontWeight: 500 }}>{names.length}</span>
          </dt>
          <dd style={{ margin: 0, minWidth: 0, flex: '1 1 180px' }}>
            <ul style={{ display: 'flex', flexWrap: 'wrap', gap: 6, margin: 0, padding: 0, listStyle: 'none' }}>
              {names.map((name, index) => (
                <li key={`${index}:${name}`} style={{
                  background: 'var(--crm-surface-low)',
                  color: 'var(--crm-text-2)',
                  borderRadius: 'var(--crm-radius-sm)',
                  padding: '2px 7px',
                  fontSize: 12,
                  fontWeight: 500,
                  lineHeight: 1.6,
                  overflowWrap: 'anywhere',
                  minWidth: 0,
                  maxWidth: '100%',
                }}>
                  {name}
                </li>
              ))}
            </ul>
          </dd>
        </div>
      ))}
    </dl>
  )
}

/** 列表里不把同名联系人串成一长句，只提示“另相关 N 人”；全量名单放在详情。 */
function holdReasonSummary(row: WeComUnboundContact) {
  const peers = row.import_hold_peers ?? []
  const reason = importReviewLabel(row.import_hold_reason ?? '', peers)
  return peers.length ? `${reason} · 另相关 ${peers.length} 人` : reason
}

function CompanyGroupPanel({
  group,
  onSplit,
}: {
  group: WeComCompanyGroup
  /** 把这一组拆开、逐条查看（分组只用于查看，不再整组建档）。 */
  onSplit: () => void
}) {
  const first = group.contacts[0]

  return (
    <>
      <div style={{ display: 'flex', alignItems: 'center', gap: 12, marginBottom: 14 }}>
        <div style={{
          width: 44,
          height: 44,
          borderRadius: '50%',
          background: 'var(--crm-surface-low)',
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
          overflow: 'hidden',
          flex: '0 0 44px',
        }}>
          {first?.avatar
            ? <img src={first.avatar} alt="" style={{ width: '100%', height: '100%' }} />
            : (group.label || '?').slice(0, 1)}
        </div>
        <div style={{ minWidth: 0 }}>
          <div style={{ fontSize: 16, fontWeight: 600 }}>{group.label}</div>
          <div style={{ fontSize: 12, fontWeight: 500, color: 'var(--crm-text-3)', marginTop: 2 }}>
            {group.contact_count} 位待处理好友
            {group.follower_names.length > 0 && ` · 跟进人：${group.follower_names.join('、')}`}
          </div>
          {group.full_name && group.short_name && group.full_name !== group.short_name && (
            <div style={{ fontSize: 12, fontWeight: 500, color: 'var(--crm-text-3)', marginTop: 2 }}>
              简称 {group.short_name}，全称 {group.full_name}
            </div>
          )}
        </div>
      </div>

      <ReviewHoldNotice title={companyGroupReviewLabel(group)} style={{ marginBottom: 14 }}>
        {group.hold_reason === SHORT_COMPANY_REVIEW_REASON
          ? '请核对公司全称，添加人绑定 CRM 后可生成线索，转为客户时可合并至同一企业'
          : IMPORT_REVIEW_GUIDANCE[group.hold_reason] ?? '添加人绑定 CRM 后可生成线索'}
      </ReviewHoldNotice>

      <div style={{
        display: 'flex',
        flexWrap: 'wrap',
        gap: 8,
        marginBottom: 14,
        justifyContent: 'flex-end',
      }}>
        <Button theme="borderless" onClick={onSplit}>按好友查看</Button>

      </div>

      <div style={{ fontWeight: 600, fontSize: 13, marginBottom: 8 }}>
        组内好友
        <span style={{ marginLeft: 6, fontWeight: 500, color: 'var(--crm-text-3)' }}>{group.contact_count} 位</span>
        <Tag size="small" color="grey" style={{ marginLeft: 8 }}>全部待处理</Tag>
      </div>
      <Table<WeComUnboundContact>
        columns={[
          {
            title: '联系人',
            dataIndex: 'name',
            width: 240,
            render: (_value, record) => (
              <div
                title={record.name || '未命名'}
                style={{ fontWeight: 600, whiteSpace: 'normal', wordBreak: 'break-word', lineHeight: 1.4 }}
              >
                {record.name || '未命名'}
              </div>
            ),
          },
          {
            title: '跟进员工',
            dataIndex: 'followers',
            render: (_value, record) => (
              <span style={{ color: 'var(--crm-text-2)', fontSize: 12.5 }}>
                {followerSummary(record.followers)}
              </span>
            ),
          },
        ]}
        dataSource={group.contacts}
        rowKey="id"
        size="small"
        pagination={false}
        tableLayout="fixed"
        scroll={{ y: 360 }}
        empty="这一组没有联系人"
      />

      <div style={{ marginTop: 16, fontSize: 12, color: 'var(--crm-text-3)', lineHeight: 1.7 }}>
        同一企业的联系人分别生成线索，转为客户时可关联至同一企业
      </div>
    </>
  )
}

export default function WeComPage() {
  const queryClient = useQueryClient()
  const { can } = usePermissions()
  const canManage = can('wecom:manage')
  const canSyncDirectory = can('wecom:sync_directory')
  const canSyncContacts = can('wecom:sync_contacts')
  const canSync = canSyncDirectory || canSyncContacts
  const canExecuteTransfer = can('wecom:transfer')
  const canPreviewTransfer = canExecuteTransfer || can('wecom:transfer_preview')
  const canViewDisputes = can('customer:view')
  const location = useLocation()
  const [searchParams] = useSearchParams()
  // 从客户中心「去企业微信处理」跳过来时带上客户名，直接过滤待处理列表。
  const linkedKeyword = searchParams.get('keyword')?.trim() ?? ''
  const transferToResume = location.state?.resumeWeComTransfer as Partial<WeComTransferPeopleSelection> | undefined
  const canPreviewImport = can('wecom:import_preview') || can('wecom:import')
  // 2026-12-05 口径：企微好友一律先生成线索，不再直接建客户，所以只校验「生成线索」所需权限。
  const canImport = can('wecom:import') && can('lead:create')

  const [importPreview, setImportPreview] = useState<WeComLeadImportPreview | null>(null)
  const [keywordInput, setKeywordInput] = useState(linkedKeyword)
  const [keyword, setKeyword] = useState(linkedKeyword)
  /* 输入即查（2026-12-08 主人）：输入停 300ms 自动提交，不用回车或点查询 */
  const debouncedKeyword = useDebouncedValue(keywordInput)
  useEffect(() => {
    setKeyword(debouncedKeyword.trim())
    setPage(1)
    setGroupPage(1)
  }, [debouncedKeyword])
  const [holdReason, setHoldReason] = useState<string>()
  const [page, setPage] = useState(1)
  const [activeId, setActiveId] = useState<number | null>(null)
  /** 默认按好友处理：一个好友一条线索；公司分组只用于核对公司名。 */
  const [reviewMode, setReviewMode] = useState<'company' | 'contact'>('contact')
  const [groupPage, setGroupPage] = useState(1)
  const [activeGroupKey, setActiveGroupKey] = useState<string | null>(null)
  const [transferVisible, setTransferVisible] = useState(Boolean(transferToResume))
  const [transferResultPage, setTransferResultPage] = useState(1)
  const [transferResultFilter, setTransferResultFilter] = useState<'all' | 'pending' | 'frozen'>('all')
  const [jobsVisible, setJobsVisible] = useState(false)
  const [unmatchedUsersVisible, setUnmatchedUsersVisible] = useState(false)
  const [selectedSyncJob, setSelectedSyncJob] = useState<WeComSyncJob | null>(null)
  const [jobsPage, setJobsPage] = useState(1)
  const [jobType, setJobType] = useState<string>()
  const [transferForm, setTransferForm] = useState<Partial<WeComTransferPeopleSelection>>(transferToResume ?? {})
  //: 交接走三步：填人 → **先看清单** → 执行后看逐项结果。
  //: 中间那步是必须的：合并/交接这类不可逆动作，不能点一下才发现
  //: 有两百个对象跟着换人。
  const [transferStage, setTransferStage] = useState<'form' | 'preview' | 'result'>('form')
  const [transferPreview, setTransferPreview] = useState<WeComTransferPreview | null>(null)
  //: 逐项调整过的接手人（键 `kind:business_id`）。业务方 2026-10-06 定：
  //: "交接清单可以逐项调整" —— 某个客户本来就该归另一位同事时不用再操作一遍。
  const [transferAssignees, setTransferAssignees] = useState<Record<string, number>>({})
  const [transferJob, setTransferJob] = useState<WeComSyncJob | null>(null)
  const readinessQuery = useQuery({
    queryKey: ['wecom-readiness'],
    queryFn: getWeComReadiness,
    refetchInterval: q => q.state.data?.auto_leads && q.state.data.counts.importable_contacts ? 15_000 : 60_000,
  })
  const unmatchedUsersQuery = useQuery({
    queryKey: ['wecom-unmatched-users'],
    queryFn: getWeComUnmatchedUserImpacts,
    enabled: unmatchedUsersVisible,
  })

  const groupHoldReason = holdReason && COMPANY_REVIEW_REASONS.has(holdReason) ? holdReason : undefined
  const listOptions = {
    queryKey: ['wecom-unbound', { keyword, holdReason, page }],
    queryFn: () => listUnboundContacts({ keyword, hold_reason: holdReason, page, page_size: 20 }),
    staleTime: 30_000,
  }
  const groupOptions = {
    queryKey: ['wecom-company-groups', { keyword, holdReason: groupHoldReason, groupPage }],
    queryFn: () => listUnboundCompanyGroups({ keyword, hold_reason: groupHoldReason, page: groupPage, page_size: 20 }),
    staleTime: 30_000,
  }
  const listQuery = useQuery({ ...listOptions, enabled: reviewMode === 'contact' })
  const groupQuery = useQuery({ ...groupOptions, enabled: reviewMode === 'company' })

  const warmReviewMode = (mode: typeof reviewMode) => {
    if (mode === reviewMode) return
    if (mode === 'company') void queryClient.prefetchQuery(groupOptions)
    else void queryClient.prefetchQuery(listOptions)
  }

  const groups = useMemo(
    () => (groupQuery.isError ? [] : groupQuery.data?.items ?? []),
    [groupQuery.isError, groupQuery.data],
  )
  const activeGroup = groups.find((group) => group.key === activeGroupKey) ?? groups[0]
  const rows = useMemo(() => listQuery.isError ? [] : listQuery.data?.items ?? [], [listQuery.isError, listQuery.data])
  useEffect(() => {
    if (listQuery.data && page > 1 && !listQuery.data.items.length) setPage(1)
    if (groupQuery.data && groupPage > 1 && !groupQuery.data.items.length) setGroupPage(1)
  }, [listQuery.data, page, groupQuery.data, groupPage])
  const active = rows.find((row) => row.id === activeId) ?? rows[0]

  const detailScrollRef = useRef<HTMLDivElement>(null)
  const reviewSubject = reviewMode === 'company' ? activeGroup?.key : active?.id
  useEffect(() => {
    const panel = detailScrollRef.current
    if (panel) panel.scrollTop = 0
  }, [reviewMode, reviewSubject])

  const jobsQuery = useQuery({
    queryKey: ['wecom-jobs', jobsPage, jobType],
    queryFn: () => listWeComSyncJobs({ page: jobsPage, page_size: 10, job_type: jobType }),
    enabled: jobsVisible,
    // 同步任务在跑就每 3 秒刷新，任务详情里的进度/成功数不用手动刷新。
    refetchInterval: (query) => query.state.data?.items?.some(job => job.status === 'running') ? 3000 : false,
    refetchIntervalInBackground: true,
  })

  const memberJobQuery = useQuery({
    queryKey: ['wecom-jobs', 'last-member-sync'],
    queryFn: () => listWeComSyncJobs({ job_type: 'user', page_size: 1 }),
  })
  const externalJobQuery = useQuery({
    queryKey: ['wecom-jobs', 'last-external-sync'],
    queryFn: () => listWeComSyncJobs({ job_type: 'external_contact', page_size: 1 }),
    refetchInterval: (query) => query.state.data?.items[0]?.status === 'running' ? 3000 : false,
    refetchIntervalInBackground: true,
  })
  const followJobQuery = useQuery({
    queryKey: ['wecom-jobs', 'last-follow-sync'],
    queryFn: () => listWeComSyncJobs({ job_type: 'follow_relation', page_size: 1 }),
    // 跟进关系同步已改为后台任务：进行中每 3 秒刷新一次，完成后停止
    refetchInterval: (query) => query.state.data?.items?.[0]?.status === 'running' ? 3000 : false,
    refetchIntervalInBackground: true,
  })

  const usersQuery = useQuery({
    queryKey: ['wecom-transfer-people'],
    queryFn: listWeComTransferPeople,
    enabled: transferVisible && canPreviewTransfer,
  })

  const transferPeople = usersQuery.data ?? []
  const selectedHandover = transferPeople.some((person) => person.id === transferForm.handover_user_id)
  const takeoverPeople = transferPeople.filter((person) =>
    person.status === 'active' && person.id !== transferForm.handover_user_id,
  )
  const transferResultQueryKey = ['wecom-transfer-result', transferJob?.id]
  const transferResultEnabled = transferVisible && transferStage === 'result' && Boolean(transferJob)
  const transferItemsQuery = useQuery({
    queryKey: [...transferResultQueryKey, 'items', transferResultPage, transferResultFilter],
    queryFn: () => listWeComTransferItems(transferJob!.id, {
      page: transferResultPage,
      page_size: TRANSFER_RESULT_PAGE_SIZE,
      pending_only: transferResultFilter === 'pending' || undefined,
      crm_status: transferResultFilter === 'frozen' ? 'frozen' : undefined,
    }),
    enabled: transferResultEnabled,
  })
  const transferPendingQuery = useQuery({
    queryKey: [...transferResultQueryKey, 'pending'],
    queryFn: () => listWeComTransferItems(transferJob!.id, { pending_only: true, page_size: 1 }),
    enabled: transferResultEnabled,
  })
  const transferOpenTotal = transferPendingQuery.data?.total ?? 0
  const transferItemTotal = transferItemsQuery.data?.total ?? 0
  const transferMode = readinessQuery.data?.can_sync_external ? 'CRM 和企微' : '仅 CRM'

  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ['wecom-unmatched-users'] })
    void queryClient.invalidateQueries({ queryKey: ['wecom-unbound'] })
    void queryClient.invalidateQueries({ queryKey: ['wecom-company-groups'] })
    void queryClient.invalidateQueries({ queryKey: ['wecom-candidates'] })
    void queryClient.invalidateQueries({ queryKey: ['wecom-jobs'] })
    void queryClient.invalidateQueries({ queryKey: ['wecom-readiness'] })
    void queryClient.invalidateQueries({ queryKey: ['customers'] })
  }

  const syncMutation = useMutation({
    mutationFn: (run: () => Promise<WeComSyncJob>) => run(),
    onSuccess: (job) => {
      if (job.status === 'running') {
        Toast.info(
          job.job_type === 'external_contact'
            ? '外部联系人同步已开始，通常几十秒完成，完成后会自动刷新'
            : '跟进关系同步已开始，联系人较多时需要几分钟，完成后会自动刷新',
        )
        refresh()
        return
      }
      const conflicts = job.detail?.conflicts
      const notReturned = job.detail?.not_returned
      if (job.job_type === 'user' && Array.isArray(conflicts) && conflicts.length) {
        Toast.warning(`成员同步完成，${conflicts.length} 人的手机号或账号绑定有冲突，请人工核对`)
      } else if (job.job_type === 'user' && Array.isArray(notReturned) && notReturned.length) {
        Toast.warning(`成员同步完成，${notReturned.length} 人本次未返回，原绑定已保留`)
      } else if (job.status === 'partial' || job.fail_count > 0) {
        Toast.warning(`同步未全部完成：成功 ${job.success_count} 项，失败 ${job.fail_count} 项，请查看同步记录`)
      } else Toast.success(`同步完成，成功 ${job.success_count} 项`)
      refresh()
    },
    onError: (error: Error) => {
      Toast.error(isWeComIpDenied(error.message) ? WECOM_IP_DENIED_NOTICE : error.message)
      // 整批外部失败也会保存失败任务；刷新列表，避免错误提示后仍显示旧记录。
      void queryClient.invalidateQueries({ queryKey: ['wecom-jobs'] })
    },
  })

  const importPreviewMutation = useMutation({
    mutationFn: previewWeComLeadImport,
    onSuccess: (preview) => {
      setImportPreview(preview)
      importCustomersMutation.reset()
    },
    onError: (error: Error) => { if (!importPreview) Toast.error(error.message) },
  })
  const importCustomersMutation = useMutation({
    mutationFn: importWeComLeads,
    onSuccess: (result) => {
      Toast.success(`已生成 ${result.import_leads} 条线索，${result.held_contacts} 位待人工处理`)
      setImportPreview(null)
      refresh()
    },
  })
  const staleImportPreview = importCustomersMutation.error instanceof ApiError && importCustomersMutation.error.status === 409
  const importBlocked = staleImportPreview ? '这份预览已过期，请重新预览'
    : importPreviewMutation.isPending ? '正在更新预览'
      : !importPreview?.import_leads ? '当前没有可生成线索的联系人'
        : ''

  const splitActiveGroup = () => {
    if (!activeGroup) return
    setReviewMode('contact')
    setKeywordInput(activeGroup.label)
    setKeyword(activeGroup.label)
    setPage(1)
    setActiveId(activeGroup.contacts[0]?.id ?? null)
  }

  const ignoreMutation = useMutation({
    mutationFn: (contact: WeComUnboundContact) => ignoreUnboundContact(contact.id, '界面标记暂不处理'),
    onSuccess: (_, contact) => {
      Toast.success(`「${contact.name || '未命名联系人'}」已移出待处理`)
      refresh()
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  const resetTransfer = () => {
    setTransferVisible(false)
    setTransferStage('form')
    setTransferPreview(null)
    setTransferJob(null)
    setTransferResultPage(1)
    setTransferResultFilter('all')
    setTransferAssignees({})
    setTransferForm({})
  }

  const previewMutation = useMutation({
    mutationFn: () =>
      getWeComTransferPreview(transferForm.handover_user_id!, transferForm.takeover_user_id!),
    onSuccess: (preview) => {
      setTransferPreview(preview)
      setTransferStage('preview')
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  const transferMutation = useMutation({
    mutationFn: () =>
      transferWeComRelations({
        handover_user_id: transferForm.handover_user_id!,
        takeover_user_id: transferForm.takeover_user_id!,
        // 没配外部联系人 secret 时只转 CRM 侧，避免调企微报错白跑一趟
        transfer_wecom: Boolean(readinessQuery.data?.can_sync_external),
        item_assignees: Object.keys(transferAssignees).length ? transferAssignees : undefined,
      }),
    onSuccess: (job) => {
      const detail = (job.detail ?? {}) as Record<string, unknown>
      const failed = Number(detail.failures_count ?? 0)
      const frozen = Number(detail.frozen ?? 0)
      // 并发下被同事先接走的客户（第九批复审 P1）：后端按"跳过"处理、保留同事的归属，
      // 这里必须如实报出来 —— 否则操作者以为客户都交接完了，实际有几个留在了别人名下。
      const skipped = Number(detail.customers_skipped ?? 0)
      // **按实际结果说人话**：不再笼统报"继承完成"。
      // 部分成功时要说清成功了多少、还剩多少、下一步去哪处理。
      const parts: string[] = []
      if (frozen) parts.push(`${frozen} 个客户因撞单争议被冻结`)
      if (skipped) parts.push(`${skipped} 个客户已由其他同事接手（保留其归属）`)
      if (failed) parts.push(`${failed} 项没成`)
      if (failed || frozen) {
        Toast.warning(`交接结果：${parts.join('、')}。请查看逐项结果`)
      } else if (skipped) {
        // 没有"待处理"的项（跳过的项是终态，不会出现在下面的未完成清单里），
        // 所以别再说"可在下方逐项处理"，免得操作者去下面找却找不到
        Toast.warning(`交接完成：${parts.join('、')}`)
      } else {
        Toast.success('交接完成')
      }
      setTransferJob(job)
      setTransferResultPage(1)
      setTransferStage('result')
      refresh()
      void queryClient.invalidateQueries({ queryKey: ['customers'] })
      void queryClient.invalidateQueries({ queryKey: ['opportunities'] })
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  const retryMutation = useMutation({
    mutationFn: () => retryWeComTransfer(transferJob!.id),
    onSuccess: async (result) => {
      // **任务汇总跟着重试结果一起刷新**（返修单第六批第 11 条）：
      // 此前只重拉了"未完成项"列表，任务上的成功数/失败数还是重试前的值 ——
      // 于是页面会一边显示"还剩 0 项"、一边挂着旧的"失败若干项"，两边对不上。
      // 后端返回的就是按逐项最终状态重算过的数，直接用，不在这里另算一套。
      setTransferJob((prev) =>
        prev
          ? {
              ...prev,
              status: result.failed ? 'partial' : 'success',
              status_label: result.failed ? '部分失败' : '成功',
              success_count: result.succeeded,
              fail_count: result.failed,
              detail: { ...(prev.detail ?? {}), remaining: result.remaining },
            }
          : prev,
      )
      Toast.success(
        `已重试 ${result.retried} 项，还剩 ${result.remaining} 项未完成`
          + (result.failed ? `（累计失败 ${result.failed} 项）` : ''),
      )
      setTransferResultPage(1)
      await queryClient.invalidateQueries({ queryKey: transferResultQueryKey })
      refresh()
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  const reviewDisputeLink = (customerId: number, handoverId: unknown, takeoverId: unknown) => {
    if (!canViewDisputes) return null
    const selection = typeof handoverId === 'number' && typeof takeoverId === 'number'
      ? { handover_user_id: handoverId, takeover_user_id: takeoverId }
      : undefined
    return <Link to={`/duplicate-cases?customer_id=${customerId}`} style={{ color: 'var(--crm-primary)' }}
      state={{ fromWeComTransfer: true, selection }}>
      查看待裁定记录
    </Link>
  }

  const transferBusy = previewMutation.isPending || transferMutation.isPending || retryMutation.isPending
  const eligibleTransferCount = transferPreview?.sections.reduce((count, section) =>
    count + section.items.filter((item) =>
      !item.blocked_reason && (section.kind !== 'wecom_relation' || readinessQuery.data?.can_sync_external),
    ).length, 0,
  ) ?? 0
  const transferBlockedReason = !canExecuteTransfer
    ? '仅可核对清单，请联系有交接权限的人员执行'
    : readinessQuery.isError
      ? '暂时无法确认交接设置，请重新读取'
      : !readinessQuery.data
        ? '正在读取交接设置'
        : !readinessQuery.data.transfer_enabled
          ? '系统尚未开放执行交接。可先核对清单，需要执行时请联系管理员'
          : !eligibleTransferCount
            ? '本次没有可交接的事项。可返回更换交接人，或先处理清单里的限制'
            : undefined

  const readiness = readinessQuery.data
  const counts = readiness?.counts
  const autoLeads = readiness?.auto_leads
  useEffect(() => {
    if (!counts) return
    void queryClient.invalidateQueries({ queryKey: ['wecom-unbound'] })
    void queryClient.invalidateQueries({ queryKey: ['wecom-company-groups'] })
    void queryClient.invalidateQueries({ queryKey: ['wecom-unmatched-users'] })
    void queryClient.invalidateQueries({ queryKey: ['leads'] })
  }, [counts, queryClient])
  const lastFollowSync = followJobQuery.data?.items[0]
  const syncRunning = lastFollowSync?.status === 'running' || externalJobQuery.data?.items[0]?.status === 'running'
  const busy = syncMutation.isPending || importPreviewMutation.isPending
    || importCustomersMutation.isPending || syncRunning
  const syncWasRunning = useRef(false)
  useEffect(() => {
    if (syncWasRunning.current && !syncRunning) refresh()
    syncWasRunning.current = syncRunning
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [syncRunning])
  const recentSyncs = [
    { kind: 'user', label: '企微成员', query: memberJobQuery },
    { kind: 'external_contact', label: '外部联系人', query: externalJobQuery },
    { kind: 'follow_relation', label: '跟进关系', query: followJobQuery },
  ]
  const openSyncRecords = (kind?: string) => {
    setSelectedSyncJob(null)
    setJobType(kind)
    setJobsPage(1)
    setJobsVisible(true)
  }
  const openImportReview = (reason?: string) => {
    setImportPreview(null)
    setHoldReason(reason)
    setKeyword('')
    setKeywordInput('')
    setPage(1)
    setGroupPage(1)
    if (reason && !COMPANY_REVIEW_REASONS.has(reason)) setReviewMode('contact')
    document.getElementById('wecom-contact-review')?.scrollIntoView({ block: 'start' })
  }
  const nextSync = counts && readiness && (
    !counts.wecom_users && canSyncDirectory && readiness.can_sync_contact ? SYNC_ACTIONS.users
      : !counts.external_contacts && canSyncContacts && readiness.can_sync_external ? SYNC_ACTIONS.external
        : counts.unbound_contacts > 0 && !counts.follow_relations && canSyncContacts && readiness.can_sync_external ? SYNC_ACTIONS.follow
          : undefined
  )
  let guideTitle = '企微好友转线索'
  let guideText = '线索由添加人跟进，补齐企业信息后可在「线索中心」转为客户'
  if (autoLeads || canSync || canPreviewImport) {
    if (readinessQuery.isError) {
      guideText = '同步状态读取失败，请重试'
    } else if (!counts) {
      guideText = '正在检查同步状态…'
    } else if (nextSync === SYNC_ACTIONS.users) {
      guideTitle = '先同步企微成员'
      guideText = '同步企微成员并关联 CRM 账号后，线索按添加人归属'
    } else if (nextSync === SYNC_ACTIONS.external) {
      guideTitle = '同步外部联系人'
      guideText = '同步联系人资料后，请同步跟进关系'
    } else if (nextSync === SYNC_ACTIONS.follow) {
      guideTitle = '补齐跟进关系'
      guideText = `${counts.unbound_contacts.toLocaleString()} 位好友待处理，请同步跟进关系以确认添加人`
    } else if (autoLeads) {
      guideTitle = '自动生成线索'
      guideText = '每分钟检查已同步的好友，匹配到跟进员工后自动生成线索。只需处理下方的异常。'
    } else if (counts.importable_contacts > 0) {
      guideTitle = '预览生成线索'
      guideText = canImport ? '预览显示新增、已有和待核实的线索数量，确认后仅生成线索'
        : canPreviewImport ? '仅可预览，请联系有权限的人员确认生成'
          : '可逐条核对联系人。批量生成线索请联系有权限的同事'
    } else {
      guideText = '自动生成未开启。请先处理下方异常，再预览生成线索。'
    }
  }

  const reviewTotal = reviewMode === 'company'
    ? groupQuery.data?.total ?? 0
    : listQuery.data?.total ?? 0
  const reviewUnit = reviewMode === 'company' ? '组' : '位'
  const reviewLoading = reviewMode === 'company' ? groupQuery.isLoading : listQuery.isLoading
  const reviewIsError = reviewMode === 'company' ? groupQuery.isError : listQuery.isError

  return (
    <div className="page-container">
      <PageHeader
        className="wecom-header"
        title="企业微信"
        subtitle="好友同步后先生成线索，确认合作后再转为客户"
        extra={<>
          <Button type="tertiary" theme="borderless" onClick={() => openSyncRecords()}>同步记录</Button>
          {canSync && <Dropdown trigger="click" position="bottomRight" clickToHide render={
            <Dropdown.Menu>
              {Object.values(SYNC_ACTIONS).filter(action => action.scope === 'contact' ? canSyncDirectory : canSyncContacts).map(action => {
                const available = action.scope === 'contact' ? readiness?.can_sync_contact : readiness?.can_sync_external
                return <Dropdown.Item key={action.label} disabled={busy || available === false}
                  onClick={() => syncMutation.mutate(action.run)}>
                  <div style={{ padding: '4px 0' }}>
                    <div>{action.label}</div>
                    <small style={{ color: 'var(--crm-text-3)' }}>
                      {available === false ? `需要配置企微${action.scope === 'contact' ? '通讯录' : '客户联系'}权限` : action.description}
                    </small>
                  </div>
                </Dropdown.Item>
              })}
            </Dropdown.Menu>
          }>
            <Button theme="borderless" loading={syncMutation.isPending || syncRunning}>更新企微数据 ▾</Button>
          </Dropdown>}
          {canPreviewTransfer && <Button type="tertiary" theme="borderless" onClick={() => setTransferVisible(true)}>离职交接</Button>}
        </>}
      />

      <div className="wecom-sync-status" aria-label="最近同步结果" style={{ display: 'flex', flexWrap: 'wrap', gap: '8px 20px', marginBottom: 12, fontSize: 12, fontWeight: 500 }}>
        {recentSyncs.map(({ kind, label, query }) => {
          const job = query.data?.items[0]
          return <div key={kind} style={{ display: 'flex', alignItems: 'center', flexWrap: 'wrap', gap: 6, fontSize: 12 }}>
            <strong>{label}</strong>
            {query.isError ? <Button size="small" theme="borderless" onClick={() => void query.refetch()}>读取失败，重试</Button>
              : job ? <>
                <span>{formatBeijingTime(job.finished_at ?? job.started_at)}</span>
                <Tag size="small" color={JOB_STATUS_TONE[job.status] ?? 'grey'}>{job.status_label}</Tag>
                {job.status === 'running' && syncProgressText(job) && <span>{syncProgressText(job)}</span>}
                {job.fail_count > 0 && <span>失败 {job.fail_count.toLocaleString()} 项</span>}
                <Button size="small" theme="borderless" aria-label={`查看${label}同步记录`}
                  onClick={() => openSyncRecords(kind)}>查看记录</Button>
              </> : <span>{query.isPending ? '读取中…' : '暂无同步记录'}</span>}
          </div>
        })}
      </div>

      {/* 只保留一条紧凑提示，不再用整块白卡重复一次「同步成员」按钮（右侧菜单里已有）。 */}
      {(readinessQuery.isError || (counts && nextSync) || (counts && (autoLeads || (counts.importable_contacts > 0 && canPreviewImport)))
        || (counts && canSyncContacts && readiness && !readiness.can_sync_external)
        || (counts && canSyncContacts && counts.follow_relations === 0 && isWeComIpDenied(lastFollowSync?.error_message))) && (
        <Banner
          type={readinessQuery.isError ? 'danger' : 'info'}
          closeIcon={null}
          style={{ marginBottom: 12 }}
          description={(
            <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 8 }}>
              <span style={{ flex: '1 1 260px' }}>
                {readinessQuery.isError ? '暂时无法读取同步状态，可以重新检查后再继续'
                  : counts && canSyncContacts && readiness && !readiness.can_sync_external
                    ? '当前无法更新外部联系人和跟进关系，请联系管理员检查企微客户联系配置'
                    : counts && canSyncContacts && counts.follow_relations === 0 && isWeComIpDenied(lastFollowSync?.error_message)
                      ? `上次同步跟进关系失败。${WECOM_IP_DENIED_NOTICE}`
                      : <><strong>{guideTitle}</strong>　{guideText}</>}
              </span>
              {readinessQuery.isError && <Button size="small" onClick={() => void readinessQuery.refetch()}>重新检查</Button>}
              {counts && !autoLeads && counts.importable_contacts > 0 && canPreviewImport
                && <Button size="small" type="primary" theme={nextSync ? 'borderless' : 'solid'}
                  disabled={busy} loading={importPreviewMutation.isPending}
                  onClick={() => importPreviewMutation.mutate()}>预览生成线索</Button>}
              {nextSync && <Button size="small" type="primary" theme="solid" disabled={busy}
                loading={syncMutation.isPending && syncMutation.variables === nextSync.run}
                onClick={() => syncMutation.mutate(nextSync.run)}>{nextSync.label}</Button>}
            </div>
          )}
        />
      )}

      {/* 五项指标按全局 4 列网格排，第五张「未建账号」被挤到第二行左边孤零零一张，
          下面又接着三栏卡片 —— 中间多出一条断掉的半行。
          这页正好五项，直接给五列，一行收完。 */}
      <KpiStrip
        className="kpi-grid kpi-cols-5 wecom-kpi"
        items={[
          {
            label: '企微成员',
            value: readiness?.counts.wecom_users ?? '-',
            hint: '含未建 CRM 账号的成员',
          },
          {
            label: '外部联系人',
            value: readiness?.counts.external_contacts ?? '-',
            hint: '企微侧同步到的总数',
          },
          {
            label: '已生成线索',
            value: counts?.generated_leads ?? '-',
            hint: can('lead:view') ? <Link to="/leads">前往线索中心</Link> : '由跟进员工维护',
          },
          {
            label: autoLeads ? '等待自动生成' : '可生成线索',
            value: counts?.importable_contacts ?? '-',
            hint: autoLeads ? '无需人工确认' : '请预览后生成',
          },
          {
            label: '需要处理',
            value: counts?.unbound_contacts ?? '-',
            hintVariant: 'link',
            hint: <button type="button" className="crm-text-action" onClick={() => setUnmatchedUsersVisible(true)}>
              查看账号匹配清单
            </button>,
          },
        ]}
      />

      {/* 三栏原来写死 300px + 320px，窗口一窄就先把自己撑破（整页横向滚动） */}
      <div className="wecom-review-grid">
        <SectionCard id="wecom-contact-review" className="wecom-review-list">
          <div className="wecom-review-toolbar">
            <div className="wecom-review-heading">
              <div className="crm-help-label">
                异常好友
                <HelpTip forLabel="异常好友" text="只列出缺少有效跟进员工、账号未匹配或姓名有问题的好友。正常好友无需在此确认。" />
              </div>
              {(reviewMode === 'company' ? groupQuery.isSuccess : listQuery.isSuccess) && (
                <span className="wecom-review-total">{reviewTotal.toLocaleString()} {reviewUnit}</span>
              )}
            </div>
            <div className="wecom-review-modes" role="group" aria-label="核对方式" data-mode={reviewMode}>
              {(['company', 'contact'] as const).map((mode) => (
                <button
                  key={mode}
                  type="button"
                  aria-pressed={reviewMode === mode}
                  onPointerEnter={() => warmReviewMode(mode)}
                  onFocus={() => warmReviewMode(mode)}
                  onClick={() => setReviewMode(mode)}
                >
                  {mode === 'company' ? '按公司核对' : '按好友处理'}
                </button>
              ))}
            </div>
            {reviewMode === 'company' && (
              <div className="wecom-review-mode-hint">
                这里只列公司名待核对的好友组；其余待处理好友请切到「按好友处理」
              </div>
            )}
            <Input
              placeholder={reviewMode === 'company' ? '搜索公司名或联系人' : '搜索昵称或企业名'}
              value={keywordInput}
              onChange={(value) => {
                setKeywordInput(value)
                if (!value.trim()) {
                  setKeyword('')
                  setPage(1)
                  setGroupPage(1)
                }
              }}
              onEnterPress={() => {
                setKeyword(keywordInput.trim())
                setPage(1)
                setGroupPage(1)
              }}
              showClear
              style={{ marginBottom: 10 }}
            />
            <Select
              aria-label="待处理原因"
              placeholder="全部异常原因"
              value={reviewMode === 'company' ? groupHoldReason : holdReason}
              showClear
              style={{ marginBottom: 10, width: '100%' }}
              optionList={(reviewMode === 'company'
                ? [...COMPANY_REVIEW_REASONS]
                : [...LEAD_REVIEW_REASONS]
              ).map(reason => ({
                label: reviewMode === 'company' ? importReviewLabel(reason)
                  : `${importReviewLabel(reason)}（${counts?.hold_reasons?.[reason] ?? 0}）`,
                value: reason,
              }))}
              onChange={(value) => {
                setHoldReason(typeof value === 'string' && value ? value : undefined)
                setPage(1)
                setGroupPage(1)
              }}
            />
          </div>
          {reviewLoading ? (
            <div className="wecom-review-loading" role="status">正在加载待处理名单…</div>
          ) : reviewIsError ? (
            <div role="alert">
              异常好友加载失败
              <Button
                size="small"
                theme="borderless"
                loading={reviewMode === 'company' ? groupQuery.isFetching : listQuery.isFetching}
                onClick={() => void (reviewMode === 'company' ? groupQuery.refetch() : listQuery.refetch())}
              >
                重试
              </Button>
            </div>
          ) : reviewMode === 'company' ? (
            groups.length === 0 ? (
              <Empty description={groupHoldReason || keyword ? '没有符合条件的公司组' : '没有需要按公司确认的企业组'}>
                {(groupHoldReason || keyword) && (
                  <Button type="tertiary" theme="borderless" onClick={() => {
                    setHoldReason(undefined)
                    setKeywordInput('')
                    setKeyword('')
                    setPage(1)
                    setGroupPage(1)
                  }}>清除筛选</Button>
                )}
              </Empty>
            ) : (
              <div className="wecom-review-rows" key={reviewMode}>
                {groups.map((group) => (
                  <div
                    key={group.key}
                    onClick={() => setActiveGroupKey(group.key)}
                    style={{
                      padding: '9px 10px',
                      borderRadius: 'var(--crm-radius-sm)',
                      cursor: 'pointer',
                      background: group.key === activeGroup?.key ? 'var(--crm-surface-low, #f6f7f8)' : 'transparent',
                      border: `1px solid ${group.key === activeGroup?.key ? 'var(--crm-primary)' : 'transparent'}`,
                    }}
                  >
                    <div style={{ display: 'flex', alignItems: 'flex-start', gap: 8 }}>
                      <span style={{ flex: 1, minWidth: 0, fontSize: 13, fontWeight: 600, lineHeight: 1.4, whiteSpace: 'normal', wordBreak: 'break-word' }}>
                        {group.label}
                      </span>
                      <Tag size="small" color="grey">{group.contact_count} 人</Tag>
                    </div>
                    <div
                      title={`跟进人：${group.follower_names.join('、') || '无'}`}
                      style={{ marginTop: 2, fontSize: 12, fontWeight: 500, color: 'var(--crm-text-3)', whiteSpace: 'normal', wordBreak: 'break-word', lineHeight: 1.4 }}
                    >
                      {group.contact_count} 位好友 · 跟进人：{group.follower_names.join('、') || '无'}
                    </div>
                    <div
                      title={companyGroupReviewLabel(group)}
                      style={{ display: 'flex', gap: 6, alignItems: 'flex-start', marginTop: 3 }}
                    >
                      <span
                        aria-hidden
                        style={{ width: 5, height: 5, borderRadius: '50%', background: '#D9A441', marginTop: 5, flex: '0 0 5px' }}
                      />
                      <span style={{ fontSize: 12, fontWeight: 500, color: 'var(--crm-text-3)', whiteSpace: 'normal', wordBreak: 'break-word', lineHeight: 1.4 }}>
                        {companyGroupReviewLabel(group)}
                      </span>
                    </div>
                  </div>
                ))}
              </div>
            )
          ) : rows.length === 0 ? (
            <Empty description={holdReason || keyword ? '没有符合条件的联系人' : '没有需要处理的好友'}>
              {(holdReason || keyword) && (
                <Button type="tertiary" theme="borderless" onClick={() => {
                  setHoldReason(undefined)
                  setKeywordInput('')
                  setKeyword('')
                  setPage(1)
                  setGroupPage(1)
                }}>清除筛选</Button>
              )}
            </Empty>
          ) : (
            // 列表自己滚，不把整页往下拉：这一栏原来有多少人就有多长，
            // 一页 20 条会把三栏卡片撑到视口外面，中右两栏跟着变成一整块空白。
            <div className="wecom-review-rows" key={reviewMode}>
              {rows.map((row) => (
                <div
                  key={row.id}
                  onClick={() => setActiveId(row.id)}
                  style={{
                    padding: '8px 10px',
                    borderRadius: 'var(--crm-radius-sm)',
                    cursor: 'pointer',
                    background: row.id === active?.id ? 'var(--crm-surface-low, #f6f7f8)' : 'transparent',
                    border: `1px solid ${row.id === active?.id ? 'var(--crm-primary)' : 'transparent'}`,
                  }}
                >
                  <div style={{ fontSize: 13, fontWeight: 600, lineHeight: 1.4, whiteSpace: 'normal', wordBreak: 'break-word' }}>
                    {row.name ?? '未命名'}
                  </div>
                  <div
                    title={`${row.corp_full_name || row.corp_name || '个人微信'} · 跟进人：${followerSummary(row.followers)}`}
                    style={{
                      fontSize: 12,
                      fontWeight: 500,
                      color: 'var(--crm-text-3)',
                      lineHeight: 1.4,
                      whiteSpace: 'normal',
                      wordBreak: 'break-word',
                    }}
                  >
                    {row.corp_full_name || row.corp_name || '个人微信'} · 跟进人：{followerSummary(row.followers)}
                  </div>
                  {row.my_remark && (
                    <div style={{ fontSize: 12, fontWeight: 500, color: 'var(--crm-primary)', lineHeight: 1.5, marginTop: 2, wordBreak: 'break-word' }}>
                      我的备注：{row.my_remark}
                    </div>
                  )}
                  {Boolean(row.shared_remarks?.length) && (
                    <div style={{ fontSize: 12, fontWeight: 500, color: 'var(--crm-text-3)', lineHeight: 1.5, marginTop: 2, wordBreak: 'break-word' }}>
                      {row.shared_remarks!.map((item) => `${item.owner_name || '同事'} 共享：${item.remark}`).join('；')}
                    </div>
                  )}
                  {row.import_hold_reason && (
                    <div
                      title={holdReasonSummary(row)}
                      style={{ display: 'flex', gap: 6, alignItems: 'flex-start', marginTop: 3 }}
                    >
                      <span
                        aria-hidden
                        style={{ width: 5, height: 5, borderRadius: '50%', background: '#D9A441', marginTop: 5, flex: '0 0 5px' }}
                      />
                      <span
                        style={{
                          fontSize: 12,
                          fontWeight: 500,
                          color: 'var(--crm-text-3)',
                          lineHeight: 1.4,
                          whiteSpace: 'normal',
                          wordBreak: 'break-word',
                        }}
                      >
                        {holdReasonSummary(row)}
                      </span>
                    </div>
                  )}
                </div>
              ))}
            </div>
          )}
          {((reviewMode === 'company' ? groupPage : page) > 1 || reviewTotal > 20) && <div style={{ marginTop: 10, textAlign: 'right', flexShrink: 0 }}>
            {/* 列表底下翻页的两个小按钮也带描边，像两个胶囊并排（2026-11-20）→ 文字按钮 */}
            <Button
              size="small"
              type="tertiary"
              theme="borderless"
              disabled={(reviewMode === 'company' ? groupPage : page) <= 1}
              onClick={() => reviewMode === 'company'
                ? setGroupPage((current) => Math.max(1, current - 1))
                : setPage((current) => Math.max(1, current - 1))}
            >
              上一页
            </Button>
            <Button
              size="small"
              type="tertiary"
              theme="borderless"
              style={{ marginLeft: 6 }}
              disabled={reviewMode === 'company'
                ? !groupQuery.isSuccess || groupPage * 20 >= reviewTotal
                : !listQuery.isSuccess || page * 20 >= reviewTotal}
              onClick={() => reviewMode === 'company'
                ? setGroupPage((current) => current + 1)
                : setPage((current) => current + 1)}
            >
              下一页
            </Button>
          </div>}
        </SectionCard>

        <SectionCard className="wecom-review-detail">
          <div className="wecom-review-detail-body" ref={detailScrollRef}>
          {reviewLoading ? (
            <div className="wecom-review-loading">正在加载核对详情…</div>
          ) : reviewMode === 'company' ? (
            activeGroup ? (
              <CompanyGroupPanel
                group={activeGroup}
                onSplit={splitActiveGroup}
              />
            ) : (
              <Empty description="请先在左侧选择一个公司组" />
            )
          ) : !active ? (
            <Empty description="当前没有选中的异常好友" />
          ) : (
            <>
              <div style={{ display: 'flex', alignItems: 'center', gap: 12, marginBottom: 14 }}>
                <div
                  style={{
                    width: 44,
                    height: 44,
                    borderRadius: '50%',
                    background: 'var(--crm-surface-low)',
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'center',
                    overflow: 'hidden',
                    flex: '0 0 44px',
                  }}
                >
                  {active.avatar ? (
                    <img src={active.avatar} alt="" style={{ width: '100%', height: '100%' }} />
                  ) : (
                    (active.name ?? '?').slice(0, 1)
                  )}
                </div>
                <div>
                  <div style={{ fontSize: 16, fontWeight: 600 }}>{active.name ?? '未命名'}</div>
                  <div style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
                    {active.corp_full_name || active.corp_name || '个人微信'}
                    {active.corp_full_name && active.corp_name && active.corp_name !== active.corp_full_name
                      ? <div>简称 {active.corp_name}</div>
                      : !active.corp_full_name && active.corp_name && active.corp_name.trim() !== '未命名企业' && (
                        <div>企微只提供了简称</div>
                      )}
                  </div>
                </div>
              </div>

              <div style={{ display: 'grid', gap: 8, fontSize: 13 }}>
                <div style={{ display: 'flex', gap: 8 }}>
                  <span style={{ color: 'var(--crm-text-3)', minWidth: 84 }}>企业微信来源</span>
                  <span>{active.type === '2' ? '企业微信用户' : '微信用户'}</span>
                </div>
                <div style={{ display: 'flex', gap: 8 }}>
                  <span style={{ color: 'var(--crm-text-3)', minWidth: 84 }}>同步时间</span>
                  <span>
                    {active.last_sync_at
                      ? formatBeijingTime(active.last_sync_at)
                      : '-'}
                  </span>
                </div>
              </div>

              <div style={{ paddingTop: 14 }}>
                {active.import_hold_reason && (
                  <ReviewHoldNotice title={importReviewLabel(active.import_hold_reason, active.import_hold_peers)} style={{ marginBottom: 12 }}>
                    {IMPORT_REVIEW_GUIDANCE[active.import_hold_reason] ?? '请先核对企微资料'}
                    <div>{autoLeads ? '问题解决后自动生成线索，无需再确认。' : '问题解决后可预览生成线索。'}</div>
                  </ReviewHoldNotice>
                )}
                {!!active.import_hold_peers?.length && <ReviewPeers peers={active.import_hold_peers} />}
                <div style={{ fontWeight: 600, fontSize: 13, marginBottom: 8 }}>跟进员工</div>
                {active.followers.length === 0 ? (
                  <div style={{ color: 'var(--crm-text-3)', fontSize: 13 }}>
                    暂无有效的企微跟进员工
                  </div>
                ) : (
                  <div style={{ display: 'grid', gap: 6 }}>
                    {active.followers.map((follower) => (
                      <div
                        key={follower.wecom_userid}
                        style={{ display: 'flex', gap: 8, fontSize: 13, alignItems: 'center' }}
                      >
                        <Tag size="small" color={follower.status === 'active' ? 'blue' : 'grey'}>
                          {follower.status === 'active' ? '企微已添加' : '关系已失效'}
                        </Tag>
                        <span>{follower.name || '姓名待同步'}</span>
                        <span style={{ color: 'var(--crm-text-3)', fontSize: 12 }}>
                          {follower.crm_user_id ? `CRM：${follower.crm_user_name ?? '已绑定'}` : '未匹配 CRM'}
                        </span>
                        <span style={{ color: 'var(--crm-text-3)', marginLeft: 'auto' }}>
                          {follower.add_time
                            ? formatBeijingDate(follower.add_time)
                            : '-'}
                          {follower.add_way ? ` · ${follower.add_way}` : ''}
                        </span>
                      </div>
                    ))}
                  </div>
                )}
              {active.import_hold_reason && (
                <div className="wecom-exception-actions">
                  {active.import_hold_reason === '添加人没有对应的 CRM 账号' && (
                    <Button theme="outline" onClick={() => setUnmatchedUsersVisible(true)}>查看账号匹配清单</Button>
                  )}
                  {active.import_hold_reason === '联系人姓名为空或超长' && canSyncContacts && readiness?.can_sync_external && (
                    <Button theme="outline" disabled={busy} onClick={() => syncMutation.mutate(SYNC_ACTIONS.external.run)}>同步外部联系人</Button>
                  )}
                  {active.import_hold_reason === '添加人没有对应的 CRM 账号'
                    ? canSyncDirectory && readiness?.can_sync_contact && (
                      <Button theme="solid" disabled={busy} onClick={() => syncMutation.mutate(SYNC_ACTIONS.users.run)}>同步成员</Button>
                    ) : active.import_hold_reason !== '联系人姓名为空或超长' && canSyncContacts && readiness?.can_sync_external && (
                      <Button theme="solid" disabled={busy} onClick={() => syncMutation.mutate(SYNC_ACTIONS.follow.run)}>同步跟进关系</Button>
                    )}
                  {canManage && (
                    <Popconfirm key={active.id} title={`将「${active.name || '未命名联系人'}」移出待处理？`}
                      content="移出后这位好友将不再自动生成线索，企微联系人资料仍保留。"
                      disabled={ignoreMutation.isPending} onConfirm={() => ignoreMutation.mutate(active)}>
                      <Button theme="borderless" loading={ignoreMutation.isPending}>移出待处理</Button>
                    </Popconfirm>
                  )}
                </div>
              )}
              </div>
            </>
          )}
          </div>
        </SectionCard>
      </div>

      <Modal
        title={selectedSyncJob ? '同步结果' : jobType ? `${recentSyncs.find(sync => sync.kind === jobType)?.label ?? ''}同步记录` : '同步记录'}
        width={900}
        centered
        style={{ maxWidth: 'calc(100vw - 32px)' }}
        className="workflow-scroll-modal"
        visible={jobsVisible}
        onCancel={() => { setSelectedSyncJob(null); setJobsVisible(false) }}
        footer={null}
      >
        {selectedSyncJob ? (
          <div style={{ display: 'grid', gap: 14 }}>
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: 8 }}>
              <strong>{selectedSyncJob.job_type_label}</strong>
              <Button size="small" theme="borderless" onClick={() => setSelectedSyncJob(null)}>返回同步记录</Button>
            </div>
            <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: '6px 16px', color: 'var(--crm-text-2)' }}>
              <Tag size="small" color={JOB_STATUS_TONE[selectedSyncJob.status] ?? 'grey'}>{selectedSyncJob.status_label}</Tag>
              <span>{formatBeijingTime(selectedSyncJob.started_at)}</span>
              <span>成功 {selectedSyncJob.success_count.toLocaleString()} 项</span>
              <span>失败 {selectedSyncJob.fail_count.toLocaleString()} 项</span>
              {selectedSyncJob.status === 'running' && syncProgressText(selectedSyncJob) && (
                <span>{syncProgressText(selectedSyncJob)}</span>
              )}
            </div>
            {syncJobNotes(selectedSyncJob).map(note => <p key={note} style={{ margin: 0 }}>{note}</p>)}
            {isWeComIpDenied(selectedSyncJob.error_message) && (
              <p style={{ margin: 0 }}>{WECOM_IP_DENIED_NOTICE}</p>
            )}
            {selectedSyncJob.error_message ? (
              <section aria-labelledby="wecom-sync-message-title">
                <h3 id="wecom-sync-message-title" style={{ margin: '0 0 8px', fontSize: 14 }}>返回信息</h3>
                <div tabIndex={0} role="region" aria-labelledby="wecom-sync-message-title"
                  style={{
                    background: 'var(--crm-surface-low)', padding: '12px 16px', borderRadius: 'var(--crm-radius-sm)',
                    lineHeight: 1.65, color: 'var(--crm-text-2)', whiteSpace: 'pre-wrap',
                    overflowWrap: 'anywhere', maxHeight: 'min(380px, 48dvh)', overflow: 'auto',
                  }}>
                  {selectedSyncJob.error_message.replace(/；|;[ \t]+/g, '；\n')}
                </div>
              </section>
            ) : !syncJobNotes(selectedSyncJob).length && (
              <p style={{ margin: 0 }}>这次同步没有记录具体失败原因</p>
            )}
          </div>
        ) : <>
          {jobType && (
            <div style={{ display: 'flex', justifyContent: 'flex-end', marginBottom: 8 }}>
              <Button size="small" theme="borderless" onClick={() => openSyncRecords()}>查看全部</Button>
            </div>
          )}
          <Table<WeComSyncJob>
            columns={[
              {
                title: '类型', dataIndex: 'job_type_label', width: 145,
                render: (label: string, job: WeComSyncJob) => (
                  <div>
                    <div>{label}</div>
                    {canExecuteTransfer && job.job_type === 'transfer' && (
                      <Button size="small" theme="borderless" type="primary" onClick={() => {
                        setJobsVisible(false)
                        setTransferJob(job)
                        setTransferResultPage(1)
                        setTransferStage('result')
                        setTransferVisible(true)
                      }}>查看交接结果</Button>
                    )}
                  </div>
                ),
              },
              {
                title: '状态',
                dataIndex: 'status',
                width: 130,
                render: (value: string, record: WeComSyncJob) => {
                  const progress = syncProgressText(record)
                  return (
                    <div>
                      <Tag color={JOB_STATUS_TONE[value] ?? 'grey'} size="small">
                        {record.status_label}
                      </Tag>
                      {progress && (
                        <div style={{ marginTop: 4, fontSize: 12, fontWeight: 500, color: 'var(--crm-text-3)' }}>
                          {progress}
                        </div>
                      )}
                    </div>
                  )
                },
              },
              { title: '成功', dataIndex: 'success_count', width: 80 },
              { title: '失败', dataIndex: 'fail_count', width: 80 },
              {
                title: '开始时间',
                dataIndex: 'started_at',
                width: 180,
                render: (value: string) => formatBeijingTime(value),
              },
              {
                title: '操作',
                dataIndex: 'error_message',
                width: 140,
                render: (value: string | null, record: WeComSyncJob) => {
                  const failed = record.fail_count > 0 || ['failed', 'partial'].includes(record.status)
                  return failed || value || syncJobNotes(record).length ? (
                    <Button size="small" theme="borderless" onClick={() => setSelectedSyncJob(record)}>
                      {failed ? '查看失败原因' : '查看说明'}
                    </Button>
                  ) : '—'
                },
              },
            ]}
            tableLayout="fixed"
            scroll={{ x: "max(720px, 100%)" }}
            dataSource={jobsQuery.data?.items ?? []}
            rowKey="id"
            size="small"
            pagination={false}
            loading={jobsQuery.isLoading}
            empty={jobsQuery.isError ? '暂时无法读取同步任务' : '暂无同步记录'}
          />
          {jobsQuery.isError && <Button size="small" onClick={() => void jobsQuery.refetch()}>重新读取同步任务</Button>}
          {(jobsQuery.data?.total ?? 0) > 10 && (
            <div className="wecom-transfer-pagination">
              <Button size="small" disabled={jobsPage === 1} onClick={() => setJobsPage(jobsPage - 1)}>上一页同步任务</Button>
              <span>第 {jobsPage} 页</span>
              <Button size="small" disabled={jobsPage * 10 >= jobsQuery.data!.total} onClick={() => setJobsPage(jobsPage + 1)}>下一页同步任务</Button>
            </div>
          )}
        </>}
      </Modal>

      <Modal
        width={720}
        title="账号匹配清单"
        centered
        style={{ maxWidth: 'calc(100vw - 32px)' }}
        className="workflow-scroll-modal"
        visible={unmatchedUsersVisible}
        onCancel={() => setUnmatchedUsersVisible(false)}
        footer={null}
      >
        {unmatchedUsersQuery.isLoading ? (
          <p style={{ margin: 0 }}>读取中…</p>
        ) : unmatchedUsersQuery.isError ? (
          <div style={{ display: 'flex', alignItems: 'center', gap: 12 }}>
            <span>暂时无法读取未匹配账号影响，请稍后重试</span>
            <Button size="small" onClick={() => void unmatchedUsersQuery.refetch()}>重试</Button>
          </div>
        ) : unmatchedUsersQuery.data && (
          <div style={{ display: 'grid', gap: 14 }}>
            <p style={{ margin: 0, lineHeight: 1.7 }}>
              <b>{unmatchedUsersQuery.data.blocking_users.toLocaleString()}</b> 位员工未能匹配有效账号，影响{' '}
              <b>{unmatchedUsersQuery.data.blocked_contacts.toLocaleString()}</b> 位好友。请优先核对需要跟进客户的员工，同一好友可能由多人添加。
            </p>
            <Table<WeComUnmatchedUserImpact>
              columns={[
                {
                  title: '企微成员',
                  dataIndex: 'name',
                  render: (name: string | null | undefined, record: WeComUnmatchedUserImpact) => (
                    <div>
                      <div style={{ fontWeight: 600 }}>{name || '未命名成员'}</div>
                      <div style={{ marginTop: 2, fontSize: 12, fontWeight: 500, color: 'var(--crm-text-3)' }}>
                        {record.crm_status_label}
                      </div>
                    </div>
                  ),
                },
                {
                  title: '受影响的好友',
                  dataIndex: 'pending_contacts',
                  width: 180,
                  align: 'right',
                  render: (value: number) => `${value.toLocaleString()} 位`,
                },
              ]}
              tableLayout="fixed"
              dataSource={unmatchedUsersQuery.data.items}
              rowKey="wecom_userid"
              size="small"
              pagination={false}
              scroll={{ y: 360 }}
              empty="当前没有因账号未匹配而无法生成线索的好友"
            />
            <p style={{ margin: 0, fontSize: 12, fontWeight: 500, color: 'var(--crm-text-3)', lineHeight: 1.6 }}>
              同一好友可能由多位成员跟进，按跟进关系合计{' '}
              {unmatchedUsersQuery.data.blocked_relations.toLocaleString()} 条；
              处理时以去重后的 {unmatchedUsersQuery.data.blocked_contacts.toLocaleString()} 位好友为准
            </p>
          </div>
        )}
      </Modal>

      <Modal
        title="预览生成线索"
        width={620}
        className="wecom-import-modal"
        visible={Boolean(importPreview)}
        onCancel={() => { if (!importCustomersMutation.isPending) setImportPreview(null) }}
        footer={
          <div className="workflow-modal-actions">
            <Button theme="borderless" disabled={importCustomersMutation.isPending} onClick={() => setImportPreview(null)}>关闭预览</Button>
            {canImport && (
              <GuardedButton
                type="primary"
                theme="solid"
                action="确认生成线索"
                disabled={Boolean(importBlocked)}
                blockedReasons={importBlocked ? [importBlocked] : []}
                loading={importCustomersMutation.isPending}
                onClick={() => { if (importPreview && !importBlocked) importCustomersMutation.mutate(importPreview.digest) }}
              >
                确认生成线索
              </GuardedButton>
            )}
          </div>
        }
      >
        {importPreview && (
          <div className="receivable-picker">
            {staleImportPreview ? (
              <Banner type="warning" fullMode={false} closeIcon={null} title="预览已过期"
                description="企微联系人或跟进人已变化。请刷新预览，重新核对后再确认">
                <Button size="small" theme="outline" loading={importPreviewMutation.isPending}
                  onClick={() => importPreviewMutation.mutate()}>重新预览</Button>
              </Banner>
            ) : importCustomersMutation.error && (
              <Banner type="danger" fullMode={false} closeIcon={null} title="生成线索未完成" description={importCustomersMutation.error.message} />
            )}
            {importPreviewMutation.error && (
              <Banner type="danger" fullMode={false} closeIcon={null} description={importPreviewMutation.error.message} />
            )}
            <div className="wecom-import-summary">
              <div><span>将生成线索</span><strong>{importPreview.import_leads.toLocaleString()} 条</strong></div>
              <div><span>已有线索、本次跳过</span><strong>{importPreview.existing_leads.toLocaleString()} 条</strong></div>
              <div><span>待人工处理</span><strong>{importPreview.held_contacts.toLocaleString()} 位</strong></div>
            </div>
            {importPreview.import_leads > 0 && (
              <p className="receivable-picker-guide">
                每条线索的归属人取「最早添加这位好友、且已开通 CRM 账号」的同事；
                其中 {importPreview.with_company_hint.toLocaleString()} 位联系人的企微公司名称将作为线索的「建议公司」
                本次只写线索中心，不会在客户中心建任何客户
              </p>
            )}
            {!canImport && <p className="receivable-picker-guide">需要有生成线索和线索创建权限的同事确认生成</p>}
            {importPreview.held_contacts > 0 && (
              <>
                <strong>待人工处理的原因</strong>
                <dl className="wecom-import-reasons">
                  {Object.entries(importPreview.held_reasons).sort(([, a], [, b]) => b - a).map(([reason, count]) => (
                    <div key={reason}>
                      <dt>
                        <Button size="small" type="primary" theme="borderless" style={{ paddingLeft: 0 }}
                          disabled={importCustomersMutation.isPending} onClick={() => openImportReview(reason)}>
                          {importReviewLabel(reason)}
                        </Button>
                        <strong>{count.toLocaleString()} 位</strong>
                      </dt>
                      <dd>{IMPORT_REVIEW_GUIDANCE[reason] ?? '请逐条核对企微资料，再重新预览'}</dd>
                    </div>
                  ))}
                </dl>
                <Button size="small" theme="borderless" style={{ justifySelf: 'start' }} disabled={importCustomersMutation.isPending} onClick={() => openImportReview()}>打开全部待处理联系人</Button>
              </>
            )}
          </div>
        )}
      </Modal>

      <Modal
        title={transferStage === 'result' ? '离职交接结果' : '离职交接'}
        className="workflow-scroll-modal"
        visible={transferVisible && canPreviewTransfer}
        onCancel={() => { if (!transferBusy) resetTransfer() }}
        footer={
          transferStage === 'form' ? (
            <>
              <Button type="tertiary" disabled={transferBusy} onClick={resetTransfer}>取消</Button>
              <Button type="primary"
                theme="outline"
                loading={previewMutation.isPending}
                disabled={!selectedHandover || !takeoverPeople.some(
                  (person) => person.id === transferForm.takeover_user_id,
                )}
                onClick={() => previewMutation.mutate()}
              >
                查看交接清单
              </Button>
            </>
          ) : transferStage === 'preview' ? (
            <>
              <Button theme="borderless" disabled={transferBusy} onClick={() => setTransferStage('form')}>返回修改</Button>
              {canExecuteTransfer && <GuardedButton type="primary"
                theme="outline"
                loading={transferMutation.isPending}
                disabled={Boolean(transferBlockedReason)}
                blockedReasons={transferBlockedReason ? [transferBlockedReason] : []}
                onClick={() => transferMutation.mutate()}
              >
                执行交接
              </GuardedButton>}
            </>
          ) : (
            <>
              <Button type="tertiary" disabled={transferBusy} onClick={resetTransfer}>关闭</Button>
              {canExecuteTransfer && readiness?.transfer_enabled && transferPendingQuery.isSuccess && transferOpenTotal > 0 && (
                <Button type="primary"
                  theme="outline"
                  loading={retryMutation.isPending}
                  onClick={() => retryMutation.mutate()}
                >
                  重试未完成的 {transferOpenTotal} 项
                </Button>
              )}
            </>
          )
        }
        width="min(680px, calc(100vw - 24px))"
      >
        {transferStage === 'form' && (
          <div style={{ display: 'grid', gap: 12 }}>
            {usersQuery.isSuccess && transferForm.handover_user_id && !selectedHandover && (
              <div>原交接人已不在可选人员范围内，请重新选择</div>
            )}
            {usersQuery.isError && <div role="alert">无法读取交接人员<Button size="small" theme="borderless" onClick={() => void usersQuery.refetch()}>重试</Button></div>}
            {usersQuery.isSuccess && !usersQuery.data.length && <div>当前没有可选人员。跨部门交接请联系管理员</div>}
            <div>
              <FormLabel required>交接人（离职）</FormLabel>
              <Select
                value={transferForm.handover_user_id}
                placeholder="选择要交出工作的同事"
                disabled={transferBusy}
                onChange={(value) => {
                  setTransferAssignees({})
                  setTransferForm({
                    handover_user_id: value as number,
                    takeover_user_id: transferForm.takeover_user_id === value
                      ? undefined : transferForm.takeover_user_id,
                  })
                }}
                optionList={transferPeople.map((user) => ({
                  value: user.id,
                  label: `${user.name}（${user.username}）${user.status === 'active' ? '' : ' · 已停用'}`,
                }))}
                filter={optionMatcher}
                style={{ width: '100%' }}
              />
            </div>
            <div>
              <FormLabel required>接管人</FormLabel>
              <Select
                value={transferForm.takeover_user_id}
                placeholder="选择接手工作的在职同事"
                disabled={!transferForm.handover_user_id || transferBusy}
                onChange={(value) =>
                  setTransferForm({ ...transferForm, takeover_user_id: value as number })
                }
                optionList={takeoverPeople.map((user) => ({
                  value: user.id,
                  label: `${user.name}（${user.username}）`,
                }))}
                filter={optionMatcher}
                style={{ width: '100%' }}
              />
            </div>
            {transferForm.handover_user_id && !takeoverPeople.length && (
              <div>当前没有可接手的在职同事。请联系管理员核对人员</div>
            )}
            <div className="wecom-transfer-note">
              请选择交接双方并核对交接清单
              <br />
              会保留：创建人、历史跟进、历史报价、审批与审计日志、签单业绩归属；
              客户名下其他在职同事的待办也不动

            </div>
          </div>
        )}

        {transferStage === 'preview' && transferPreview && (
          <div style={{ display: 'grid', gap: 10 }}>
            <div className="wecom-transfer-note">
              {readinessQuery.data && <div><b>交接范围</b> · {transferMode}</div>}
              {!canExecuteTransfer && transferBlockedReason && <div>{transferBlockedReason}</div>}
              {readinessQuery.isError && <Button size="small" onClick={() => void readinessQuery.refetch()}>重新读取设置</Button>}
            </div>
            <div style={{ fontSize: 13.5 }}>
              「{transferPreview.handover.name}」名下共 <b>{transferPreview.total}</b> 项，
              本次可交接 <b>{eligibleTransferCount}</b> 项。接管人为「{transferPreview.takeover.name}」
            </div>
            {transferPreview.sample_count > 0 && (
              <Banner
                type="info"
                closeIcon={null}
                description={
                  <span>
                    含 <b>{transferPreview.sample_count}</b> 张在途打样单。
                    交过去之后接手人才看得到、能继续跟；原跟进人将从客户跟进人里移除
                  </span>
                }
              />
            )}
              {/* 清单可能不完整时的提示（例如离职人没绑企微 → 企微客户关系列不出来）。
                  与「本次冻结」（blocked_reason）语义不同：那些是**确定不交接**，
                  这些是"你得先处理某事，否则这次会漏"（2026-10-14 审查新增）。 */}
              {readinessQuery.data?.can_sync_external && (transferPreview.warnings || []).map((text) => (
                <Banner key={text} type="warning" closeIcon={null} description={text} />
              ))}
            <div style={{ maxHeight: 320, overflow: 'auto', display: 'grid', gap: 8 }}>
              {transferPreview.sections.map((section) => (
                <div
                  key={section.kind}
                  style={{
                    border: '1px solid var(--crm-border)',
                    borderRadius: 6,
                    padding: '8px 10px',
                  }}
                >
                  <div style={{ fontWeight: 600, fontSize: 13 }}>
                    {section.label}（{section.items.length}）
                  </div>
                  <div style={{ fontSize: 12.5, color: 'var(--crm-text-2)', marginTop: 4 }}>
                    {section.items.map((item) => {
                      const key = `${item.kind}:${item.business_id}`
                      return (
                        <div
                          key={key}
                          className="wecom-transfer-row"
                        >
                          <span style={{ flex: 1 }}>
                            · {item.label}
                            {item.blocked_reason ? (
                              <Tag color="orange" size="small" style={{ marginLeft: 6 }}>
                                本次冻结
                              </Tag>
                            ) : item.kind === 'wecom_relation' && !readinessQuery.data?.can_sync_external ? (
                              <Tag color="grey" size="small" style={{ marginLeft: 6 }}>本次不转企微</Tag>
                            ) : null}
                          </span>
                          {item.kind === 'customer' && item.blocked_reason && !transferBusy &&
                            reviewDisputeLink(item.business_id, transferPreview.handover.id, transferPreview.takeover.id)}
                          {/* 逐项调整接手人：不选就是跟统一接管人 */}
                          {canExecuteTransfer && !item.blocked_reason &&
                            (item.kind !== 'wecom_relation' || readinessQuery.data?.can_sync_external) && (
                            <Select
                              size="small"
                              value={transferAssignees[key]}
                              aria-label={`${item.label}的接手人`}
                              placeholder={`由 ${transferPreview.takeover.name} 接手`}
                              showClear
                              filter={optionMatcher}
                              onChange={(value) =>
                                setTransferAssignees((prev) => {
                                  const next = { ...prev }
                                  if (value === undefined || value === null) delete next[key]
                                  else next[key] = value as number
                                  return next
                                })
                              }
                              optionList={takeoverPeople.map((user) => ({ value: user.id, label: user.name }))}
                              style={{ width: 168 }}
                            />
                          )}
                        </div>
                      )
                    })}
                  </div>
                </div>
              ))}
            </div>
            {transferPreview.blocked.length > 0 && (
              <Banner
                type="warning"
                closeIcon={null}
                description={
                  <span>
                    有 {transferPreview.blocked.length} 个客户处于<b>撞单争议</b>中：
                    这些客户的归属和企微关系暂不转交。裁定后重新查看交接清单
                  </span>
                }
              />
            )}
            <div style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
              {canExecuteTransfer && eligibleTransferCount > 0 && '需要单独指定接手人的事项，可在对应行选择同事'}
            </div>
          </div>
        )}

        {transferStage === 'result' && transferJob && (
          <div className="wecom-transfer-results">
            <div className="wecom-transfer-note">
              {typeof transferJob.detail?.handover === 'string' && typeof transferJob.detail?.takeover === 'string' && (
                <div><strong>{transferJob.detail.handover} → {transferJob.detail.takeover}</strong></div>
              )}
              <div className="wecom-transfer-result-status">
                <span>任务 #{transferJob.id} · 成功 {transferJob.success_count} 项 · 失败 {transferJob.fail_count} 项</span>
                <Tag size="small" color={JOB_STATUS_TONE[transferJob.status] ?? 'grey'}>{transferJob.status_label}</Tag>
              </div>
              {transferPendingQuery.isSuccess && (
                <div>
                  {transferOpenTotal ? `还有 ${transferOpenTotal} 项可以重试` : '没有需要重试的项'}
                  {transferOpenTotal > 0 && !readiness?.transfer_enabled && ' 暂时无法重试，请联系管理员核对交接设置'}
                </div>
              )}
            </div>
            <div className="wecom-transfer-result-status">
              <span>查看</span>
              <Select
                aria-label="筛选交接事项"
                size="small"
                value={transferResultFilter}
                onChange={(value) => {
                  setTransferResultFilter(value as typeof transferResultFilter)
                  setTransferResultPage(1)
                }}
                optionList={[
                  { value: 'all', label: '全部事项' },
                  { value: 'pending', label: '可重试' },
                  { value: 'frozen', label: '已冻结' },
                ]}
              />
            </div>
            {(transferItemsQuery.isError || transferPendingQuery.isError) ? (
              <Banner type="warning" closeIcon={null} description={
                <div>暂时无法读取逐项结果<Button size="small" onClick={() => {
                  void queryClient.invalidateQueries({ queryKey: transferResultQueryKey })
                }}>重新读取结果</Button></div>
              } />
            ) : transferItemsQuery.isPending || transferPendingQuery.isPending ? (
              <div role="status">正在读取交接结果…</div>
            ) : transferItemTotal === 0 ? (
              <Empty description={transferResultFilter === 'all' ? '这次交接没有逐项记录' : '没有符合筛选的事项'} />
            ) : (
              <>
                <ul className="wecom-transfer-result-list">
                  {transferItemsQuery.data.items.map((item) => (
                    <TransferResultItem key={item.id} item={item} reviewLink={
                      item.crm_status === 'frozen' && item.kind === 'customer' && item.business_id && !transferBusy
                        ? reviewDisputeLink(item.business_id, transferJob.detail?.handover_id, transferJob.detail?.takeover_id)
                        : undefined
                    } />
                  ))}
                </ul>
                {transferItemTotal > TRANSFER_RESULT_PAGE_SIZE && (
                  <div className="wecom-transfer-pagination">
                    <Button size="small" disabled={transferResultPage === 1} onClick={() => setTransferResultPage(transferResultPage - 1)}>上一页</Button>
                    <span>第 {transferResultPage} 页 / 共 {Math.ceil(transferItemTotal / TRANSFER_RESULT_PAGE_SIZE)} 页</span>
                    <Button size="small" disabled={transferResultPage * TRANSFER_RESULT_PAGE_SIZE >= transferItemTotal} onClick={() => setTransferResultPage(transferResultPage + 1)}>下一页</Button>
                  </div>
                )}
              </>
            )}
          </div>
        )}
      </Modal>
    </div>
  )
}
