import { useMemo } from 'react'
import { useNavigate } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { Button, Tag } from '@douyinfe/semi-ui'

import MaskedContact from '../../shared/components/MaskedContact'
import { listContacts } from '../../shared/api/customer'

/**
 * 客户联系人卡片。
 *
 * 2026-12-08 主人口径：不再区分「主联系人」，客户单位加了几位联系人就全部平铺展示，
 * 不把任何一位放大成“核心决策人”。商机/报价详情仍复用这张卡，只是标题不同。
 */

function toneFor(index: number): 'blue' | 'purple' | 'cyan' | 'grey' {
  return (['blue', 'purple', 'cyan', 'grey'] as const)[index % 4]
}

interface Props {
  customerId?: number | null
  /** 卡片标题：客户详情默认「联系人」，商机/报价详情传入「客户决策关系图」。 */
  title?: string
  /** 紧凑模式：保留参数兼容旧调用；当前所有联系人一律平铺，无额外动作区。 */
  compact?: boolean
  /** 是否自带 .card-block 外壳；嵌在已有卡片里时传 false。 */
  boxed?: boolean
  /** 自带外壳时的上间距。 */
  marginTop?: number
  /** 空态降级成一行注脚（不带卡片外壳、不带标题栏）。 */
  footnoteOnEmpty?: boolean
}

export default function DecisionMakerCard({
  customerId,
  title = '联系人',
  boxed = true,
  footnoteOnEmpty = false,
  marginTop = 0,
}: Props) {
  const navigate = useNavigate()
  const contactsQuery = useQuery({
    queryKey: ['contacts', customerId],
    queryFn: () => listContacts(customerId!),
    enabled: Boolean(customerId),
  })

  const contacts = useMemo(
    () => [...(contactsQuery.data ?? [])].sort((a, b) => a.id - b.id),
    [contactsQuery.data],
  )

  if (!customerId) return null

  // 空态降级：一行说明 + 去加联系人的入口，不占一整张卡
  if (footnoteOnEmpty && contactsQuery.isSuccess && contacts.length === 0) {
    return (
      <div
        style={{
          display: 'flex',
          alignItems: 'center',
          gap: 10,
          flexWrap: 'wrap',
          fontSize: 12.5,
          color: 'var(--crm-text-3)',
          marginTop: 16,
          padding: '14px 20px',
          background: 'var(--crm-surface)',
          border: '1px solid var(--crm-border, #e6e8ee)',
          borderRadius: 12,
        }}
      >
        <span style={{ color: 'var(--crm-text-2)', fontWeight: 600 }}>{title}</span>
        <span>该客户还没有登记联系人 — 加上之后都会显示在这里。</span>
        <Button
          size="small"
          theme="borderless"
          style={{ padding: 0, height: 'auto', fontSize: 12.5, marginLeft: 'auto' }}
          onClick={() => navigate(`/customers/${customerId}`)}
        >
          去客户详情加联系人 →
        </Button>
      </div>
    )
  }

  return (
    <div className={boxed ? 'card-block' : undefined} style={boxed ? { marginTop } : undefined}>
      <div className="toolbar" style={{ marginBottom: 8 }}>
        <div style={{ fontWeight: 600 }}>{title}</div>
        <div style={{ flex: 1 }} />
        {contactsQuery.isSuccess && (
          <span style={{ color: 'var(--crm-text-3)', fontSize: 12 }}>
            共 {contacts.length} 位联系人
          </span>
        )}
      </div>

      {contactsQuery.isError ? (
        <div role="alert">
          联系人加载失败。
          <Button size="small" theme="borderless" loading={contactsQuery.isFetching} onClick={() => void contactsQuery.refetch()}>
            重试
          </Button>
        </div>
      ) : contactsQuery.isLoading ? (
        <div style={{ color: 'var(--crm-text-3)', fontSize: 13 }}>加载中…</div>
      ) : contacts.length === 0 ? (
        <div>
          <div style={{ color: 'var(--crm-text-3)', fontSize: 12.5, lineHeight: 1.7 }}>
            该客户还没有登记联系人。这里只会出现客户单位的人，加上之后都会显示出来。
          </div>
          <Button
            size="small"
            theme="borderless"
            style={{ padding: 0, marginTop: 8, fontSize: 12 }}
            onClick={() => navigate(`/customers/${customerId}`)}
          >
            去客户详情加联系人 →
          </Button>
        </div>
      ) : (
        <div style={{ display: 'grid', gap: 8, minWidth: 0 }}>
          {contacts.map((contact, index) => (
            <div
              key={contact.id}
              style={{
                minWidth: 0,
                padding: '10px 12px',
                borderRadius: 'var(--crm-radius)',
                background: 'var(--crm-surface-low)',
                border: '1px solid var(--crm-surface-high)',
              }}
            >
              <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                <span
                  title={contact.name}
                  style={{
                    fontWeight: 600,
                    minWidth: 0,
                    overflow: 'hidden',
                    textOverflow: 'ellipsis',
                    whiteSpace: 'nowrap',
                  }}
                >
                  {contact.name}
                </span>
                {(contact.title || contact.department) && (
                  <Tag color={toneFor(index)} size="small" style={{ flexShrink: 0 }}>
                    {[contact.title, contact.department].filter(Boolean).join(' · ')}
                  </Tag>
                )}
              </div>
              <div
                style={{
                  color: 'var(--crm-text-3)',
                  fontSize: 12,
                  marginTop: 5,
                  display: 'flex',
                  flexWrap: 'wrap',
                  alignItems: 'center',
                  gap: 8,
                }}
              >
                {contact.mobile ? (
                  <MaskedContact value={contact.mobile} kind="phone" />
                ) : (
                  <span>未填手机</span>
                )}
                {contact.wangwang && (
                  <>
                    <span style={{ color: 'var(--crm-text-4, #c9cdd4)' }}>·</span>
                    <MaskedContact value={contact.wangwang} kind="wechat" />
                  </>
                )}
              </div>
            </div>
          ))}
        </div>
      )}
    </div>
  )
}
