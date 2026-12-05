import { useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Button, Input, Slider, Table, Tag, Toast } from '@douyinfe/semi-ui'

import {
  compareQuoteVersions,
  type QuoteItemRow,
  type VersionComparisonRow,
} from '../../shared/api/quote'
import type { TagTone } from '../../shared/types'
import HelpTip from '../../shared/components/HelpTip'
import { formatMoney, formatUnitPrice, toTwoDecimals } from '../../shared/components/money'

/**
 * 报价 What-if（UI 设计稿 `ai_sales_agent` 右栏「What-if 边际测算」+ 正文
 * 「多维度对标策略推演」A/B/C 方案对比表）。
 *
 * 两块：
 *  1. 版本对比表——V1/V2/V3 的报价、成本、毛利、毛利率并排，并列出每一版改了什么；
 *  2. 边际测算——拖动价格滑杆，按**本版快照成本**实时算利润额与利润率，
 *     同时显示授权底价 / 盈亏平衡价 / 建议价三条基准线。
 *
 * 口径说明：拖动时的成本用本版明细的加权平均商品成本
 * （`cost_snapshot`，运费由公司承担且与对客报价分开，不进入产品利润）；
 * 只调整价格时保持本版数量不变，
 * 不用价格比例臆测客户会增减采购量；数量若需测算应作为独立假设输入；
 * 授权底价与保护价来自核价接口的实时结果。
 */

const APPROVAL_TONE: Record<string, TagTone> = {
  not_submitted: 'grey',
  pending: 'orange',
  approved: 'blue',
  rejected: 'red',
}

const APPROVAL_LABEL: Record<string, string> = {
  not_submitted: '未提交',
  pending: '审批中',
  approved: '已通过',
  rejected: '审批未通过',
}

const DIFF_LABEL: Record<string, string> = {
  added: '新增 SKU',
  removed: '移除 SKU',
  quantity: '数量',
  quoted_price: '单价',
  charge_amount: '附加费用',
  discount_amount: '优惠',
}

/**
 * 本页金额/单价的统一写法（2026-11-17）。
 *
 * 原来是自己写死 `¥${value.toFixed(2)}`：一万块的「成本」显示成 ¥10000.00，
 * 紧挨着「报价金额」却用 formatMoney 的 ¥14,286.00 —— 同一张表两种写法，
 * 而且单价被砍成两位。现在按口径分流：
 * - 默认（digits=2）是金额：千分位 + 两位，交给 formatMoney；
 * - digits=4 是单价（均价 / 标准价 / 建议价）：交给 formatUnitPrice 保真。
 */
const money = (value?: number | null, digits: 2 | 4 = 2) => {
  if (value === null || value === undefined) return '-'
  // 负数要写成「-¥6,666.67」而不是「¥-6,666.67」：币种永远贴在数字前面，
  // 负号放到最外层（亏损的预计利润额会走到这里）
  const negative = value < 0
  const body = digits === 4
    ? formatUnitPrice(Math.abs(value), 'CNY')
    : formatMoney(toTwoDecimals(Math.abs(value)), 'CNY')
  return negative ? `-${body}` : body
}
const percent = (value?: number | null) =>
  value === null || value === undefined ? '-' : `${(value * 100).toFixed(2)}%`

interface Props {
  quoteId: number
  versionId: number
  items: QuoteItemRow[]
}

/**
 * 分段对数滑杆：左半段覆盖「成本线附近 → 当前价 1.5 倍」，用于近价微调；
 * 右半段覆盖「当前价 1.5 倍 → 远价」，用于拖到建议价甚至更高。
 * 这样 1.0 元不会被放到最左边，1.5 元也正好在轨道中点，右边仍有一半行程。
 */
