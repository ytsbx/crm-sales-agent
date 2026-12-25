import { Button, Dropdown, Modal, Tooltip } from '@douyinfe/semi-ui'
import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { Link, Outlet, useLocation, useNavigate, useNavigationType } from 'react-router-dom'
import { IconChevronDown, IconIndentLeft, IconIndentRight } from '@douyinfe/semi-icons'

import TabBar from './TabBar'
import GlobalLoadingBar from './GlobalLoadingBar'
import GlobalSearch from './GlobalSearch'
import NotificationBell from '../../modules/common/NotificationBell'
import CopilotDrawer from '../../modules/common/CopilotDrawer'
import { hasPermission, matchMenu, menuLabel, visibleMenuGroups } from '../menu'
import { api } from '../../shared/api/client'
import { currentAuthEpoch } from '../../shared/store/auth'
import { logout } from '../../shared/api/auth'
import { useAuthStore } from '../../shared/store/auth'
import { useCurrentUserSync } from '../../shared/hooks/useCurrentUserSync'
import { useTabsStore } from '../../shared/store/tabs'
import { useCopilotStore } from '../../shared/store/copilot'
import { readLocalStorage, writeLocalStorage } from '../../shared/browser-storage'

/** 独立页面（不在左侧菜单里）的页签名 */
/* 不在侧边菜单里、但仍然要有个正经页签名的路由。
   `/pool-recycle` 是公海回收复核的老链接（菜单已收进「客户中心 › 回收复核」），
   没登记名字时页签会退回上次的「工作台」，看着像点错了页面（2026-11-20 实拍）。 */
const EXTRA_TABS: Record<string, string> = {
  '/pricing': '算价',
  '/pool-recycle': '公海回收',
}

/** 角色代号 → 中文名 */
const ROLE_LABEL: Record<string, string> = {
  admin: '管理员',
  sales_manager: '销售主管',
  salesperson: '业务员',
  finance: '财务',
}

