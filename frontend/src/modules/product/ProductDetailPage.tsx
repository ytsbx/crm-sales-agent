import EmptyState, { emptyTextNode } from '../../shared/components/EmptyState'
import { displayName } from '../../shared/display-name'
import { formatBeijingDateTime, formatBeijingTime } from '../../shared/beijing-time'
import { useTabLabel } from '../../shared/hooks/useTabLabel'
import { useEffect, useMemo, useState } from 'react'
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  Button,
  Input,
  Modal,
  Popconfirm,
  Table,
  Tabs,
  Toast,
} from '@douyinfe/semi-ui'

import { ApiError } from '../../shared/api/client'
import { auditFieldLabel } from '../../shared/audit-labels'
import {
  createSku,
  deleteProduct,
  disableSku,
  enableSku,
  getProduct,
  listProductSkus,
  updateProduct,
  updateSku,
  type ProductPayload,
  type SkuPayload,
} from '../../shared/api/product'
import { usePermissions } from '../../shared/hooks/permissions'
import DetailHeader from '../../shared/components/DetailHeader'
import ProductBundlesPanel from './ProductBundlesPanel'
import AttachmentPanel from '../common/AttachmentPanel'
import ImageGallery from '../../shared/components/ImageGallery'
import SkuImageCell from './SkuImageCell'
import SkuPackingCostField, { type PackingCostDraft } from './SkuPackingCostField'
import PendingImagePicker from './PendingImagePicker'
import { listBusinessFilesBatch, uploadFile, type FileRow } from '../../shared/api/file'
import { updateSkuPackingCost } from '../../shared/api/pricing'
import SectionCard from '../../shared/components/SectionCard'
import type { Product, Sku, SkuWarehouseStock, SkuWithWarehouses } from '../../shared/types'
import FormLabel from '../../shared/components/FormLabel'

/** SKU 表单用字符串保存，提交时再转数字——避免半成品输入被强转成 NaN。 */
interface SkuForm {
  bulk_length: string
  bulk_width: string
  bulk_height: string
  bulk_gross_weight: string

  sku_code: string
  /** SKU 名称：选填。规格是参数（60L 600×400×400mm），名称是给人看的一句话。 */
  name: string
  specification: string
  /** 一档回写（2026-12-09）：SKU 图片 URL，改了就回写聚水潭 sku_pic。 */
  source_image_url: string
  weight: string
  carton_qty: string
  unit_package_volume: string
  carton_length: string
  carton_width: string
  carton_height: string
  moq: string
  unit: string
}

const EMPTY_SKU: SkuForm = {
  sku_code: '',
  name: '',
  specification: '',
  source_image_url: '',
  weight: '',
  carton_qty: '',
  unit_package_volume: '',
  carton_length: '',
  carton_width: '',
  carton_height: '',
  bulk_length: '',
  bulk_width: '',
  bulk_height: '',
  bulk_gross_weight: '',
  moq: '',
  unit: '个',
}

/** Q6 决策3：数值字段提交**原样字符串**（精确留档），不再经 JS Number 读回丢分。
    空串→null；非法文本交后端 parse_numeric_field 明确报错（旧 toNumber 会静默变 null 抹数据）。 */
const toExactNumeric = (value: string): string | null => {
  const trimmed = value.trim()
  return trimmed ? trimmed : null
}

/** 箱规两组在界面统一按 cm 录入/展示，数据库仍存 mm。 */
const BOX_CM_FIELDS = [
  'bulk_length', 'bulk_width', 'bulk_height',
  'carton_length', 'carton_width', 'carton_height',
] as const

const cmFromMm = (value: unknown): string => {
  if (value == null || value === '') return ''
  const numeric = Number(value)
  return Number.isFinite(numeric) ? String(Number((numeric / 10).toFixed(3))) : String(value)
}

const mmFromCm = (value: string): string | null => {
  const trimmed = value.trim()
  if (!trimmed) return null
  const numeric = Number(trimmed)
  return Number.isFinite(numeric) ? String(Number((numeric * 10).toFixed(3))) : trimmed
}

function productFormFrom(product: Product): ProductPayload {
  return {
    name: product.name,
    short_name: product.short_name ?? null,
    remark: product.remark ?? null,
    source_image_url: product.source_image_url ?? null,
  }
}