export function priceToSliderRatio(price: number, min: number, mid: number, max: number): number {
  const low = Math.max(min, 0.0001)
  const high = Math.max(max, low * 1.01)
  const middle = Math.min(Math.max(mid, low * 1.0001), high / 1.0001)
  const value = Math.min(Math.max(price, low), high)
  if (middle <= low || middle >= high) {
    return (Math.log(value) - Math.log(low)) / (Math.log(high) - Math.log(low))
  }
  if (value <= middle) return 0.5 * (Math.log(value) - Math.log(low)) / (Math.log(middle) - Math.log(low))
  return 0.5 + 0.5 * (Math.log(value) - Math.log(middle)) / (Math.log(high) - Math.log(middle))
}

/** 把 0–1 的分段对数滑杆位置还原为价格，保留报价使用的四位小数。 */
export function sliderRatioToPrice(ratio: number, min: number, mid: number, max: number): number {
  const low = Math.max(min, 0.0001)
  const high = Math.max(max, low * 1.01)
  const middle = Math.min(Math.max(mid, low * 1.0001), high / 1.0001)
  const value = Math.min(Math.max(ratio, 0), 1)
  if (middle <= low || middle >= high) {
    return Math.round(Math.exp(Math.log(low) + (Math.log(high) - Math.log(low)) * value) * 10000) / 10000
  }
  const price = value <= 0.5
    ? Math.exp(Math.log(low) + (Math.log(middle) - Math.log(low)) * (value * 2))
    : Math.exp(Math.log(middle) + (Math.log(high) - Math.log(middle)) * ((value - 0.5) * 2))
  return Math.round(price * 10000) / 10000
}

