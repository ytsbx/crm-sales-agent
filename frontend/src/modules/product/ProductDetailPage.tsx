import EmptyState, { emptyTextNode } from '../../shared/components/EmptyState'
import { displayName } from '../../shared/display-name'
import { formatBeijingDateTime, formatBeijingTime } from '../../shared/beijing-time'
import { useTabLabel } from '../../shared/hooks/useTabLabel'
import { useEffect, useMemo, useState } from 'react'
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import {
  Button,
  Modal,
  Table,
  Tabs,
} from '@douyinfe/semi-ui'

import { ApiError } from '../../shared/api/client'
import { getProduct, listProductSkus } from '../../shared/api/product'
import { usePermissions } from '../../shared/hooks/permissions'
import DetailHeader from '../../shared/components/DetailHeader'
import ProductBundlesPanel from './ProductBundlesPanel'
import AttachmentPanel from '../common/AttachmentPanel'
import ImageGallery from '../../shared/components/ImageGallery'
import SkuImageCell from './SkuImageCell'
import { listBusinessFilesBatch, type FileRow } from '../../shared/api/file'
import ProductSalesCard from './ProductSalesCard'
import SectionCard from '../../shared/components/SectionCard'
import type { Sku, SkuWarehouseStock, SkuWithWarehouses } from '../../shared/types'
import './sku-editor.css'

