import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { IconRefresh } from '@douyinfe/semi-icons'
import { Button, Tag, Toast } from '@douyinfe/semi-ui'

import SurveyLinkPanel from '../satisfaction/SurveyLinkPanel'
import { surveyLinkRoles } from '../satisfaction/api'
import PersonalAccountPanel from './PersonalAccountPanel'
import SectionCard from '../../shared/components/SectionCard'
import { fetchMyPermissions } from '../../shared/api/auth'
import { useAuthStore } from '../../shared/store/auth'
import {
  PERMISSION_RESOURCE_LABEL,
  PERMISSION_SECTIONS,
  UNGROUPED_TITLE,
} from '../../shared/components/PermissionPicker'

/** 角色代号 → 中文名（与顶栏用的是同一份口径）。 */
const ROLE_LABEL: Record<string, string> = {
  admin: '管理员',
  sales_manager: '销售主管',
  salesperson: '业务员',
  finance: '财务',
}

/** 数据范围 → 人话。写英文枚举给用户看没有意义。 */
const SCOPE_LABEL: Record<string, string> = {
  self: '只看自己的',
  department: '看本部门的',
  department_and_sub: '看本部门及下级的',
  all: '看全公司的',
}

/** `customer:create` → `customer`；认不出的码归到「其他权限」。 */
function resourceOf(code: string): string {
  return code.includes(':') ? code.split(':')[0] : code
}

export default function PersonalProfilePanel() {
  const user = useAuthStore((state) => state.user)
  const [accountOpen, setAccountOpen] = useState(false)

  const permQuery = useQuery({
    queryKey: ['my-permissions', user?.id],
    queryFn: fetchMyPermissions,
    enabled: Boolean(user),
  })

  // 按业务条线分组：直接看一长串权限码等于没给信息
  const names = permQuery.data?.permission_names ?? {}
  const owned = permQuery.data?.permissions ?? user?.permissions ?? []
  const isAdmin = (permQuery.data?.roles ?? user?.roles ?? []).includes('admin')
  const permissionReadFailed = permQuery.isError
  const showEmpty = permQuery.isSuccess && !isAdmin && owned.length === 0
  const groups = PERMISSION_SECTIONS.map((section) => ({
    title: section.title,
    codes: owned.filter((code) => section.resources.includes(resourceOf(code))),
  })).filter((group) => group.codes.length > 0)
  const grouped = new Set(groups.flatMap((group) => group.codes))
  const rest = owned.filter((code) => !grouped.has(code))

  async function refreshPermissions() {
    const result = await permQuery.refetch({ cancelRefetch: false })
    if (result.isSuccess) Toast.success('已获取最新权限')
  }

  return (
    <div className="settings-profile">
      <SectionCard title="我的信息" className="settings-profile-info" extra={
        user && !user.oa_embedded && <Button theme="outline" onClick={() => setAccountOpen(true)}>修改登录名或密码</Button>
      }>
        <div className="settings-profile-facts">
          <Row label="姓名" value={user?.name ?? '-'} />
          <Row label="登录账号" value={user?.username ?? '-'} />
          <Row label="部门" value={user?.department ?? '未分配部门'} />
          <Row
            label="角色"
            value={
              (user?.roles ?? []).map((role) => ROLE_LABEL[role] ?? role).join(' / ') ||
              '无角色'
            }
          />
          <Row
            label="数据范围"
            value={SCOPE_LABEL[user?.data_scope ?? ''] ?? user?.data_scope ?? '-'}
          />
        </div>
        <div style={{ marginTop: 10, fontSize: 12, color: 'var(--crm-text-3)' }}>
          {user?.initial_password_pending && !user.oa_embedded ? '请尽快修改初始密码' : '姓名、部门和角色由管理员维护'}
        </div>
      </SectionCard>

      {accountOpen && !user?.oa_embedded && <PersonalAccountPanel onClose={() => setAccountOpen(false)} />}

      {user?.roles.some((role) => surveyLinkRoles.includes(role)) && <SurveyLinkPanel />}

      <SectionCard title="我的权限" className="settings-profile-permissions" extra={
        <Button type="primary" theme="outline" aria-label="刷新权限" icon={<IconRefresh />} loading={permQuery.isFetching}
          disabled={!user} onClick={() => void refreshPermissions()}>刷新权限</Button>
      }>
        {isAdmin && <p className="settings-permission-status">管理员可访问所有业务模块</p>}
        {permQuery.isPending && <p role="status" className="settings-permission-status">正在读取权限</p>}
        {permissionReadFailed && (
          <p role="alert" className="settings-permission-status">
            {owned.length ? '权限暂未刷新，当前显示已加载的权限' : '暂时无法读取权限'}
          </p>
        )}
        {showEmpty && <p className="settings-permission-status">当前账号未配置业务权限，请联系管理员核对角色授权</p>}
        <div className="settings-permission-groups">
          {groups.map((group) => (
            <Group
              key={group.title}
              title={group.title}
              codes={group.codes}
              names={names}
            />
          ))}
          {rest.length > 0 && (
            <Group title={UNGROUPED_TITLE} codes={rest} names={names} />
          )}
        </div>
      </SectionCard>
    </div>
  )
}

function Row({ label, value }: { label: string; value: string }) {
  return (
    <div style={{ display: 'flex', gap: 12 }}>
      <span style={{ width: 72, color: 'var(--crm-text-3)', flexShrink: 0 }}>{label}</span>
      <span>{value}</span>
    </div>
  )
}

function Group({
  title,
  codes,
  names,
}: {
  title: string
  codes: string[]
  names: Record<string, string>
}) {
  return (
    <div>
      <div style={{ fontSize: 12, color: 'var(--crm-text-3)', marginBottom: 6 }}>
        {title}
      </div>
      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
        {codes.map((code) => (
          <Tag key={code} color="blue" type="light" size="small">
            {names[code] ?? PERMISSION_RESOURCE_LABEL[resourceOf(code)] ?? code}
          </Tag>
        ))}
      </div>
    </div>
  )
}