function skuFormFrom(sku: Sku): SkuForm {
  return {
    sku_code: sku.sku_code,
    name: sku.name ?? '',
    specification: sku.specification ?? '',
    source_image_url: sku.source_image_url ?? '',
    weight: String(sku.weight ?? ''),
    carton_qty: String(sku.carton_qty ?? ''),
    unit_package_volume: String(sku.unit_package_volume ?? ''),
    carton_length: cmFromMm(sku.carton_length),
    carton_width: cmFromMm(sku.carton_width),
    carton_height: cmFromMm(sku.carton_height),
    bulk_length: cmFromMm(sku.bulk_length),
    bulk_width: cmFromMm(sku.bulk_width),
    bulk_height: cmFromMm(sku.bulk_height),
    bulk_gross_weight: String(sku.bulk_gross_weight ?? ''),
    moq: String(sku.moq ?? ''),
    unit: sku.unit?.trim() || '个',
  }
}

function skuPayload(form: SkuForm): SkuPayload {
  return {
    sku_code: form.sku_code.trim() || undefined,
    name: form.name.trim() || null,
    specification: form.specification || null,
    source_image_url: form.source_image_url.trim() || null,
    weight: toExactNumeric(form.weight),
    carton_qty: toExactNumeric(form.carton_qty),
    unit_package_volume: toExactNumeric(form.unit_package_volume),
    carton_length: mmFromCm(form.carton_length),
    carton_width: mmFromCm(form.carton_width),
    carton_height: mmFromCm(form.carton_height),
    bulk_length: mmFromCm(form.bulk_length),
    bulk_width: mmFromCm(form.bulk_width),
    bulk_height: mmFromCm(form.bulk_height),
    bulk_gross_weight: toExactNumeric(form.bulk_gross_weight),
    moq: toExactNumeric(form.moq),
    unit: form.unit.trim() || '个',
  }
}

function editedFields<T extends object>(form: T, original: T): (keyof T)[] {
  return (Object.keys(form) as (keyof T)[]).filter((key) => form[key] !== original[key])
}

function patchFrom<T extends object>(
  keys: (keyof T)[],
  changes: T,
  original: Partial<T>,
  expectedOverrides?: Record<string, string | null>,
): Partial<T> & { expected_fields: Record<string, string | null> } {
  return {
    ...Object.fromEntries(keys.map((key) => [key, changes[key]])),
    expected_fields: Object.fromEntries(keys.map((key) => {
      const override = expectedOverrides?.[String(key)]
      if (override !== undefined) return [key, override]
      return [key, original[key] == null ? null : String(original[key])]
    })),
  } as Partial<T> & { expected_fields: Record<string, string | null> }
}

function reviewFields<T extends object>(mine: T, original: T, latest: T, kind: 'product' | 'sku') {
  return editedFields(mine, original)
    .filter((key) => latest[key] !== original[key])
    .map((key) => ({
      label: auditFieldLabel(kind, String(key)) ?? '资料',
      latest: String(latest[key] || '空'),
    }))
}

