import ProductAssets from './ProductAssets'
import ProductPhotoUpload, { acceptsPhoto, usePhotoAccess } from './ProductPhotoUpload'
import ProductSourceTip from './ProductSourceTip'
import { skuCodeLabel } from './skuCodeLabel'
import SkuPackingEditor from './SkuPackingEditor'
import { SkuSummary } from './SkuPhoto'
import EmptyState, { emptyTextNode } from '../../shared/components/EmptyState'
import { displayName } from '../../shared/display-name'
import { formatBeijingDateTime, formatBeijingTime } from '../../shared/beijing-time'
import { useTabLabel } from '../../shared/hooks/useTabLabel'
import { useEffect, useMemo, useState } from 'react'
import { useNavigate, useParams, useSearchParams } from 'react-router-dom'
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
import ImageGallery from '../../shared/components/ImageGallery'
import SkuImageCell from './SkuImageCell'
import SkuStatusDot from './SkuStatusDot'
import { listBusinessFiles, listBusinessFilesBatch, type FileRow } from '../../shared/api/file'
import AttachmentPanel from '../common/AttachmentPanel'
import { ProductMaterials } from '../library/SharedMaterials'
import ProductSalesCard from './ProductSalesCard'
import SectionCard from '../../shared/components/SectionCard'
import type { Sku, SkuWarehouseStock, SkuWithWarehouses } from '../../shared/types'