export default function WhatIfPanel({ quoteId, versionId, items }: Props) {
  const comparisonQuery = useQuery({
    queryKey: ['quote-version-comparison', quoteId],
    queryFn: () => compareQuoteVersions(quoteId),
    enabled: Number.isFinite(quoteId),
  })

  const versions = comparisonQuery.data?.versions ?? []
  const currentVersion = versions.find((row) => row.version_id === versionId)

  const [targetPrice, setTargetPrice] = useState<number | null>(null)
  const [scenarios, setScenarios] = useState<Array<number | null>>([null, null, null])

  // 本版数量与成本基线（拖动滑杆时用它做实时估算）
  //
  // 成本口径坑：`cost_snapshot` 只是**商品成本**，单件总成本还要加
  // 新报价的产品利润只使用商品成本，运费单列且不进入对客报价利润。
  // 这里优先用接口给的单件口径，回退计算也必须遵守同一规则。
  const baseline = useMemo(() => {
    const quantity = items.reduce((sum, item) => sum + item.quantity, 0)
    const amountTotal = items.reduce((sum, item) => sum + item.quantity * item.quoted_price, 0)
    const costTotal = items.some((item) => item.cost_snapshot === null) ? null : items.reduce(
      (sum, item) => sum + (item.cost_snapshot ?? 0) * item.quantity,
      0,
    )
    const unitCost =
      currentVersion?.unit_cost ?? (quantity > 0 && costTotal !== null ? costTotal / quantity : null)
    const unitPrice =
      currentVersion?.unit_price ?? (quantity > 0 ? amountTotal / quantity : 0)
    return { quantity, unitCost, unitPrice, amountTotal }
  }, [items, currentVersion])

  // 试算起点保真到 4 位：库里单价是 numeric(16,4)，砍成两位会让「按原价试算」
  // 算出来的毛利和原版对不上（2026-11-17，单价保真口径）
  const basePrice = Number((targetPrice ?? baseline.unitPrice).toFixed(4))
  // 价格和数量是两个独立的情景假设。只拖动价格时固定本版数量，
  // 避免“涨价就自动增加销量”的未经验证推断（Issue #21）。
  const estimateQuantity = baseline.quantity

  const projected = useMemo(() => {
    const unitProfit = baseline.unitCost === null ? null : basePrice - baseline.unitCost
    const profitTotal = unitProfit === null ? null : unitProfit * estimateQuantity
    const amountTotal = basePrice * estimateQuantity
    return {
      unitProfit,
      profitTotal,
      amountTotal,
      margin: profitTotal === null ? null : amountTotal > 0 ? profitTotal / amountTotal : 0,
    }
  }, [basePrice, baseline.unitCost, estimateQuantity])

  // 基准线全部取**本版快照的整版加权值**：单 SKU 的建议价/最低价和整版均价
  // 不同量级，直接比较会得出"高出 116 元"这种看不懂的结论。
  const breakEven = baseline.unitCost
  const authorizedFloor = currentVersion?.unit_floor ?? null
  const standardPrice = currentVersion?.unit_standard ?? null
  const recommended = currentVersion?.unit_recommended ?? null

  const belowAuthorized = authorizedFloor !== null && basePrice < authorizedFloor

  const versionColumns = [
    {
      title: '方案',
      dataIndex: 'version_no',
      // 这一列要同时放「V3」和「当前」标记。原来写 90px：实测列里内容 64px、
      // 内边距各 12px，`当前` 标签右边缘**只剩 18px 就到列边界**，看着像被挤出去
      // （截图反馈：「v3 的位置被当前挤出去了」）。130px 之后两行都留得住。
      //
      // 另外用 `flex + gap` 而不是 `marginLeft`：间距由布局给，不靠手写魔法数字，
      // 标签换字号/改文案时不会又贴上去。`nowrap` 保证它永远不折到第二行。
      width: 130,
      render: (value: number, record: VersionComparisonRow) => {
        const isCurrent = record.version_id === versionId
        return (
          <span
            style={{
              display: 'flex',
              alignItems: 'center',
              gap: 8,
              whiteSpace: 'nowrap',
            }}
          >
            <span style={{ fontWeight: isCurrent ? 700 : 500 }}>V{value}</span>
            {isCurrent && (
              // `type="light"` 比默认实心填充轻一档：这里只是"标一下哪个是当前版"，
              // 不需要抢过右边「状态」列那个真正的状态标签。
              <Tag color="blue" size="small" type="light">
                当前
              </Tag>
            )}
          </span>
        )
      },
    },
    {
      title: '状态',
      dataIndex: 'approval_status',
      width: 96,
      render: (value: string, record: VersionComparisonRow) => (
        <Tag color={APPROVAL_TONE[value] ?? 'grey'} size="small">
          {APPROVAL_LABEL[value] ?? value}
          {record.approval_required ? '·含超权限' : ''}
        </Tag>
      ),
    },
    { title: '需求条数', dataIndex: 'item_count', width: 90, align: 'right' as const },
    {
      title: '数量',
      dataIndex: 'quantity',
      width: 90,
      align: 'right' as const,
      render: (value: number) => value.toLocaleString('zh-CN'),
    },
    {
      title: '报价金额',
      dataIndex: 'amount_total',
      width: 120,
      align: 'right' as const,
      className: 'cell-money',
      render: (value: number, record: VersionComparisonRow) =>
        record.amount_total_exact != null ? formatMoney(record.amount_total_exact, record.currency) : money(value),
    },
    {
      title: '成本',
      dataIndex: 'cost_total',
      width: 110,
      align: 'right' as const,
      className: 'cell-money',
      render: (value: number) => money(value),
    },
    {
      title: '毛利',
      dataIndex: 'profit_total',
      width: 110,
      align: 'right' as const,
      className: 'cell-money',
      render: (value: number) => (
        <span style={{ color: value < 0 ? 'var(--crm-error)' : 'var(--crm-text)' }}>
          {money(value)}
        </span>
      ),
    },
    {
      title: '毛利率',
      dataIndex: 'margin',
      width: 100,
      align: 'right' as const,
      render: (value: number) => (
        <span style={{ color: value < 0 ? 'var(--crm-error)' : 'var(--crm-success)', fontWeight: 600 }}>
          {percent(value)}
        </span>
      ),
    },
    {
      // 列名只写「均价」，孤零零夹在毛利率后面，看不出是每件还是每箱，
      // 也不能说明它跟「报价金额 ÷ 数量」是不是一回事（2026-11-20 主人：这均价什么鬼）。
      // 补一句口径：整版加权、按本版总数量摊、不含运费。
      title: (
        <span className="crm-help-label">
          均价
          <HelpTip
            forLabel="均价"
            text="本版整版加权单价 = 报价金额 ÷ 本版总数量，按件计，不含运费。只有一条明细时它就等于那一行的实际报价；多个版本并排时，才用它横向比价。"
          />
        </span>
      ),
      dataIndex: 'avg_price',
      width: 110,
      align: 'right' as const,
      className: 'cell-money',
      render: (value: number | null) => money(value, 4),
    },
  ]

  const startPrice = Number(baseline.unitPrice.toFixed(4))
  const minPrice = Math.max(0, Math.round(Math.min(startPrice * 0.7, (breakEven ?? startPrice) * 0.8) * 10000) / 10000)
  // 2026-12-01 第二次反馈：只把上限收到当前价 1.5 倍后，滑杆确实能微调了，
  // 但可拖的价格区间也只剩 0.70–1.50，1.50 右边完全去不了。价格跨度从 1 元到
  // 建议价十几元时，线性滑杆不可能同时兼顾「1 元附近微调」和「能拖到建议价」：
  // 要么低端只有几个像素，要么上限被砍掉。这里改成**分段对数刻度**：
  // 前半段 0–50% 覆盖成本线到当前价 1.5 倍，后半段 50–100% 覆盖 1.5 倍到远价。
  // 当前价不再贴在最左边，1.5 倍在中点，右侧还有完整一半行程可拖到建议价；
  // 右侧数字框仍可直接输入任意价格，不限制在滑杆范围内。
  const recommendedMax = Math.max(startPrice * 1.15, (recommended ?? startPrice) * 1.1)
  const fullMaxPrice = Math.round(Math.max(startPrice * 3, recommendedMax, 1) * 10000) / 10000
  const sliderMin = Math.max(minPrice, 0.0001)
  const sliderMax = Math.max(fullMaxPrice, sliderMin * 1.01)
  const sliderMid = Math.min(sliderMax, Math.max(startPrice * 1.5, sliderMin * 1.01))

  return (
    <>
      {/* 这段本来裹着一张独立白卡，而它外面那层折叠容器**自己就是一张白卡** ——
          展开之后是卡里套卡（2026-11-20 截图）。现在去掉内层卡，只留一句右对齐的说明：
          标题「版本与方案对比 · 边际测算」在折叠头上已经写全，这里再写一遍等于重复。 */}
      <div style={{ padding: '0 20px 16px' }}>
        <div style={{ marginBottom: 12, textAlign: 'right', color: 'var(--crm-text-3)', fontSize: 12 }}>
          旧版本不可覆盖，改价请新建版本
        </div>

        <Table<VersionComparisonRow>
          columns={versionColumns}
          dataSource={versions}
          rowKey="version_id"
          pagination={false}
          size="small"
          loading={comparisonQuery.isLoading}
          empty="还没有版本"
          scroll={{ x: 'max(100%, 1000px)' }}
        />

        {(comparisonQuery.data?.diffs ?? []).length > 0 && (
          <div style={{ marginTop: 14, display: 'grid', gap: 10 }}>
            {(comparisonQuery.data?.diffs ?? []).map((diff) => (
              <div
                key={`${diff.from_version_no}-${diff.to_version_no}`}
                style={{
                  padding: 10,
                  borderRadius: 'var(--crm-radius-sm)',
                  background: 'var(--crm-surface-low)',
                  fontSize: 12.5,
                }}
              >
                <div style={{ marginBottom: 6 }}>
                  <span style={{ fontWeight: 600 }}>
                    V{diff.from_version_no} → V{diff.to_version_no}
                  </span>
                  <span style={{ marginLeft: 10, color: 'var(--crm-text-3)' }}>
                    {/* 差异也是金额：补千分位、符号放最前面（原来直接贴 toFixed(2)）。
                        ⚠ 这里**不写 ¥**：CI 的确认冒烟按「金额 +0.01，毛利」这条原文断言
                        （ops/confirmation_browser_smoke.mjs），币种前缀会把这条串拆断；
                        同一行的「毛利率」已经说明这是金额差，上面小标题也写着「版本与方案对比」，
                        所以只补可读性（千分位 + 两位 + 符号前置），不动断言口径。 */}
                    {(() => {
                      const amount = Number(diff.amount_delta_exact ?? diff.amount_delta ?? 0)
                      const profit = Number(diff.profit_delta_exact ?? diff.profit_delta ?? 0)
                      const plain = (value: number) =>
                        Math.abs(value).toLocaleString('zh-CN', {
                          minimumFractionDigits: 2,
                          maximumFractionDigits: 2,
                        })
                      return (
                        <>
                          金额 {amount >= 0 ? '+' : '-'}
                          {plain(amount)}，毛利 {profit >= 0 ? '+' : '-'}
                          {plain(profit)}，毛利率 {diff.margin_delta >= 0 ? '+' : ''}
                          {(diff.margin_delta * 100).toFixed(2)}%
                        </>
                      )
                    })()}
                  </span>
                </div>
                <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
                  {diff.changes.length === 0 && (
                    <span style={{ color: 'var(--crm-text-3)' }}>明细与费用没有变化</span>
                  )}
                  {diff.changes.map((change, index) => (
                    <span
                      key={`${change.field}-${change.sku_id ?? 'x'}-${index}`}
                      className="chip"
                      style={{ fontSize: 12 }}
                    >
                      {DIFF_LABEL[change.field] ?? change.field}
                      {change.sku_name ? `·${change.sku_name}` : ''}：
                      {change.before_exact ?? change.before ?? '-'} → {change.after_exact ?? change.after ?? '-'}
                    </span>
                  ))}
                </div>
              </div>
            ))}
          </div>
        )}
      </div>

      <div style={{ padding: '0 20px 16px' }}>
        <div className="toolbar" style={{ marginBottom: 12 }}>
          <div style={{ fontWeight: 600 }}>
            <span className="crm-help-label">
              边际测算（What-if）
              <HelpTip forLabel="边际测算" text="拖一个整版均价，系统按各明细数量加权重算利润。下面几条「整版加权」的基准线用的是同一算法，所以能和均价直接比。" />
            </span>
          </div>
          <div style={{ flex: 1 }} />
          {targetPrice !== null && (
            <Button size="small" theme="borderless" onClick={() => setTargetPrice(null)}>
              重置到当前价
            </Button>
          )}
        </div>

        {items.length === 0 ? (
          <div style={{ color: 'var(--crm-text-3)', fontSize: 13 }}>本版还没有明细，无法测算</div>
        ) : (
          // 比例保持 1.4:1；最小宽度放开，避免列被内容固有宽度顶破
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 260px), 1fr))', gap: 20 }}>
            <div>
              <div style={{ color: 'var(--crm-text-3)', fontSize: 12, marginBottom: 6 }}>
                成交均价（左半段近价微调，右半段拉到远价；也可直接改右侧数字，数量保持本版数量）
              </div>
              <div style={{ display: 'flex', alignItems: 'flex-start', gap: 12 }}>
                <div style={{ flex: 1 }}>
                  <Slider
                    min={0}
                    max={1}
                    step={0.001}
                    value={priceToSliderRatio(basePrice, sliderMin, sliderMid, sliderMax)}
                    onChange={(value) => {
                      const next = Array.isArray(value) ? value[0] : value
                      if (typeof next === 'number') setTargetPrice(sliderRatioToPrice(next, sliderMin, sliderMid, sliderMax))
                    }}
                    tipFormatter={(value) => money(sliderRatioToPrice(Number(value), sliderMin, sliderMid, sliderMax), 4)}
                  />
                  <div style={{ position: 'relative', height: 16, fontSize: 11, color: 'var(--crm-text-3)', marginTop: 2 }}>
                    <span style={{ position: 'absolute', left: 0, whiteSpace: 'nowrap' }}>{money(sliderMin, 4)}</span>
                    <span style={{ position: 'absolute', left: '50%', transform: 'translateX(-50%)', whiteSpace: 'nowrap' }}>{money(sliderMid, 4)}</span>
                    <span style={{ position: 'absolute', right: 0, whiteSpace: 'nowrap' }}>{money(sliderMax, 4)}</span>
                  </div>
                </div>
                <Input
                  style={{ width: 110 }}
                  value={String(basePrice)}
                  onChange={(value) => {
                    const parsed = Number(value)
                    setTargetPrice(Number.isFinite(parsed) ? parsed : null)
                  }}
                />
              </div>

              {/* 三格 KPI 之间加竖线分隔：原来三组数字只靠 20px 间距区分，
                  扫的时候容易把"利润额"的位数接到"成交金额"上。 */}
              <div className="wi-kpis">
                <div className="wi-kpi">
                  <div className="kpi-label">预计成交金额</div>
                  <div className="kpi-value" style={{ fontSize: 20 }}>
                    {money(projected.amountTotal)}
                  </div>
                </div>
                <div className="wi-kpi">
                  <div className="kpi-label">预计利润额</div>
                  <div
                    className="kpi-value"
                    style={{ fontSize: 20, color: (projected.profitTotal ?? 0) < 0 ? 'var(--crm-error)' : undefined }}
                  >
                    {money(projected.profitTotal)}
                  </div>
                </div>
                <div className="wi-kpi">
                  <div className="kpi-label">预计利润率</div>
                  <div
                    className="kpi-value"
                    style={{ fontSize: 20, color: projected.margin === null ? undefined : projected.margin < 0 ? 'var(--crm-error)' : 'var(--crm-success)' }}
                  >
                    {percent(projected.margin)}
                  </div>
                </div>
              </div>

              <div style={{ display: 'grid', gap: 6, marginTop: 14, fontSize: 12.5 }}>
                {(
                  [
                    ['本版单件商品成本（不含运费）', breakEven],
                    ['授权底价（整版加权）', authorizedFloor],
                    ['标准价（整版加权）', standardPrice],
                    ['建议价（整版加权）', recommended],
                  ] as Array<[string, number | null]>
                ).map(([label, value]) => {
                  const reached = value !== null && basePrice >= value
                  // 四条基准线以前是"各写各的宽度"，标签、金额、标签签、差额
                  // 每一行的起点都不一样。改成四列固定网格，数字列右对齐，
                  // 竖着扫能直接比大小。
                  return (
                    <div key={label} className="wi-bench">
                      <span className="wi-bench-label">{label}</span>
                      <span className="wi-bench-value">{money(value, 4)}</span>
                      <Tag color={reached ? 'green' : 'red'} size="small">
                        {reached ? '已满足' : '未达到'}
                      </Tag>
                      <span className="wi-bench-delta">
                        {value === null
                          ? '本版快照没有这一项'
                          : basePrice >= value
                            ? `高出 ${money(basePrice - value, 4)}`
                            : `还差 ${money(value - basePrice, 4)}`}
                      </span>
                    </div>
                  )
                })}
              </div>

              {belowAuthorized || (projected.profitTotal ?? 0) < 0 ? (
                <div
                  style={{
                    marginTop: 12,
                    padding: 10,
                    borderRadius: 'var(--crm-radius-sm)',
                    background: 'var(--crm-error-soft)',
                    color: 'var(--crm-error)',
                    fontSize: 12.5,
                  }}
                >
                  红线提醒：当前均价 {money(basePrice, 4)}
                  {(projected.profitTotal ?? 0) < 0 ? ' 已经亏损' : ''}
                  {belowAuthorized ? ' 已低于你的授权底价' : ''}
                  ，提交后会转主管审批，不要承诺客户可以特批。
                </div>
              ) : (
                <div style={{ marginTop: 12, color: 'var(--crm-text-3)', fontSize: 12.5 }}>
                  当前均价未触发红线，提交审批会直接通过（以你的价格权限为准）。
                </div>
              )}

              <div style={{ display: 'flex', gap: 8, marginTop: 12 }}>
                {(['A', 'B', 'C'] as const).map((label, index) => (
                  <Button
                    key={label}
                    size="small"
                    onClick={() => {
                      const next = [...scenarios]
                      // 直接用当前均价（已保真 4 位），不再四舍五入到分
                      next[index] = basePrice
                      setScenarios(next)
                    }}
                  >
                    记为方案 {label}
                  </Button>
                ))}
              </div>
            </div>

            <div>
              <div style={{ fontWeight: 600, fontSize: 13, marginBottom: 8 }}>多维度方案对比</div>
              {/* 三个方案一个都没记时，原来照样摆一张三行横杠的表：右栏占掉一大块，
                  读起来像"数据丢了"。没记就直接说怎么记（2026-11-20 截图）。 */}
              {scenarios.every((price) => price === null) ? (
                <div style={{ color: 'var(--crm-text-3)', fontSize: 12.5, lineHeight: 1.8 }}>
                  还没记录方案。拖上面的滑杆定好价，再点「记为方案 A / B / C」，
                  这里会把几个价格并排比金额、利润和利润率。
                </div>
              ) : (
              <Table
                columns={[
                  { title: '方案', dataIndex: 'label', width: 56 },
                  {
                    title: '成交均价',
                    dataIndex: 'price',
                    className: 'cell-money',
                    render: (value: number | null) => money(value, 4),
                  },
                  {
                    title: '订单金额',
                    dataIndex: 'amount',
                    className: 'cell-money',
                    render: (value: number | null) => money(value),
                  },
                  {
                    title: '利润额',
                    dataIndex: 'profit',
                    className: 'cell-money',
                    render: (value: number | null) => (
                      <span style={{ color: value != null && value < 0 ? 'var(--crm-error)' : undefined }}>
                        {money(value)}
                      </span>
                    ),
                  },
                  {
                    title: '利润率',
                    dataIndex: 'margin',
                    render: (value: number | null) => (
                      <span style={{ color: value == null ? undefined : value < 0 ? 'var(--crm-error)' : 'var(--crm-success)' }}>
                        {percent(value)}
                      </span>
                    ),
                  },
                ]}
                dataSource={scenarios.map((price, index) => {
                  // 没记录过的方案不能按 0 元去算：原来写成 `price ?? 0`，
                  // 未记录的 B/C 会算出"订单金额 ¥0.00、利润 -¥10,000.00"，
                  // 看着像"这三个方案都在亏钱"。空方案四个字段一律 null，
                  // 表格统一显示 '-'（列渲染里 money/percent 已处理 null）。
                  if (price === null) {
                    return { label: ['A', 'B', 'C'][index], price: null, amount: null, profit: null, margin: null }
                  }
                  const quantity = baseline.quantity
                  const amount = price * quantity
                  const profit = baseline.unitCost === null ? null : (price - baseline.unitCost) * quantity
                  return {
                    label: ['A', 'B', 'C'][index],
                    price,
                    amount,
                    profit,
                    margin: profit === null ? null : amount > 0 ? profit / amount : 0,
                  }
                })}
                rowKey="label"
                pagination={false}
                size="small"
                empty=""
              />
              )}
              <div style={{ color: 'var(--crm-text-3)', fontSize: 12, marginTop: 8 }}>
                结果仅供内部测算，不要直接发给客户。
              </div>
              <Button
                size="small"
                style={{ marginTop: 8 }}
                onClick={() => {
                  setScenarios([null, null, null])
                  Toast.info('已清空方案')
                }}
              >
                清空方案
              </Button>
            </div>
          </div>
        )}
      </div>
    </>
  )
}