export default function AppLayout() {
  const navigate = useNavigate()
  const location = useLocation()
  const navigationType = useNavigationType()
  /*
   * 页面切换的方向：列表 → 详情向右，详情 → 列表向左，同级模块之间只淡入。
   * 这不是装饰——眼睛先看到「往里进」还是「往外退」，比所有页面都做同一种
   * 淡入更容易建立空间感。首屏不做方向动画，避免一打开就先滑一下。
   */
  const [navDirection, setNavDirection] = useState<'forward' | 'back' | 'none'>('none')
  const previousPathRef = useRef(location.pathname)
  useLayoutEffect(() => {
    const previousPath = previousPathRef.current
    if (previousPath === location.pathname) return
    const depth = (path: string) => path.split('/').filter(Boolean).length
    const previousDepth = depth(previousPath)
    const nextDepth = depth(location.pathname)
    if (previousPath === '/' || location.pathname === '/') {
      setNavDirection('none')
    } else if (nextDepth > previousDepth) {
      setNavDirection('forward')
    } else if (nextDepth < previousDepth || navigationType === 'POP') {
      setNavDirection('back')
    } else {
      setNavDirection('none')
    }
    previousPathRef.current = location.pathname
  }, [location.pathname, navigationType])
  const user = useAuthStore((state) => state.user)
  const canExitCrm = Boolean(user && !user.oa_embedded)
  const clear = useAuthStore((state) => state.clear)
  // 弹窗在改成密码之前一直有效；「我知道了」按用户记住，刷新后不再重复弹。
  const credentialsStorageKey = user?.id
    ? `initial-password-dismissed:${user.can_view_initial_password ? "oa:" : ""}${user.id}`
    : null
  // OA 回跳时用户资料异步到达，必须在该用户的首帧就读取关闭记录。
  const [dismissedKey, setDismissedKey] = useState<string | null>(null)
  const credentialsDismissed = !credentialsStorageKey || dismissedKey === credentialsStorageKey
    || readLocalStorage(credentialsStorageKey) === '1'
  const dismissCredentials = () => {
    setDismissedKey(credentialsStorageKey)
    if (credentialsStorageKey) writeLocalStorage(credentialsStorageKey, '1')
  }
  const openTab = useTabsStore((state) => state.openTab)
  const openCopilot = useCopilotStore((state) => state.openWith)
  // 移动端（场景23）：侧边栏变成抽屉，顶栏汉堡键开合
  const [siderOpen, setSiderOpen] = useState(false)
  // 桌面端侧边栏折叠：默认展开，状态记住，下次进来保持一致
  const [siderCollapsed, setSiderCollapsed] = useState(
    () => readLocalStorage('sider-collapsed') === '1',
  )

  useEffect(() => {
    writeLocalStorage('sider-collapsed', siderCollapsed ? '1' : '0')
  }, [siderCollapsed])
  // 菜单分组可折叠（参考稿的分组标题带折叠箭头）；默认全部展开
  const [collapsedGroups, setCollapsedGroups] = useState<Record<string, boolean>>({})
  const toggleGroup = (title: string) =>
    setCollapsedGroups((previous) => ({ ...previous, [title]: !previous[title] }))

  // 权限**跟着服务器走**：启动拉一次 + 每 60 秒一次（主人 2026-10-12 拍板）。
  // 从前只在登录时抄一次，于是管理员改权限后在线的人刷新也没用。
  useCurrentUserSync()
  const currentMenu = matchMenu(location.pathname)
  // 左侧菜单**不再按权限过滤**（主人 2026-10-12 拍板选 A）：
  // 入口留着，点进去由 RoutePermissionGuard 说明"该功能存在、只是你没权限"。
  // 从前直接隐藏入口，用户分不清"没权限"和"没做这个功能"。
  const menuGroups = visibleMenuGroups(user)
  const detailMatch = location.pathname.match(
    // `jst/\d+`：聚水潭订单详情 /orders/jst/:orderId，也要开独立页签
    /^\/(customers|products|quotes|orders|samples)\/(?:\d+|jst\/\d+)$/,
  )
  const detailLabel = detailMatch
    ? (detailMatch[1] === 'orders' && location.pathname.startsWith('/orders/jst/')
        // 聚水潭订单详情：页签直接带订单号，多开几个详情也分得清
        ? `订单 ${location.pathname.slice('/orders/jst/'.length)}`
        : {
          customers: '客户详情',
          products: '产品详情',
          quotes: '报价详情',
          orders: '订单详情',
          samples: '样品详情',
        }[detailMatch[1]])
    : null
  // 只把字符串放进依赖；`detailMatch` 是每次渲染新建的数组，放进依赖会触发循环。
  const detailParent = detailMatch ? `/${detailMatch[1]}` : null

  useEffect(() => {
    // 路由变化即收起抽屉：手机上点完菜单立刻看到页面
    setSiderOpen(false)
    if (detailLabel && detailParent) {
      openTab({
        key: location.pathname,
        label: detailLabel,
        path: location.pathname,
        kind: 'detail',
        parentKey: detailParent,
      })
    } else if (EXTRA_TABS[location.pathname]) {
      openTab({
        key: location.pathname,
        label: EXTRA_TABS[location.pathname],
        path: location.pathname,
        kind: 'module',
      })
    } else if (currentMenu) {
      openTab({
        key: currentMenu.path,
        label: currentMenu.label,
        path: currentMenu.path,
        kind: 'module',
      })
    }
  }, [location.pathname, currentMenu, detailLabel, detailParent, openTab])

  const handleLogout = () => {
    if (!canExitCrm) return
    // 先取 token、再清状态：清完之后请求拦截器就取不到它了，
    // 而"让服务端作废这次登录"恰恰要靠它（第十批 10.12）。
    const token = useAuthStore.getState().token
    clear()
    useTabsStore.getState().closeAll()
    // 服务端作废是**尽力而为**的：网络不通也不能把人卡在已登出的界面上，
    // 所以不 await、不弹错。真发不出去时，那份凭据最迟在过期后自然失效。
    if (token) {
      void logout(token).catch(() => undefined)
    }
    navigate('/login')
  }

  const shellClass = [
    'app-shell',
    siderOpen && 'sider-open',
    siderCollapsed && 'sider-collapsed',
  ]
    .filter(Boolean)
    .join(' ')

  return (
    <div className={shellClass}>
      <GlobalLoadingBar />
      {siderOpen && (
        <div className="sider-backdrop" onClick={() => setSiderOpen(false)} />
      )}

      {/* 顶部通栏：Logo / 折叠键 / 全局搜索 ⌘K / AI 助手 / 通知 / 用户 */}
      <header className="app-topbar">
        <button
          className="mobile-menu-btn"
          type="button"
          aria-label="打开菜单"
          onClick={() => setSiderOpen(true)}
        >
          ☰
        </button>
        <div className="topbar-brand">
          <img className="topbar-logo" src="/tianchu-logo.svg?v=tc1" alt="" />
          <div className="topbar-brand-text">
            <div className="topbar-brand-name">天初CRM</div>
            <div className="topbar-brand-sub">企业协同工作平台</div>
          </div>
        </div>
        <button
          className="topbar-collapse-btn"
          type="button"
          aria-label={siderCollapsed ? '展开菜单' : '收起菜单'}
          title={siderCollapsed ? '展开菜单' : '收起菜单'}
          onClick={() => setSiderCollapsed((value) => !value)}
        >
          {siderCollapsed ? <IconIndentRight /> : <IconIndentLeft />}
        </button>
        <GlobalSearch />
        <div style={{ flex: 1 }} />
        <button className="copilot-trigger" type="button" onClick={() => openCopilot()}>
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" aria-hidden="true">
            <path d="M12 3.2l1.7 4.6 4.6 1.7-4.6 1.7L12 15.8l-1.7-4.6-4.6-1.7 4.6-1.7L12 3.2z"
              stroke="currentColor" strokeWidth="1.6" strokeLinejoin="round" />
            <path d="M18.6 14.6l.7 1.9 1.9.7-1.9.7-.7 1.9-.7-1.9-1.9-.7 1.9-.7.7-1.9z" fill="currentColor" />
          </svg>
          AI 助手
        </button>
        <NotificationBell />
        <div className="header-user">
          {/* 头像这一块做成可点的下拉：改密码 / 看权限都从这里进；手机上它是唯一登出入口 */}
          <Dropdown
            trigger="click"
            position="bottomRight"
            render={
              <Dropdown.Menu>
                <Dropdown.Item onClick={() => navigate('/settings?tab=profile')}>
                  个人设置
                </Dropdown.Item>
                {canExitCrm && <Dropdown.Item onClick={handleLogout}>退出登录</Dropdown.Item>}
              </Dropdown.Menu>
            }
          >
            <div className="header-user-trigger" title={canExitCrm ? '个人设置与退出' : '个人设置'}>
              <div className="header-user-meta" style={{ lineHeight: 1.25 }}>
                <div style={{ fontSize: 13, fontWeight: 600 }}>{user?.name ?? '未登录'}</div>
                <div style={{ fontSize: 11, color: 'var(--crm-text-3)' }}>
                  {user?.department ?? '未分配部门'} ·{' '}
                  {(user?.roles ?? [])
                    .map((role) => ROLE_LABEL[role] ?? role)
                    .join(' / ') || '无角色'}
                </div>
              </div>
            </div>
          </Dropdown>
          <button type="button" className="crm-text-action header-logout" onClick={handleLogout}
            style={{ fontSize: 12, color: 'var(--crm-primary)', cursor: 'pointer' }}>
            退出
          </button>
        </div>
      </header>

      <div className="app-body">
        <aside className="app-sider">
          <button
            className="sider-close"
            type="button"
            aria-label="关闭菜单"
            onClick={() => setSiderOpen(false)}
          >
            ×
          </button>

          {menuGroups.map((group) => {
            const groupCollapsed = Boolean(collapsedGroups[group.title])
            return (
              <div key={group.title} className={`nav-group${groupCollapsed ? ' collapsed' : ''}`}>
                <button
                  type="button"
                  className="nav-group-toggle"
                  aria-expanded={!groupCollapsed}
                  onClick={() => toggleGroup(group.title)}
                >
                  <span>{group.title}</span>
                  <IconChevronDown className="nav-group-chevron" />
                </button>
                {!groupCollapsed && group.items.map((item) => {
                  const Icon = item.icon
                  const active = currentMenu?.key === item.key
                  // 同一个入口对不同身份可能该叫不同名字（主管看到的是「公海回收复核」）
                  const label = menuLabel(item, user)
                  // 没权限的入口照常可点（点进去由 RoutePermissionGuard 说明原因），只做视觉区分
                  const denied = item.key !== 'settings' && !hasPermission(user, item.permission)
                  const hint = denied ? `${label}（当前角色无权访问，点击查看说明）` : label
                  const link = (
                    <Link
                      key={item.key}
                      to={item.path}
                      data-nav-key={item.key}
                      className={[
                        'nav-link',
                        active ? 'active' : '',
                        denied ? 'nav-link-denied' : '',
                      ].filter(Boolean).join(' ')}
                      title={!siderCollapsed && denied ? hint : undefined}
                    >
                      <span className="nav-icon">
                        <Icon />
                      </span>
                      <span>{label}</span>
                    </Link>
                  )
                  // 收起后只剩图标：悬停立刻浮出模块名
                  if (!siderCollapsed) return link
                  return (
                    <Tooltip
                      key={item.key}
                      content={<span style={{ fontWeight: 600 }}>{hint}</span>}
                      position="right"
                      mouseEnterDelay={0.12}
                      mouseLeaveDelay={0.05}
                    >
                      {link}
                    </Tooltip>
                  )
                })}
              </div>
            )
          })}

          <div className="sider-version">
            {/* 移动端顶栏收起退出链接，登出入口放这里（桌面仍走顶栏） */}
            {canExitCrm && (
              <button type="button"
                className="crm-text-action sider-logout"
                onClick={handleLogout}
                style={{ display: 'none', fontSize: 13, color: 'var(--crm-text-2)', cursor: 'pointer', marginBottom: 8 }}
              >
                退出登录
              </button>
            )}
          </div>
        </aside>

        <div className="app-main">
          <TabBar />
          <div className="content-area" data-nav={navDirection}>
            <Outlet />
          </div>
        </div>
      </div>

      {/* 全局 Copilot 抽屉：任何页面都能拉开，自动带上当前页面的业务上下文 */}
      <CopilotDrawer />
      {canExitCrm && user?.initial_password_pending && !credentialsDismissed && (
      <Modal key={credentialsStorageKey} title="你的登录账号已生成" visible maskClosable={false}
        onCancel={dismissCredentials}
        footer={<><Button onClick={dismissCredentials}>我知道了</Button>
          <Button theme="solid" onClick={() => { dismissCredentials(); navigate('/settings?tab=profile') }}>去修改账号密码</Button></>}>
        <p>登录名：<strong style={{ overflowWrap: 'anywhere' }}>{user?.username}</strong></p>
        {user.can_view_initial_password
          ? <InitialPassword userId={user.id} />
          : <p>如需使用 CRM 账号密码登录，请联系管理员获取或重置密码。</p>}
      </Modal>)}
    </div>
  )
}

// 仅在本人点击时读取，关闭弹窗即卸载，不写入登录状态或查询缓存。
function InitialPassword({ userId }: { userId: number }) {
  const [password, setPassword] = useState('')
  const [loading, setLoading] = useState(false)
  const reveal = async () => {
    const epoch = currentAuthEpoch()
    setLoading(true)
    try {
      const result = await api.post<{ user_id: number; initial_password: string }>('/auth/initial-password')
      if (epoch === currentAuthEpoch() && result.user_id === userId) setPassword(result.initial_password)
    } catch {
      // 请求失败由统一接口提示，保留重试入口。
    } finally {
      setLoading(false)
    }
  }
  return <>
    <p>初始密码：{password ? <><strong>{password}</strong>
      <Button theme="borderless" onClick={() => setPassword('')}>隐藏</Button></>
      : <Button theme="borderless" loading={loading} onClick={reveal}>查看初始密码</Button>}</p>
    <p>仅用于 CRM 账号登录，请尽快修改。修改不会影响天初 OA 密码。</p>
  </>
}