export default function ProductDetailPage() {
  const params = useParams()
  const navigate = useNavigate()
  const [searchParams] = useSearchParams()
  const productId = Number(params.id)
  const targetSkuCode = (searchParams.get('sku') ?? '').trim()
  const { can } = usePermissions()

  const [productTab, setProductTab] = useState<{ target: string; tab: string }>()
  const [imageSku, setImageSku] = useState<Sku | null>(null)
  const [cardSelection, setCardSelection] = useState<{ target: string; id: number }>()

  const productQuery = useQuery({
    queryKey: ['product', productId],
    queryFn: () => getProduct(productId),
    enabled: Number.isFinite(productId),
  })
  // 页签标题用产品名，而不是所有产品都叫「产品详情」
  useTabLabel(productQuery.data?.display_name || productQuery.data?.name)
  const skuQuery = useQuery({
    queryKey: ['product-skus', productId],
    queryFn: () => listProductSkus(productId),
    enabled: Number.isFinite(productId),
  })
  const targetSku = useMemo(
    () => (skuQuery.data ?? []).find((sku) => sku.sku_code === targetSkuCode),
    [skuQuery.data, targetSkuCode],
  )
  const bundleCode = targetSku?.jst_bundle_code ? targetSku.sku_code : undefined
  const defaultTab = bundleCode || (skuQuery.data?.length && skuQuery.data.every(sku => sku.jst_bundle_code)) ? 'bundles' : 'card'
  const activeTab = productTab?.target === targetSkuCode ? productTab.tab : defaultTab
  useEffect(() => {
    if (!bundleCode || activeTab !== 'bundles') return
    const timer = window.setTimeout(() => {
      const selector = `.bundle-card[data-bundle-code="${CSS.escape(bundleCode)}"]`
      const row = document.querySelector<HTMLElement>(selector)
      row?.scrollIntoView({ behavior: 'smooth', block: 'center' })
      row?.classList.add('product-sku-row-target')
    }, 80)
    return () => window.clearTimeout(timer)
  }, [bundleCode, activeTab])

  // SKU 列表要显示缩略图。**用批量接口一次取**：逐行调就是 N+1，
  // 一个产品有几个型号就发几个请求（见 `listBusinessFilesBatch` 的注释）。
  const skuIds = (skuQuery.data ?? []).map((s) => s.id)
  const skuImagesQuery = useQuery({
    queryKey: ['sku-images', skuIds.join(',')],
    queryFn: () => listBusinessFilesBatch('sku', skuIds),
    enabled: skuIds.length > 0,
  })
  //: sku_id -> 图片附件（只留 mime 是 image/ 的；资料类不算"图片"）
  const skuImages = useMemo(() => {
    const out: Record<number, FileRow[]> = {}
    for (const [key, rows] of Object.entries(skuImagesQuery.data ?? {})) {
      const imgs = (rows ?? []).filter((r) => (r.mime_type ?? '').toLowerCase().startsWith('image/'))
      if (imgs.length > 0) out[Number(key)] = imgs
    }
    return out
  }, [skuImagesQuery.data])

  const product = productQuery.data
  if (productQuery.isLoading) return <div className="page-container">加载中…</div>
  const productMissing = productQuery.error instanceof ApiError && productQuery.error.status === 404
  if (productQuery.isError && !productMissing) {
    return (
      <div className="page-container">
        <EmptyState
          title="产品详情加载失败"
          hint={productQuery.error.message}
          action={<Button loading={productQuery.isFetching} onClick={() => void productQuery.refetch()}>重新加载</Button>}
        />
      </div>
    )
  }
  /* 原来这里是一行裸字「产品不存在」，占着整页白底 —— 链接失效/产品被删时
     用户会以为页面崩了（2026-11-20 巡检）。改成统一空态：图标 + 说清原因 + 回列表。 */
  if (productMissing || !product) {
    return (
      <div className="page-container">
        <EmptyState
          title="产品不存在或已下线"
          hint="可能是链接里的产品编号有误，或这条产品已从产品库移除；回产品列表重新选择即可。"
        />
        <div style={{ display: 'flex', justifyContent: 'center', paddingBottom: 24 }}>
          <Button type="primary" theme="solid" onClick={() => navigate('/products')}>返回产品列表</Button>
        </div>
      </div>
    )
  }

  /* 列表只读展示也按 cm；数据库里的 mm 不在这里改。 */
  const cmNumber = (value: number | null | undefined) =>
    value == null ? '' : String(Number((value / 10).toFixed(2)))
  const dimsCm = (l: number | null | undefined, w: number | null | undefined, h: number | null | undefined) =>
    [l, w, h].every((value) => value == null)
      ? ''
      : `${cmNumber(l) || '-'}×${cmNumber(w) || '-'}×${cmNumber(h) || '-'}`
  const dimsLabel = (l: number | null | undefined, w: number | null | undefined, h: number | null | undefined) => {
    const value = dimsCm(l, w, h)
    return value ? `${value} cm` : '未维护'
  }
  const qtyText = (value: string) => value.replace(/(\.\d*?)0+$/, '$1').replace(/\.$/, '')
  const stockLabel = (stock?: SkuWarehouseStock) => {
    if (!stock) return '待同步'
    if (stock.qty != null) return qtyText(stock.qty)
    return !stock.synced_at ? (stock.sync_status === 'failed' ? '同步失败' : '待同步') : '无记录'
  }
  const latestStockTime = (record: SkuWithWarehouses) => {
    const values = Object.values(record.warehouses ?? {})
      .flatMap((stock) => [stock.source_modified_at, stock.synced_at])
      .filter((value): value is string => Boolean(value))
    if (!values.length) return '尚未同步'
    const latest = values.reduce((a, b) => new Date(a).getTime() > new Date(b).getTime() ? a : b)
    return formatBeijingDateTime(latest)
  }

  const regularSkus = skuQuery.isError ? [] : (skuQuery.data ?? []).filter(sku => !sku.jst_bundle_code)
  const selectedSkuId = cardSelection?.target === targetSkuCode ? cardSelection.id : targetSku?.id
  const cardSku = regularSkus.find(sku => sku.id === selectedSkuId) ?? regularSkus[0]
  const cartonSize = cardSku && dimsCm(cardSku.carton_length, cardSku.carton_width, cardSku.carton_height)
  const innerCartonSize = cardSku && dimsCm(cardSku.bulk_length, cardSku.bulk_width, cardSku.bulk_height)

  const skuColumns = [
    {
      title: '产品图片',
      width: 72,
      render: (_: unknown, record: SkuWithWarehouses) => {
        const image = record.source_image_url || product.source_image_url
        return image ? (
          <button type="button" className="crm-text-action" onClick={() => setImageSku(record)} aria-label="查看产品图片">
            <img src={image} alt={record.name || record.sku_code} loading="lazy" referrerPolicy="no-referrer"
              style={{ width: 44, height: 44, objectFit: 'contain', borderRadius: 6 }} />
          </button>
        ) : (
          <SkuImageCell
            images={skuImages[record.id] ?? []}
            onClick={() => setImageSku(record)}
          />
        )
      },
    },
    {
      title: '产品名称',
      width: 200,
      ellipsis: true,
      render: (_: unknown, record: SkuWithWarehouses) => {
        const name = displayName(record.name || product.name) || '未命名产品'
        const title = record.name && record.name !== product.name ? `${displayName(product.name)} / ${displayName(record.name)}` : name
        return <span title={title}>{name}</span>
      },
    },
    {
      title: '产品编码',
      width: 104,
      ellipsis: true,
      render: (_: unknown, record: SkuWithWarehouses) => (
        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 5, whiteSpace: 'nowrap' }}>
          <span style={{ fontVariantNumeric: 'tabular-nums' }}>{record.sku_code}</span>
          {record.status !== 'active' && <span style={{ fontSize: 10.5, color: 'var(--crm-text-3)' }}>不可用</span>}
        </div>
      ),
    },
    {
      title: '产品内箱箱规',
      width: 112,
      render: (_: unknown, record: SkuWithWarehouses) => (
        <span style={{ fontVariantNumeric: 'tabular-nums', color: record.bulk_length == null && record.bulk_width == null && record.bulk_height == null ? 'var(--crm-text-3)' : 'var(--crm-text-1)' }}>
          {dimsLabel(record.bulk_length, record.bulk_width, record.bulk_height)}
        </span>
      ),
    },
    {
      title: '重量',
      width: 74,
      render: (_: unknown, record: SkuWithWarehouses) => (
        <span style={{ fontVariantNumeric: 'tabular-nums' }}>{record.weight == null ? '—' : `${record.weight} kg`}</span>
      ),
    },
    {
      title: '外箱箱规',
      width: 112,
      render: (_: unknown, record: SkuWithWarehouses) => (
        <span style={{ fontVariantNumeric: 'tabular-nums', color: record.carton_length == null && record.carton_width == null && record.carton_height == null ? 'var(--crm-text-3)' : 'var(--crm-text-1)' }}>
          {dimsLabel(record.carton_length, record.carton_width, record.carton_height)}
        </span>
      ),
    },
    {
      title: '装箱数',
      width: 82,
      render: (_: unknown, record: SkuWithWarehouses) => (
        <span style={{ fontVariantNumeric: 'tabular-nums' }}>{record.carton_qty == null ? '—' : `${record.carton_qty} 个/箱`}</span>
      ),
    },
    {
      title: '山东仓库',
      width: 86,
      render: (_: unknown, record: SkuWithWarehouses) => {
        const stock = record.warehouses?.['13673110']
        return <span style={{ fontWeight: 600, fontVariantNumeric: 'tabular-nums', color: stock?.qty == null ? 'var(--crm-text-3)' : 'var(--crm-text-1)' }}>{stockLabel(stock)}</span>
      },
    },
    {
      title: '金华仓库库存',
      width: 102,
      render: (_: unknown, record: SkuWithWarehouses) => {
        const stock = record.warehouses?.['13708115']
        return <span style={{ fontWeight: 600, fontVariantNumeric: 'tabular-nums', color: stock?.qty == null ? 'var(--crm-text-3)' : 'var(--crm-text-1)' }}>{stockLabel(stock)}</span>
      },
    },
    {
      title: '库存更新时间',
      width: 108,
      render: (_: unknown, record: SkuWithWarehouses) => (
        <span style={{ fontSize: 12, color: 'var(--crm-text-2)', fontVariantNumeric: 'tabular-nums' }}>{latestStockTime(record)}</span>
      ),
    },
    {
      title: '操作',
      width: 140,
      fixed: 'right' as const,
      render: (_: unknown, record: SkuWithWarehouses) => (
        <span className="product-row-actions">
          <button type="button" className="crm-text-action" onClick={() => { setCardSelection({ target: targetSkuCode, id: record.id }); setProductTab({ target: targetSkuCode, tab: 'card' }) }}>查看资料</button>
          <button type="button" className="crm-text-action" onClick={() => setImageSku(record)}>图片</button>
        </span>
      ),
    },
  ]

  return (
    <div className="page-container">
      <DetailHeader
        style={{ flex: '0 0 auto' }}
        title={displayName(product.display_name || product.name)}
        meta={
          <>
            <span>SKU 数：{product.sku_count}</span>
            <span>创建时间：{formatBeijingTime(product.created_at)}</span>
          </>
        }
      >
        <Link to={`/prices?tab=${can('price:manage') ? 'costs' : 'business-prices'}`}>
          {can('price:manage') ? '前往价格中心维护成本与售价' : '前往价格中心查看出厂价与建议零售价'}
        </Link>
      </DetailHeader>

      <Tabs type="line" activeKey={activeTab} onChange={tab => setProductTab({ target: targetSkuCode, tab })}>
      <Tabs.TabPane tab="产品信息卡" itemKey="card">
        {skuQuery.isError ? (
          <EmptyState title="产品规格读取失败" action={<Button onClick={() => void skuQuery.refetch()}>重试</Button>} />
        ) : skuQuery.isLoading ? <div role="status">正在读取产品规格…</div> : (
          <ProductSalesCard
            product={product}
            skus={regularSkus}
            sku={cardSku}
            cartonSize={cartonSize ? `${cartonSize} cm` : undefined}
            innerCartonSize={innerCartonSize ? `${innerCartonSize} cm` : undefined}
            onSkuChange={id => setCardSelection({ target: targetSkuCode, id })}
            onImages={setImageSku}
          />
        )}
      </Tabs.TabPane>
      <Tabs.TabPane tab="规格 SKU" itemKey="skus">
      <SectionCard
        title="规格 SKU"
      >
        <Table<SkuWithWarehouses>
          className="product-sku-table"
          columns={skuColumns}
          dataSource={regularSkus}
          loading={skuQuery.isLoading}
          rowKey="id"
          rowClassName={(record: SkuWithWarehouses) => record.sku_code === targetSkuCode ? 'product-sku-row-target' : ''}
          pagination={false}
          empty={emptyTextNode(skuQuery, '暂无已同步 SKU')}
          // 与上面各列 width **之和一致**（1192）。1600 窗口可整表放下；
          // 更窄的窗口横向滚动，操作列固定在右侧。
          scroll={{ x: 1192 }}
        />
      </SectionCard>

      </Tabs.TabPane>
      <Tabs.TabPane tab="组合套装" itemKey="bundles">
        <ProductBundlesPanel productId={productId} onImages={setImageSku} />
      </Tabs.TabPane>
      <Tabs.TabPane tab="图片资料" itemKey="images">
      <SectionCard title="产品资料与图片">
        {(product.short_name || product.remark) && <dl className="sku-readonly-details">
          {product.short_name && <div><dt>简称</dt><dd>{product.short_name}</dd></div>}
          {product.remark && <div><dt>备注</dt><dd>{product.remark}</dd></div>}
        </dl>}
        {product.source_image_url && <div style={{ marginBottom: 16 }}>
          <h3>聚水潭产品图片</h3>
          <img src={product.source_image_url} alt={product.name} loading="lazy" referrerPolicy="no-referrer"
            style={{ maxWidth: '100%', maxHeight: 240, objectFit: 'contain' }} />
        </div>}
        <AttachmentPanel
          businessType="product"
          businessId={productId}
          readOnly
        />
      </SectionCard>

      </Tabs.TabPane>
      </Tabs>

      {/* SKU 图片弹窗：产品挂主图/系列图，SKU 挂各型号实拍图（2026-10-10 主人拍板 B）。
          SKU 行可能很多，所以这一级用弹窗而不是常驻区块。 */}
      <Modal
        title={imageSku ? `图片：${imageSku.sku_code}` : '图片'}
        visible={imageSku !== null}
        onCancel={() => setImageSku(null)}
        footer={null}
        width={900}
        bodyStyle={{ padding: 16 }}
      >
        {imageSku && (
          <>
            <h3>产品实拍图</h3>
            <ImageGallery
              businessType="sku"
              businessId={imageSku.id}
              category="real_photo"
              readOnly
              externalImageUrl={imageSku.source_image_url ?? undefined}
            />
            <h3>包装图片</h3>
            <ImageGallery businessType="sku" businessId={imageSku.id} category="packaging_photo" readOnly />
          </>
        )}
      </Modal>
    </div>
  )
}