export default function ProductDetailPage() {
  const params = useParams()
  const navigate = useNavigate()
  const [searchParams] = useSearchParams()
  const productId = Number(params.id)
  const targetSkuCode = (searchParams.get('sku') ?? '').trim()
  const queryClient = useQueryClient()
  const { can } = usePermissions()
  const canManage = can('product:manage')

  const [editVisible, setEditVisible] = useState(false)
  const [productForm, setProductForm] = useState<ProductPayload>({ name: '' })
  const [editingProduct, setEditingProduct] = useState<Product | null>(null)
  const [editReview, setEditReview] = useState<{ label: string; latest: string }[] | null>(null)
  const [skuVisible, setSkuVisible] = useState(false)
  const [productTab, setProductTab] = useState<string | undefined>()
  //: 正在给哪个 SKU 管图片（null = 弹窗关闭）。产品/SKU 两级都要图片，
  //: 产品那一节常驻在页面里，SKU 这一级用弹窗——SKU 可能有很多行，
  //: 每行都铺一块图片墙会把列表撑得没法看。
  const [imageSku, setImageSku] = useState<Sku | null>(null)
  //: **新建 SKU 时暂存的图片**：此刻 SKU 还没有 id，没法直接挂，
  //: 所以先把 File 留在内存里，点保存时"先建 SKU、拿到 id 再逐张上传"。
  const [pendingImages, setPendingImages] = useState<File[]>([])
  const [editingSku, setEditingSku] = useState<Sku | null>(null)
  const [skuForm, setSkuForm] = useState<SkuForm>(EMPTY_SKU)
  /** 成本不放进 SkuForm：它不走产品 payload，单独走价格中心接口，避免被产品权限顺带改掉。 */
  const [packingCostDraft, setPackingCostDraft] = useState<PackingCostDraft>({
    value: '', original: null, ready: true,
  })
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
  useEffect(() => {
    if (!targetSku) return
    // 单品切「规格 SKU」，组合装切「组合套装」——两者不在同一个页签里。
    // 从前这里一律切 skus，点组合装进来只会在空表里找不到目标。
    const bundle = Boolean(targetSku.jst_bundle_code)
    setProductTab(bundle ? 'bundles' : 'skus')
    const timer = window.setTimeout(() => {
      const selector = bundle
        ? `.bundle-card[data-bundle-code="${targetSku.sku_code}"]`
        : `.product-sku-table [data-row-key="${targetSku.id}"]`
      const row = document.querySelector<HTMLElement>(selector)
      row?.scrollIntoView({ behavior: 'smooth', block: 'center' })
      row?.classList.add('product-sku-row-target')
    }, 80)
    return () => window.clearTimeout(timer)
  }, [targetSku?.id])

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

  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ['product', productId] })
    void queryClient.invalidateQueries({ queryKey: ['product-skus', productId] })
    void queryClient.invalidateQueries({ queryKey: ['product-bundles'] })
    void queryClient.invalidateQueries({ queryKey: ['products'] })
  }

  const updateMutation = useMutation({
    mutationFn: (payload: Parameters<typeof updateProduct>[1]) => updateProduct(productId, payload),
    onSuccess: () => {
      Toast.success('产品资料已保存')
      setEditVisible(false)
      refresh()
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  const skuMutation = useMutation({
    mutationFn: async (input: {
      payload: SkuPayload | null
      packingCost: { value: string | null; expected: string | null } | null
    }) => {
      const { payload, packingCost } = input
      let skuId: number
      let uploaded = 0
      const failed: string[] = []
      if (editingSku) {
        skuId = editingSku.id
        // 只改装箱人工成本时 payload 为 null，不必为了写成本空跑一次 SKU 更新。
        if (payload) await updateSku(skuId, payload)
      } else {
        if (!payload) throw new Error('新建 SKU 缺少基础资料')
        const created = await createSku(productId, payload)
        const createdId = (created as { id?: number })?.id
        if (!createdId) {
          throw new Error('SKU 已创建，但接口没返回 id，图片和人工成本未能保存')
        }
        skuId = createdId
        // 图片逐张上传。**一张失败不影响其它张**：把失败的名字收集起来，最后一起提示，
        // 并把 SKU 建成的结果保住（不因为图片失败把它回滚成"没创建"）。
        for (const file of pendingImages) {
          try {
            await uploadFile(file, { businessType: 'sku', businessId: skuId })
          } catch {
            failed.push(file.name)
          }
        }
        uploaded = pendingImages.length - failed.length
      }
      // 成本单独走价格中心接口，产品接口不接触金额。
      // 失败不回滚 SKU：SKU 已经落库，这里把错误带回 onSuccess，提示用户补维护。
      let costError: string | undefined
      if (packingCost) {
        try {
          await updateSkuPackingCost(skuId, packingCost.value, packingCost.expected)
        } catch (error) {
          costError = error instanceof Error ? error.message : '未知错误'
        }
      }
      return { skuId, uploaded, failed, costError }
    },
    onSuccess: (res) => {
      if (res.costError) {
        const imageNote = res.failed.length > 0
          ? `；另有 ${res.failed.length} 张图片没传上（${res.failed.join('、')}）`
          : ''
        Toast.warning(`SKU 已保存，但装箱额外人工成本没保存：${res.costError}${imageNote}`)
      } else if (editingSku) {
        Toast.success('SKU 已保存')
      } else if (res.failed.length > 0) {
        Toast.warning(`SKU 已创建；有 ${res.failed.length} 张图片没传上（${res.failed.join('、')}），可在列表「图片」列补传`)
      } else if (res.uploaded > 0) {
        Toast.success(`SKU 已创建，${res.uploaded} 张图片已上传`)
      } else {
        Toast.success('SKU 已创建')
      }
      setSkuVisible(false)
      setEditingSku(null)
      setSkuForm(EMPTY_SKU)
      setPackingCostDraft({ value: '', original: null, ready: true })
      setPendingImages([])
      refresh()
      void queryClient.invalidateQueries({ queryKey: ['sku-packing-cost', res.skuId] })
      // 新 SKU 的图片要立刻显示：批量查询的 key 里含 skuIds，列表刷新后
      // key 变了会自然重取；这里再显式失效一次，避免时序上先渲染旧 key。
      void queryClient.invalidateQueries({ queryKey: ['sku-images'] })
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  const reviewMutation = useMutation({
    mutationFn: async (kind: 'product' | 'sku') => {
      if (kind === 'product') return { kind, record: await getProduct(productId) } as const
      const sku = (await listProductSkus(productId)).find(({ id }) => id === editingSku?.id)
      if (!sku) throw new Error('这条 SKU 已移除，请关闭窗口后刷新列表。')
      return { kind, record: sku } as const
    },
    onSuccess: (result) => {
      if (result.kind === 'product' && editingProduct) {
        const original = productFormFrom(editingProduct)
        const latest = productFormFrom(result.record)
        setEditReview(reviewFields(productForm, original, latest, 'product'))
        setProductForm({ ...latest, ...Object.fromEntries(editedFields(productForm, original).map((key) => [key, productForm[key]])) })
        setEditingProduct(result.record)
        updateMutation.reset()
      }
      if (result.kind === 'sku' && editingSku) {
        const original = skuFormFrom(editingSku)
        const latest = skuFormFrom(result.record)
        setEditReview(reviewFields(skuForm, original, latest, 'sku'))
        setSkuForm({ ...latest, ...Object.fromEntries(editedFields(skuForm, original).map((key) => [key, skuForm[key]])) })
        setEditingSku(result.record)
        skuMutation.reset()
      }
    },
    onError: (error: Error) => Toast.error(error.message),
  })
  const conflictMessage = (error: Error | null) =>
    error instanceof ApiError && error.code === 40902 ? error.message : null
  const productConflict = conflictMessage(updateMutation.error)
  const skuConflict = conflictMessage(skuMutation.error)
  const editConflictNotice = (kind: 'product' | 'sku', conflict: string | null) => conflict ? (
    <div role="alert">
      <p>{conflict} 你填写的内容已保留。</p>
      <Button loading={reviewMutation.isPending}
        onClick={() => reviewMutation.mutate(kind)}>读取同事保存的值</Button>
    </div>
  ) : editReview && (
    <div role="status" className="workflow-guide">
      <p>已读取最新资料。核对以下内容，点保存会使用你填写的值。</p>
      {editReview.map(({ label, latest }, index) => (
        <div key={index}>{label} · 最新值 {latest}</div>
      ))}
    </div>
  )

  const toggleMutation = useMutation({
    mutationFn: ({ id, enable }: { id: number; enable: boolean }) =>
      enable ? enableSku(id) : disableSku(id),
    onSuccess: () => {
      Toast.success('已更新 SKU 状态')
      refresh()
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  const deleteMutation = useMutation({
    mutationFn: () => deleteProduct(productId),
    onSuccess: () => {
      Toast.success('产品已删除')
      void queryClient.invalidateQueries({ queryKey: ['products'] })
      navigate('/products')
    },
    onError: (error: Error) => Toast.error(error.message),
  })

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
            canWrite={canManage}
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
      render: (_: unknown, record: SkuWithWarehouses) =>
        canManage ? (
          <>
            <button type="button" className="crm-text-action"
              style={{ color: 'var(--crm-primary)', marginRight: 10 }}
              onClick={() => setImageSku(record)}
            >
              图片
            </button>
            <button type="button" className="crm-text-action"
              style={{ color: 'var(--crm-primary)', marginRight: 10 }}
              onClick={() => {
                setEditingSku(record)
                skuMutation.reset()
                setEditReview(null)
                setSkuForm(skuFormFrom(record))
                setPackingCostDraft({ value: '', original: null, ready: false })
                setSkuVisible(true)
              }}
            >
              编辑
            </button>
            {!(record.jst_id || record.jst_bundle_code) && <Popconfirm title={`确认${record.status === 'active' ? '停用' : '启用'} SKU「${record.sku_code}」？`} onConfirm={() => toggleMutation.mutate({ id: record.id, enable: record.status !== 'active' })}>
              <button type="button" className="crm-text-action" style={{ color: 'var(--crm-primary)' }}>{record.status === 'active' ? '停用' : '启用'}</button>
            </Popconfirm>}
          </>
        ) : (
          '-'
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
        extra={
          canManage && (
            <>
              {/* 2026-11-20：这两个按钮原来都是 Semi 默认的浅底药丸（编辑资料=浅蓝、
                  删除产品=浅红）。Semi 不写 theme 时是 light，不是 solid —— 全站那条
                  "主按钮改白底描边"的 CSS 只认 solid，所以漏了这里。现在显式给：
                  编辑资料=白底描边主按钮，删除产品=红字文字按钮。 */}
              <Button
                type="primary"
                theme="outline"
                onClick={() => {
                  updateMutation.reset()
                  setEditReview(null)
                  setEditingProduct(product)
                  setProductForm(productFormFrom(product))
                  setEditVisible(true)
                }}
              >
                编辑资料
              </Button>
              <Popconfirm title="删除后该产品及其 SKU 将不可见，确认？" onConfirm={() => deleteMutation.mutate()}>
                <Button type="danger" theme="borderless">删除产品</Button>
              </Popconfirm>
            </>
          )
        }
      >
        <Link to={`/prices?tab=${can('price:manage') ? 'costs' : 'business-prices'}`}>
          {can('price:manage') ? '前往价格中心维护成本与售价' : '前往价格中心查看出厂价与建议零售价'}
        </Link>
      </DetailHeader>

      <Tabs type="line" activeKey={productTab ?? (skuQuery.data?.length && skuQuery.data.every((sku) => sku.jst_bundle_code) ? 'bundles' : 'skus')} onChange={setProductTab}>
      <Tabs.TabPane tab="规格 SKU" itemKey="skus">
      <SectionCard
        title="规格 SKU"
        extra={
          canManage && (
            <Button type="primary"
              theme="outline"
              onClick={() => {
                setEditingSku(null)
                skuMutation.reset()
                setEditReview(null)
                setSkuForm(EMPTY_SKU)
                setPackingCostDraft({ value: '', original: null, ready: true })
                setPendingImages([])
                setSkuVisible(true)
              }}
            >
              新建 SKU
            </Button>
          )
        }
      >
        <Table<SkuWithWarehouses>
          className="product-sku-table"
          columns={skuColumns}
          dataSource={skuQuery.isError ? [] : (skuQuery.data ?? []).filter((sku) => !sku.jst_bundle_code)}
          loading={skuQuery.isLoading}
          rowKey="id"
          rowClassName={(record: SkuWithWarehouses) => record.sku_code === targetSkuCode ? 'product-sku-row-target' : ''}
          pagination={false}
          empty={emptyTextNode(skuQuery, '还没有 SKU，先加一个')}
          // 与上面各列 width **之和一致**（1192）。1600 窗口可整表放下；
          // 更窄的窗口横向滚动，操作列固定在右侧。
          scroll={{ x: 1192 }}
        />
      </SectionCard>

      </Tabs.TabPane>
      <Tabs.TabPane tab="组合套装" itemKey="bundles">
        <ProductBundlesPanel productId={productId} onEdit={(sku) => {
          setEditingSku(sku)
          skuMutation.reset()
          setEditReview(null)
          setSkuForm(skuFormFrom(sku))
          setPackingCostDraft({ value: '', original: null, ready: false })
          setPendingImages([])
          setSkuVisible(true)
        }} onImages={setImageSku} onToggle={(sku) => toggleMutation.mutate({ id: sku.id, enable: sku.status !== 'active' })} />
      </Tabs.TabPane>
      <Tabs.TabPane tab="图片资料" itemKey="images">
      {/* 产品资料附件（方案 §7：可上传图片/规格书，可预览） */}
      <SectionCard title="产品资料与图片">
        {product.source_image_url && <div style={{ marginBottom: 16 }}>
          <h3>聚水潭产品图片</h3>
          <img src={product.source_image_url} alt={product.name} loading="lazy" referrerPolicy="no-referrer"
            style={{ maxWidth: '100%', maxHeight: 240, objectFit: 'contain' }} />
        </div>}
        {/* 产品附件的写入跟产品自己的写权限走（2026-10-07 口径），
            所以要把产品权限码传进去；不传就默认按文件中心，会与后端不一致。 */}
        <AttachmentPanel
          businessType="product"
          businessId={productId}
          writePermission="product:manage"
        />
      </SectionCard>

      </Tabs.TabPane>
      </Tabs>

      <Modal
        width={560}
        title={
          <div className="modal-head">
            <span className="modal-head-icon" aria-hidden>
              <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round">
                <path d="M21 8l-9-5-9 5 9 5 9-5z" />
                <path d="M3 8v8l9 5 9-5V8" />
                <path d="M12 13v8" />
              </svg>
            </span>
            <div>
              编辑产品资料
              <div className="modal-subtitle">只保存改动过的字段，冲突时会先提示</div>
            </div>
          </div>
        }
        visible={editVisible}
        onCancel={() => { if (!reviewMutation.isPending && !updateMutation.isPending) setEditVisible(false) }}
        okButtonProps={{ disabled: !!productConflict || reviewMutation.isPending }}
        onOk={() => {
          if (!productForm.name.trim()) {
            Toast.warning('产品名称必填')
            return
          }
          if (!editingProduct || productConflict || reviewMutation.isPending || updateMutation.isPending) return
          const keys = editedFields(productForm, productFormFrom(editingProduct))
          if (!keys.length) { Toast.info('没有需要保存的修改'); return }
          updateMutation.mutate(patchFrom(keys, productForm, editingProduct))
        }}
        confirmLoading={updateMutation.isPending}
        okText="保存"
      >
        {editConflictNotice('product', productConflict)}
        <div className="form-cards">
          <section className="form-card">
            <div className="form-card-title">产品资料</div>
            <div className="form-card-grid">
              <div className="full">
                <FormLabel required>产品通用名称</FormLabel>
                <Input value={productForm.name} onChange={(v) => setProductForm({ ...productForm, name: v })} />
                {product.jst_style_code && <div style={{ marginTop: 6, fontSize: 12, color: 'var(--crm-text-3)' }}>填写能涵盖下方所有规格的名称；SKU 规格和编码保持独立，后续同步不会覆盖此名称。</div>}
              </div>
              {/* 一档回写（2026-12-09 主人拍板）：简称/备注/图片改了就回写聚水潭，
                  只发给已匹配身份的单品；没匹配身份的产品改了只存本地。 */}
              <div>
                <FormLabel>简称（选填）</FormLabel>
                <Input
                  value={productForm.short_name ?? ''} maxLength={200}
                  onChange={(v) => setProductForm({ ...productForm, short_name: v || null })}
                  placeholder="例如：保温箱 60L"
                />
              </div>
              <div>
                <FormLabel>产品图片 URL（选填）</FormLabel>
                <Input
                  value={productForm.source_image_url ?? ''}
                  onChange={(v) => setProductForm({ ...productForm, source_image_url: v || null })}
                  placeholder="https://…"
                />
              </div>
              <div className="full">
                <FormLabel>备注（选填）</FormLabel>
                <Input
                  value={productForm.remark ?? ''}
                  onChange={(v) => setProductForm({ ...productForm, remark: v || null })}
                  placeholder="回写聚水潭备注栏"
                />
                {product.jst_style_code && <div style={{ marginTop: 6, fontSize: 12, color: 'var(--crm-text-3)' }}>名称 / 简称 / 图片 / 备注保存后会进入「回写队列」发去聚水潭；清空即对面也清空。</div>}
              </div>
            </div>
          </section>
        </div>
      </Modal>

      <Modal
        title={
          <div className="modal-head">
            <span className="modal-head-icon" aria-hidden>
              <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round">
                <path d="M4 5v14M8 5v14M12 5v10M16 5v14M20 5v14" />
              </svg>
            </span>
            <div>
              {editingSku ? `编辑 SKU：${editingSku.sku_code}` : '新建 SKU'}
              <div className="modal-subtitle">
                {editingSku ? '只保存改动过的字段，已有编码不能清空' : '编码、规格和包装分开填，箱规统一按厘米，重量按千克'}
              </div>
            </div>
          </div>
        }
        visible={skuVisible}
        width={680}
        okButtonProps={{
          disabled: !!skuConflict || reviewMutation.isPending
            || (can('price:manage') && Boolean(editingSku) && !packingCostDraft.ready),
        }}
        onCancel={() => {
          if (reviewMutation.isPending || skuMutation.isPending) return
          setSkuVisible(false)
          setEditingSku(null)
        }}
        onOk={() => {
          if (editingSku && !skuForm.sku_code.trim()) {
            Toast.warning('已有编码不能清空')
            return
          }
          if (skuConflict || reviewMutation.isPending || skuMutation.isPending) return
          const payload = skuPayload(skuForm)
          const canEditCost = can('price:manage')
          const costValue = packingCostDraft.value.trim()
          const costChanged = canEditCost && packingCostDraft.ready
            && costValue !== (packingCostDraft.original ?? '')
          if (!editingSku) {
            skuMutation.mutate({
              payload,
              packingCost: costChanged
                ? { value: costValue || null, expected: null }
                : null,
            })
            return
          }
          const keys = editedFields(skuForm, skuFormFrom(editingSku))
          /* 箱规表单是 cm，接口和并发校验的基线仍是 mm。
             这里把原始 SKU 的 mm 值作为 expected_fields，避免 10 倍后的字符串对不上。 */
          const boxExpected = Object.fromEntries(BOX_CM_FIELDS.map((field) => {
            const value = (editingSku as unknown as Record<string, unknown>)[field]
            return [field, value == null ? null : String(value)]
          }))
          const skuPatch = keys.length
            ? patchFrom<SkuPayload>(keys, payload, editingSku, boxExpected)
            : null
          if (!skuPatch && !costChanged) { Toast.info('没有需要保存的修改'); return }
          skuMutation.mutate({
            payload: skuPatch,
            packingCost: costChanged
              ? { value: costValue || null, expected: packingCostDraft.original ?? null }
              : null,
          })
        }}
        confirmLoading={skuMutation.isPending}
        /* 编辑态写「保存修改」、新建态才写「创建」：同一个弹窗复用文案会让编辑的人
           以为自己会另建一条（2026-11-17 视觉审视 V2-08） */
        okText={editingSku ? '保存修改' : '创建'}
      >
        {editConflictNotice('sku', skuConflict)}
        <div className="form-cards">
          <section className="form-card">
            <div className="form-card-title">基本信息</div>
            <div className="form-card-grid">
          <div className="full" style={{ display: 'flex', gap: 12 }}>
            <div style={{ flex: 1 }}>
              {/* 编辑态编码是已有值，不该再挂「新建可不填」这句新建规则 */}
              <FormLabel required={Boolean(editingSku)}>
                {editingSku ? '编码（修改会影响历史单据引用）' : '编码（新建可不填）'}
              </FormLabel>
              <Input
                disabled={!!(editingSku?.jst_id || editingSku?.jst_bundle_code)} value={skuForm.sku_code}
                onChange={(v) => setSkuForm({ ...skuForm, sku_code: v })}
                placeholder={editingSku ? '保留公司已有编码' : '有公司编码可填写；留空自动生成'}
              />
            </div>
            <div style={{ flex: 1 }}>
              <div className="form-field-label">规格</div>
              <Input
                value={skuForm.specification}
                onChange={(v) => setSkuForm({ ...skuForm, specification: v })}
                placeholder="600×400×300mm"
              />
            </div>
            {editingSku && (
              <div>
                <div className="form-field-label">SKU 图片 URL（选填，改后回写聚水潭）</div>
                <Input
                  value={skuForm.source_image_url}
                  onChange={(v) => setSkuForm({ ...skuForm, source_image_url: v })}
                  placeholder="https://…"
                />
              </div>
            )}
          </div>
          <div className="full">
            {/* SKU 名称：**选填**（主人 2026-10-10）。后端与 CSV 一直支持它
                （模型有 `name`、`SkuCreate`/`SkuUpdate` 都有），但界面从前没有输入框
                —— 于是种子数据里 `LL-100L-WH` 的名字被错写成"60L"也没人发现。
                它和「规格」不是一回事：规格是参数（60L 600×400×400mm），
                名称是给人看的一句话（冷链保温箱 60L 白色）。 */}
            <div className="form-field-label">规格名称（选填，未填时显示产品名称）</div>
            <Input
              disabled={!!(editingSku?.jst_id || editingSku?.jst_bundle_code)} value={skuForm.name}
              onChange={(v) => setSkuForm({ ...skuForm, name: v })}
              placeholder="例如：冷链保温箱 60L 白色"
              maxLength={200}
            />
          </div>
          {/* 图片（可选）：**只在新建时出现** —— 编辑态 SKU 已有 id，
              点列表里的图片格直接传更直接，不必在这绕一层暂存。
              这里只把 File 留在内存里，点保存时先建 SKU、拿到 id 再逐张上传。 */}
          {!editingSku && (
            <div className="full">
              <div className="form-field-label">图片（可选，保存时一并上传）</div>
              <PendingImagePicker
                files={pendingImages}
                onChange={setPendingImages}
                disabled={skuMutation.isPending}
              />
            </div>
          )}
          {/* 数字字段统一四列排列：单重/装箱数/起订量/单位一行，
              内箱一行、外箱一行，左边缘对齐，不再出现三格空一格的缺口。 */}
            </div>
          </section>

          <section className="form-card">
            <div className="form-card-title">尺寸与包装</div>
            <p style={{ margin: '-2px 0 12px', color: 'var(--crm-text-3)', fontSize: 12 }}>箱规按厘米填，重量按千克；内箱是大货内包装，外箱是发货纸箱。</p>
            <div className="form-card-grid">
          <div className="full" style={{ display: 'flex', flexWrap: 'wrap', gap: 12 }}>
            {(
              [
                ['weight', '单重 (kg)'],
                ['carton_qty', '装箱数（个/箱）'],
                ['moq', '起订量（MOQ）'],
                ['unit', '单位'],
              ] as const
            ).map(([field, label]) => (
              <div style={{ flex: '1 1 0', minWidth: 0 }} key={field}>
                <div className="form-field-label">{label}</div>
                <Input
                  id={field === 'unit' ? 'sku-unit' : undefined}
                  value={skuForm[field]}
                  onChange={(v) => setSkuForm({ ...skuForm, [field]: v })}
                  placeholder={field === 'unit' ? '默认个' : field === 'weight' ? '大于 0，未知可留空' : '数字'}
                />
              </div>
            ))}
          </div>
          <div className="full" style={{ display: 'flex', flexWrap: 'wrap', gap: 12 }}>
            {(
              [
                ['bulk_length', '内箱·长 (cm)'],
                ['bulk_width', '内箱·宽 (cm)'],
                ['bulk_height', '内箱·高 (cm)'],
                ['bulk_gross_weight', '内箱含包装重 (kg)'],
              ] as const
            ).map(([field, label]) => (
              <div style={{ flex: '1 1 0', minWidth: 0 }} key={field}>
                <div className="form-field-label">{label}</div>
                <Input value={skuForm[field]} onChange={(value) => setSkuForm({ ...skuForm, [field]: value })} />
              </div>
            ))}
          </div>
          <div className="full" style={{ display: 'flex', flexWrap: 'wrap', gap: 12 }}>
            {(
              [
                ['carton_length', '外箱·长 (cm)'],
                ['carton_width', '外箱·宽 (cm)'],
                ['carton_height', '外箱·高 (cm)'],
                ['unit_package_volume', '单个包装体积 (m³)'],
              ] as const
            ).map(([field, label]) => (
              <div style={{ flex: '1 1 0', minWidth: 0 }} key={field}>
                <div className="form-field-label">{label}</div>
                <Input value={skuForm[field]} onChange={(value) => setSkuForm({ ...skuForm, [field]: value })} />
              </div>
            ))}
          </div>
          {can('price:manage') && (
            <SkuPackingCostField
              skuId={editingSku?.id ?? null}
              disabled={skuMutation.isPending}
              onDraftChange={setPackingCostDraft}
            />
          )}
            </div>
          </section>
        </div>
      </Modal>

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
              writePermission="product:manage"
              externalImageUrl={imageSku.source_image_url ?? undefined}
            />
            <h3>包装图片</h3>
            <ImageGallery businessType="sku" businessId={imageSku.id} category="packaging_photo" writePermission="product:manage" />
          </>
        )}
      </Modal>
    </div>
  )
}