export default function ProductDetailPage() {
  const params = useParams()
  const navigate = useNavigate()
  const [searchParams, setSearchParams] = useSearchParams()
  const productId = Number(params.id)
  const targetSkuCode = (searchParams.get('sku') ?? '').trim()
  const requestedBundleId = Number(searchParams.get('bundle'))
  const bundleId = Number.isSafeInteger(requestedBundleId) && requestedBundleId > 0 ? requestedBundleId : undefined
  const requestedTab = searchParams.get('tab')
  const { can } = usePermissions()

  const canUploadPhoto = usePhotoAccess()
  const [imageSku, setImageSku] = useState<Sku | null>(null)
  const [packingSku, setPackingSku] = useState<Sku | null>(null)
  const [remarkSku, setRemarkSku] = useState<Sku | null>(null)

  const productQuery = useQuery({
    queryKey: ['product', productId],
    queryFn: () => getProduct(productId),
    enabled: Number.isFinite(productId),
  })
  const filesQuery = useQuery({
    queryKey: ['business-files', 'product', productId],
    queryFn: () => listBusinessFiles('product', productId),
    enabled: Boolean(productQuery.data),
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
  const defaultTab = bundleId || bundleCode || (skuQuery.data?.length && skuQuery.data.every(sku => sku.jst_bundle_code)) ? 'bundles' : 'card'
  const activeTab = (requestedTab === 'assets' && can('file:view')) || requestedTab === 'card' || requestedTab === 'skus' || requestedTab === 'bundles'
    ? requestedTab : defaultTab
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
    enabled: skuIds.length > 0 && can('file:view'),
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
          hint="可能是链接里的产品编号有误，或这条产品已从产品库移除；回产品列表重新选择即可"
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
    return value ? `${value} cm` : ''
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

  const withPhoto = (sku: Sku) => ({
    ...sku, code: skuCodeLabel(sku), product_image_url: product.jst_style_image_url,
    display_photo_id: (skuImages[sku.id]?.find(file => file.category === 'sku_display') ??
      skuImages[sku.id]?.find(file => file.category === 'real_photo'))?.id,
  })
  const regularSkus = skuQuery.isError ? [] : (skuQuery.data ?? []).filter(sku => !sku.jst_bundle_code)
  const bundleSkuCount = skuQuery.isSuccess ? skuQuery.data.length - regularSkus.length : 0
  const cardSku = regularSkus.find(sku => sku.id === targetSku?.id) ?? regularSkus[0]
  const changeTab = (tab: string, sku?: Sku) => {
    const next = new URLSearchParams(searchParams)
    next.set('tab', tab)
    if (tab !== 'bundles') next.delete('bundle')
    if (sku) next.set('sku', sku.sku_code)
    setSearchParams(next, { replace: true })
  }
  const selectCardSku = (sku: Sku) => changeTab('card', sku)
  const cartonSize = cardSku && dimsCm(cardSku.carton_length, cardSku.carton_width, cardSku.carton_height)

  const unmaintained = <span style={{ color: 'var(--crm-text-3)', fontSize: 12, fontWeight: 400 }}>未维护</span>

  const skuColumns = [
    {
      title: '产品图片',
      width: 72,
      render: (_: unknown, record: SkuWithWarehouses) => {
        const local = skuImages[record.id]?.filter(r => r.category === 'sku_display')
        if (!record.source_image_url && local?.length) return <SkuImageCell images={local} onClick={() => setImageSku(record)} />
        const image = record.source_image_url
        return image ? (
          <button type="button" className="crm-text-action sku-image-preview" onClick={() => setImageSku(record)} aria-label="查看产品图片">
            <img src={image} alt={record.name || skuCodeLabel(record)} loading="lazy" referrerPolicy="no-referrer"
              style={{ width: 44, height: 44, objectFit: 'contain', borderRadius: 6 }} />
          </button>
        ) : (
          <SkuImageCell
            canWrite={canUploadPhoto && acceptsPhoto(record, product.jst_style_code)}
            images={skuImages[record.id]?.filter(r => r.category === 'real_photo') ?? []}
            onClick={() => setImageSku(record)}
          />
        )
      },
    },
    {
      title: '产品名称',
      width: 200,
      render: (_: unknown, record: SkuWithWarehouses) => {
        const name = displayName(record.name || product.name) || '未命名产品'
        const title = record.name && record.name !== product.name ? `${displayName(product.name)} / ${displayName(record.name)}` : name
        return (
          <button
            type="button"
            className="crm-text-action"
            title={title}
            onClick={() => {
              selectCardSku(record)
            }}
          >
            {name}
          </button>
        )
      },
    },
    {
      title: '商品编码',
      width: 104,
      render: (_: unknown, record: SkuWithWarehouses) => (
        <span style={{ fontVariantNumeric: 'tabular-nums' }}>{skuCodeLabel(record)}</span>
      ),
    },
    {
      title: '状态',
      width: 78,
      render: (_: unknown, record: SkuWithWarehouses) => <SkuStatusDot sku={record} />,
    },
    {
      title: '颜色及规格',
      dataIndex: 'specification',
      render: (value: string | null) => value?.trim() || unmaintained,
      width: 110,
    },
    {
      title: '单件净重',
      width: 90,
      render: (_: unknown, record: SkuWithWarehouses) => {
        const netWeight = record.unit_net_weight
        return <span style={{ fontVariantNumeric: 'tabular-nums' }}>{netWeight == null ? unmaintained : `${netWeight} kg`}</span>
      },
    },
    {
      title: '内箱箱规',
      className: 'sku-size-cell',
      width: 126,
      render: (_: unknown, row: SkuWithWarehouses) => dimsLabel(row.bulk_length, row.bulk_width, row.bulk_height) || unmaintained,
    },
    {
      title: '外箱箱规',
      className: 'sku-size-cell',
      width: 126,
      render: (_: unknown, row: SkuWithWarehouses) => dimsLabel(row.carton_length, row.carton_width, row.carton_height) || unmaintained,
    },
    {
      title: '装箱数',
      width: 82,
      render: (_: unknown, row: SkuWithWarehouses) => row.carton_qty ?? unmaintained,
    },
    {
      title: '单位',
      dataIndex: 'unit',
      width: 60,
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
      width: 118,
      render: (_: unknown, record: SkuWithWarehouses) => (
        <span style={{ fontSize: 12, color: 'var(--crm-text-2)', fontVariantNumeric: 'tabular-nums' }}>{latestStockTime(record)}</span>
      ),
    },
    {
      title: '聚水潭备注',
      width: 170,
      render: (_: unknown, record: SkuWithWarehouses) => record.jst_remark?.trim() ? (
        <button
          type="button"
          className="product-sku-remark"
          aria-label={`查看商品 ${skuCodeLabel(record)} 的完整聚水潭备注`}
          onClick={() => setRemarkSku(record)}
        >
          <span>{record.jst_remark}</span>
        </button>
      ) : null,
    },
    ...(can('product:manage') ? [{
      title: 'CRM 维护',
      width: 100,
      render: (_: unknown, record: SkuWithWarehouses) => (
        <Button theme="borderless" size="small" onClick={() => setPackingSku(record)}>编辑</Button>
      ),
    }] : []),
  ]

  return (
    <div className="page-container">
      <DetailHeader
        style={{ flex: '0 0 auto' }}
        title={displayName(product.display_name || product.name)}
        meta={
          <>
            {skuQuery.isSuccess && <span>规格 SKU：{regularSkus.length}</span>}
            {bundleSkuCount > 0 && <span>套装 SKU：{bundleSkuCount}</span>}
            <span>创建时间：{formatBeijingTime(product.created_at)}</span>
          </>
        }
      />

      <div className="product-detail-body">
      <Tabs type="line" activeKey={activeTab} onChange={tab => changeTab(tab)}>
      <Tabs.TabPane tab="产品信息卡" itemKey="card">
        {skuQuery.isError ? (
          <EmptyState title="产品规格读取失败" action={<Button onClick={() => void skuQuery.refetch()}>重试</Button>} />
        ) : skuQuery.isLoading ? <div role="status">正在读取产品规格…</div> : null}
        {(skuQuery.isError || !skuQuery.isLoading) && (
          <ProductSalesCard
            product={product}
            skus={regularSkus}
            sku={cardSku}
            displayPhotoId={cardSku && can('file:view') ? skuImages[cardSku.id]?.find(r => r.category === 'sku_display')?.id : undefined}
            cartonSize={cartonSize ? `${cartonSize} cm` : undefined}
            onSkuChange={id => {
              const sku = regularSkus.find(item => item.id === id)
              if (sku) selectCardSku(sku)
            }}
            onImages={setImageSku}
          />
        )}
      </Tabs.TabPane>
      <Tabs.TabPane tab="规格 SKU" itemKey="skus">
      <SectionCard
        title="规格 SKU"
      >
        <div style={{ color: 'var(--crm-text-2)', fontSize: 13, marginBottom: 12 }}>
          CRM 维护内箱箱规、外箱箱规和装箱数。聚水潭同步字段只读 <ProductSourceTip />
        </div>
        {packingSku && <SkuPackingEditor sku={withPhoto(packingSku)} close={() => setPackingSku(null)} />}
        <Table<SkuWithWarehouses>
          className="product-sku-table"
          columns={skuColumns}
          dataSource={regularSkus}
          loading={skuQuery.isLoading}
          rowKey="id"
          rowClassName={(record: SkuWithWarehouses) => record.sku_code === targetSkuCode ? 'product-sku-row-target' : ''}
          pagination={false}
          empty={emptyTextNode(skuQuery, bundleSkuCount > 0 ? '该产品仅有套装，请查看「组合套装」' : '暂无已同步 SKU')}
          scroll={{ x: skuColumns.reduce((width, column) => width + column.width, 0) }}
        />
      </SectionCard>

      </Tabs.TabPane>
      <Tabs.TabPane tab="组合套装" itemKey="bundles">
        <ProductBundlesPanel productId={productId} bundleId={bundleId} onImages={setImageSku} />
      </Tabs.TabPane>
      {can('file:view') && <Tabs.TabPane tab="数字资产" itemKey="assets">
        {activeTab === 'assets' && <ProductAssets key={productId} productId={productId}/>}
      </Tabs.TabPane>}
    </Tabs>

      {Boolean(filesQuery.data?.length) && (
        <SectionCard key={productId} title="资料附件">
          <div style={{ overflowX: 'auto' }}>
            <AttachmentPanel businessType="product" businessId={productId} readOnly compact />
          </div>
        </SectionCard>
      )}

      {activeTab === 'card' && !skuQuery.isLoading && (
        <SectionCard>
          <ProductMaterials key={`${product.id}:${cardSku?.id ?? 'all'}`} product={product.id} sku={cardSku?.id}
            skuLabel={cardSku ? skuCodeLabel(cardSku) : undefined} styleLabel={product.jst_style_code || product.name} />
        </SectionCard>
      )}
      </div>

      <Modal
        title="聚水潭备注"
        visible={remarkSku !== null}
        onCancel={() => setRemarkSku(null)}
        footer={null}
        width="min(520px, calc(100vw - 32px))"
      >
        {remarkSku && <SkuSummary item={withPhoto(remarkSku)} />}
        <div className="product-sku-remark-full">{remarkSku?.jst_remark}</div>
      </Modal>

      {/* SKU 图片弹窗：产品挂主图/系列图，SKU 挂各型号实拍图（2026-10-10 主人拍板 B）。
          SKU 行可能很多，所以这一级用弹窗而不是常驻区块。 */}
      <Modal
        title={imageSku ? `${skuCodeLabel(imageSku)} · ${imageSku.name || "商品图片"}` : '图片'}
        visible={imageSku !== null}
        onCancel={() => setImageSku(null)}
        footer={null}
        width="min(620px, 94vw)"
        bodyStyle={{ padding: 16, maxHeight: '70vh', overflow: 'auto' }}
      >
        {imageSku && (
          <>
            {canUploadPhoto && acceptsPhoto(imageSku, product.jst_style_code) &&
              <ProductPhotoUpload key={imageSku.id} sku={imageSku} close={() => setImageSku(null)} />}
            {skuImages[imageSku.id]?.some(r => r.category === 'sku_display') &&
              <ImageGallery businessType="sku" businessId={imageSku.id} category="sku_display" readOnly />}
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
