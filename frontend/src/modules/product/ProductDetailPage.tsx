import EmptyState, { emptyTextNode } from '../../shared/components/EmptyState'
import { formatBeijingTime } from '../../shared/beijing-time'
import { useTabLabel } from '../../shared/hooks/useTabLabel'
import { useMemo, useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  Button,
  Input,
  Modal,
  Popconfirm,
  Table,
  Tabs,
  TextArea,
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
import StatusDot from '../../shared/components/StatusDot'
import type { Product, Sku } from '../../shared/types'
import FormLabel from '../../shared/components/FormLabel'

/** SKU 表单用字符串保存，提交时再转数字——避免半成品输入被强转成 NaN。 */
interface SkuForm {
  bulk_length: string
  bulk_width: string
  bulk_height: string
  bulk_gross_weight: string
  express_length: string
  express_width: string
  express_height: string
  express_gross_weight: string

  sku_code: string
  /** SKU 名称：选填。规格是参数（60L 600×400×400mm），名称是给人看的一句话。 */
  name: string
  specification: string
  color: string
  material: string
  length: string
  width: string
  height: string
  weight: string
  carton_qty: string
  carton_volume: string
  unit_package_volume: string
  carton_length: string
  carton_width: string
  carton_height: string
  carton_weight: string
  outer_carton_code: string
  moq: string
  package_type: string
  unit: string
}

const EMPTY_SKU: SkuForm = {
  sku_code: '',
  name: '',
  specification: '',
  color: '',
  material: '',
  length: '',
  width: '',
  height: '',
  weight: '',
  carton_qty: '',
  carton_volume: '',
  unit_package_volume: '',
  carton_length: '',
  carton_width: '',
  carton_height: '',
  carton_weight: '',
  bulk_length: '',
  bulk_width: '',
  bulk_height: '',
  bulk_gross_weight: '',
  express_length: '',
  express_width: '',
  express_height: '',
  express_gross_weight: '',

  outer_carton_code: '',
  moq: '',
  package_type: '',
  unit: '件',
}

/** Q6 决策3：数值字段提交**原样字符串**（精确留档），不再经 JS Number 读回丢分。
    空串→null；非法文本交后端 parse_numeric_field 明确报错（旧 toNumber 会静默变 null 抹数据）。 */
const toExactNumeric = (value: string): string | null => {
  const trimmed = value.trim()
  return trimmed ? trimmed : null
}

/** 箱规三组在界面统一按 cm 录入/展示，数据库仍存 mm。 */
const BOX_CM_FIELDS = [
  'bulk_length', 'bulk_width', 'bulk_height',
  'express_length', 'express_width', 'express_height',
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
    description: product.description ?? '',
  }
}

function skuFormFrom(sku: Sku): SkuForm {
  return {
    sku_code: sku.sku_code,
    name: sku.name ?? '',
    specification: sku.specification ?? '',
    color: sku.color ?? '',
    material: sku.material ?? '',
    length: String(sku.length ?? ''),
    width: String(sku.width ?? ''),
    height: String(sku.height ?? ''),
    weight: String(sku.weight ?? ''),
    carton_qty: String(sku.carton_qty ?? ''),
    carton_volume: String(sku.carton_volume ?? ''),
    unit_package_volume: String(sku.unit_package_volume ?? ''),
    carton_length: cmFromMm(sku.carton_length),
    carton_width: cmFromMm(sku.carton_width),
    carton_height: cmFromMm(sku.carton_height),
    carton_weight: String(sku.carton_weight ?? ''),
    bulk_length: cmFromMm(sku.bulk_length),
    bulk_width: cmFromMm(sku.bulk_width),
    bulk_height: cmFromMm(sku.bulk_height),
    bulk_gross_weight: String(sku.bulk_gross_weight ?? ''),
    express_length: cmFromMm(sku.express_length),
    express_width: cmFromMm(sku.express_width),
    express_height: cmFromMm(sku.express_height),
    express_gross_weight: String(sku.express_gross_weight ?? ''),

    outer_carton_code: sku.outer_carton_code ?? '',
    moq: String(sku.moq ?? ''),
    package_type: sku.package_type ?? '',
    unit: sku.unit ?? '',
  }
}

function skuPayload(form: SkuForm): SkuPayload {
  return {
    sku_code: form.sku_code.trim() || undefined,
    name: form.name.trim() || null,
    specification: form.specification || null,
    color: form.color || null,
    material: form.material || null,
    length: toExactNumeric(form.length),
    width: toExactNumeric(form.width),
    height: toExactNumeric(form.height),
    weight: toExactNumeric(form.weight),
    carton_qty: toExactNumeric(form.carton_qty),
    carton_volume: toExactNumeric(form.carton_volume),
    unit_package_volume: toExactNumeric(form.unit_package_volume),
    carton_length: mmFromCm(form.carton_length),
    carton_width: mmFromCm(form.carton_width),
    carton_height: mmFromCm(form.carton_height),
    carton_weight: toExactNumeric(form.carton_weight),
    bulk_length: mmFromCm(form.bulk_length),
    bulk_width: mmFromCm(form.bulk_width),
    bulk_height: mmFromCm(form.bulk_height),
    bulk_gross_weight: toExactNumeric(form.bulk_gross_weight),
    express_length: mmFromCm(form.express_length),
    express_width: mmFromCm(form.express_width),
    express_height: mmFromCm(form.express_height),
    express_gross_weight: toExactNumeric(form.express_gross_weight),

    outer_carton_code: form.outer_carton_code.trim() || null,
    moq: toExactNumeric(form.moq),
    package_type: form.package_type || null,
    unit: form.unit.trim(),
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
  const productId = Number(params.id)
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

  const skuColumns = [
    {
      // 单开一列（主人 2026-10-10："单开一列，不要横向滚动"）。
      // 宽度是**算出来的**：原来 13 列合计 1595px，1600 窗口下可用只有 1294px，
      // 即"正常窗口下本来就在横滚"。所以这一列的位置靠合并冗余列 + 压窄换出来
      // （详见下面「规格·尺寸·重量」那一列的注释）。
      title: '名称 / 编码',
      dataIndex: 'name',
      width: 140,
      ellipsis: true,
      render: (v: string | null, record: Sku) => (
        <div>
          <div>{v || product.name}</div>
          <div style={{ color: 'var(--crm-text-3)', fontSize: 12 }} title={record.sku_code}>{record.sku_code}</div>
        </div>
      ),
    },
    {
      // 图片就放在 SKU 列表这儿（主人 2026-10-10 口径）：直接看到图，
      // 点一下开图片墙（看全部 / 上传 / 删除）。不再单独开"产品图片"区块。
      title: '图片',
      // 66 的时候格子塞不下（40 的方框 + 6 间距 + 两侧内边距 = 78），
      // 表格给这一格挂了个省略号，看着像"+ 后面还有个坏掉的按钮"（2026-11-20）。
      // 加到 84，一格里正好放一个缩略图；多图时张数跟在后面也不挤。
      width: 84,
      render: (_: unknown, record: Sku) => record.source_image_url ? (
        <button type="button" className="crm-text-action" onClick={() => setImageSku(record)} aria-label="查看产品图片">
          <img src={record.source_image_url} alt={record.name || record.sku_code} loading="lazy" referrerPolicy="no-referrer"
            style={{ width: 44, height: 44, objectFit: 'contain' }} />
        </button>
      ) : (
        <SkuImageCell
          images={skuImages[record.id] ?? []}
          canWrite={canManage}
          onClick={() => setImageSku(record)}
        />
      ),
    },
    // 原来这里是「规格」「尺寸」「重量」**三列**，合计 480px。
    // 合并成一列省下 200px —— 这是给「SKU 名称」腾位置的主要来源。
    // 合并**不丢信息**，而且内容本来就在重复：实测产品 4 的规格是
    // `60L 600×400×400mm`，尺寸列又是 `600×400×400`，两列说的是同一件事。
    // 现在「规格」显示原始规格文字，尺寸/重量作为次要信息跟在后面。
    {
      // 颜色与材质并进这一列的第二行：它们原来各占一列（56 + 66），
      // 窄到列头都被压成「颜…」「装…」，而内容只有两个字
      title: '规格 / 尺寸',
      width: 160,
      ellipsis: true,
      render: (_: unknown, record: Sku) => {
        const size =
          record.length || record.width || record.height
            ? `${record.length ?? '-'}×${record.width ?? '-'}×${record.height ?? '-'}`
            : null
        const spec = record.specification || ''
        /* 原样是「规格」+「尺寸 · 重量 · 颜色 · 材质」两行，可规格本身往往就写着
           尺寸和颜色（「600×400×320 蓝色」），第二行原封不动再说一遍，还多个尾点，
           列宽 175 又放不下，截成「3.8kg · 蓝色 · 」（2026-11-20 截图）。
           有规格时第二行只留规格没覆盖的补充项（重量、材质）；没规格才把尺寸颜色补上。 */
        const extra = spec
          ? [record.material].filter(Boolean).join(' · ')
          : [size, record.color, record.material].filter(Boolean).join(' · ')
        if (!spec && !extra) return '-'
        return (
          <div>
            <div>{spec || '-'}</div>
            {extra && (
              <div style={{ marginTop: 2, fontSize: 12, color: 'var(--crm-text-3)' }}>{extra}</div>
            )}
          </div>
        )
      },
    },
    {
      title: '重量 / 装箱',
      width: 110,
      render: (_: unknown, record: Sku) => (
        <div style={{ lineHeight: 1.55 }}>
          <div>{record.weight == null ? '—' : `${record.weight} kg`}</div>
          <div style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
            {record.carton_qty == null ? '—' : `${record.carton_qty} 个/箱`}
          </div>
        </div>
      ),
    },
    {
      title: '箱规',
      width: 180,
      render: (_: unknown, record: Sku) => {
        const bulk = dimsCm(record.bulk_length, record.bulk_width, record.bulk_height)
        const express = dimsCm(record.express_length, record.express_width, record.express_height)
        const carton = dimsCm(record.carton_length, record.carton_width, record.carton_height)
        return (
          <div style={{ lineHeight: 1.5 }}>
            <div>{bulk ? `内箱 ${bulk}（大货）` : '内箱（大货）—'}</div>
            <div style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
              {express ? `内箱 ${express}（快递）` : '内箱（快递）—'}
            </div>
            <div style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
              {carton ? `外箱 ${carton}` : '外箱 —'}
            </div>
          </div>
        )
      },
    },
    {
      title: '状态',
      dataIndex: 'status',
      width: 76,
      render: (v: string) => (
        <StatusDot label={v === 'active' ? '可用' : '不可用'} tone={v === 'active' ? 'green' : 'grey'} />
      ),
    },
    {
      title: '操作',
      // 130 → 185 是因为多了「图片」这一项；现在图片挂在缩略图格上，
      // 操作列收到 145（编辑 / 删除）—— 这是让 1440 窗口不出现横滚的最后一刀。
      // 现在颜色/材质并进规格列后总宽仍超过容器（会横向滚动），
      // 固定在右侧，「图片 / 编辑 / 停用」才不会被滚出视野。
      width: 140,
      fixed: 'right' as const,
      render: (_: unknown, record: Sku) =>
        canManage ? (
          <>
            {/* 看图不要求写权限：后端对读取只要 product:view，
                所以这里对能进产品详情页的人一律显示（写权限由弹窗内的上传/删除按钮自己判）。 */}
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
        title={product.display_name || product.name}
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
        {product.description && (
          <div style={{ color: 'var(--crm-text-2)', fontSize: 13 }}>{product.description}</div>
        )}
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
        <Table<Sku>
          className="product-sku-table"
          columns={skuColumns}
          dataSource={skuQuery.isError ? [] : (skuQuery.data ?? []).filter((sku) => !sku.jst_bundle_code)}
          loading={skuQuery.isLoading}
          rowKey="id"
          pagination={false}
          empty={emptyTextNode(skuQuery, '还没有 SKU，先加一个')}
          // 与上面各列 width **之和一致**（890）。列宽总和才是真实内容宽度，
          // `scroll.x` 必须对齐它；写大了会在 1440 窗口下多出横向滚动条。
          scroll={{ x: 890 }}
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
                {product.jst_style_code && <div style={{ marginTop: 6, fontSize: 12, color: 'var(--crm-text-3)' }}>填写能涵盖下方所有规格的名称；SKU颜色、尺寸和编码保持独立，后续同步不会覆盖此名称。</div>}
              </div>
              <div className="full">
                <div className="form-field-label">销售说明</div>
                {/* 销售说明是给客户看的整句话，原来挤在单行输入框里 ——
                    写两句就看不见开头。换成两行文本域。 */}
                <TextArea
                  rows={2}
                  value={productForm.description ?? ''}
                  onChange={(v) => setProductForm({ ...productForm, description: v })}
                />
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
          if (!skuForm.unit.trim()) {
            document.getElementById('sku-unit')?.focus()
            return
          }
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
          <div className="full" style={{ display: 'flex', gap: 12 }}>
            <div style={{ flex: 1 }}>
              <div className="form-field-label">颜色</div>
              <Input value={skuForm.color} onChange={(v) => setSkuForm({ ...skuForm, color: v })} />
            </div>
            <div style={{ flex: 1 }}>
              <div className="form-field-label">材质</div>
              <Input
                value={skuForm.material}
                onChange={(v) => setSkuForm({ ...skuForm, material: v })}
              />
            </div>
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
          {/* 尺寸/重量这些数字字段原来排成「3 列 + 4 列」两行 —— 左边缘对不齐，
              一行只有三格时右边还空一格，看着像漏填了什么。
              统一成四列两行，纵向一条线；单位从包装方式那行提上来，
              包装方式单独通栏（它的例子是三个词，短了放不下）。 */}
            </div>
          </section>

          <section className="form-card">
            <div className="form-card-title">尺寸与包装</div>
            <div className="form-card-grid">
          <div className="full" style={{ display: 'flex', gap: 12 }}>
            {(
              [
                ['length', '长 (mm)'],
                ['width', '宽 (mm)'],
                ['height', '高 (mm)'],
                ['weight', '单重 (kg)'],
              ] as const
            ).map(([field, label]) => (
              <div style={{ flex: 1 }} key={field}>
                <div className="form-field-label">{label}</div>
                <Input
                  value={skuForm[field]}
                  onChange={(v) => setSkuForm({ ...skuForm, [field]: v })}
                  placeholder={field === 'weight' ? '大于 0，未知可留空' : '数字'}
                />
              </div>
            ))}
          </div>
          <div className="full" style={{ display: 'flex', gap: 12 }}>
            {(
              [
                ['carton_qty', '装箱数（个/箱）'],
                ['carton_volume', '箱体积 (m³)'],
                ['moq', '起订量（MOQ）'],
                ['unit', '单位'],
              ] as const
            ).map(([field, label]) => (
              <div style={{ flex: 1 }} key={field}>
                {field === 'unit' ? (
                  <FormLabel required><label htmlFor="sku-unit">单位</label></FormLabel>
                ) : <div className="form-field-label">{label}</div>}
                <Input
                  id={field === 'unit' ? 'sku-unit' : undefined}
                  aria-required={field === 'unit' || undefined}
                  aria-describedby={field === 'unit' && !skuForm.unit.trim() ? 'sku-unit-error' : undefined}
                  validateStatus={field === 'unit' && !skuForm.unit.trim() ? 'error' : undefined}
                  value={skuForm[field]}
                  onChange={(v) => setSkuForm({ ...skuForm, [field]: v })}
                  placeholder={field === 'unit' ? '件 / 箱 / 套' : '数字'}
                />
                {field === 'unit' && !skuForm.unit.trim() && (
                  <div id="sku-unit-error" style={{ color: 'var(--crm-error)', fontSize: 12 }}>
                    请填写计价单位
                  </div>
                )}
              </div>
            ))}
          </div>
          <div className="full" style={{ display: 'grid', gridTemplateColumns: 'repeat(2, minmax(0, 1fr))', gap: 12 }}>
            {([
              ['bulk_length', '内箱箱规（大货）·长 (cm)'],
              ['bulk_width', '内箱箱规（大货）·宽 (cm)'],
              ['bulk_height', '内箱箱规（大货）·高 (cm)'],
              ['bulk_gross_weight', '内箱（大货）·含包装重量 (kg)'],
              ['express_length', '内箱箱规（快递）·长 (cm)'],
              ['express_width', '内箱箱规（快递）·宽 (cm)'],
              ['express_height', '内箱箱规（快递）·高 (cm)'],
              ['express_gross_weight', '内箱（快递）·含包装重量 (kg)'],
              ['unit_package_volume', '单个包装体积 (m³)'],
              ['carton_length', '外箱箱规·长 (cm)'], ['carton_width', '外箱箱规·宽 (cm)'],
              ['carton_height', '外箱箱规·高 (cm)'], ['carton_weight', '外箱重量 (kg)'],
              ['outer_carton_code', '大外箱编号'],
            ] as const).map(([field, label]) => <div key={field}>
              <div className="form-field-label">{label}</div>
              <Input value={skuForm[field]} onChange={(value) => setSkuForm({ ...skuForm, [field]: value })} />
            </div>)}
          </div>
          {can('price:manage') && (
            <SkuPackingCostField
              skuId={editingSku?.id ?? null}
              disabled={skuMutation.isPending}
              onDraftChange={setPackingCostDraft}
            />
          )}
          <div className="full">
            <div className="form-field-label">包装方式</div>
            <Input
              value={skuForm.package_type}
              onChange={(v) => setSkuForm({ ...skuForm, package_type: v })}
              placeholder="编织袋 / 托盘 / 纸箱"
            />
          </div>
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
            {imageSku.source_image_url && <section><h3>聚水潭产品图片</h3>
              <img src={imageSku.source_image_url} alt={imageSku.name || imageSku.sku_code}
                referrerPolicy="no-referrer" style={{ maxWidth: '100%', maxHeight: 280, objectFit: 'contain' }} />
            </section>}
            <h3>产品实拍图</h3>
            <ImageGallery businessType="sku" businessId={imageSku.id} category="real_photo" writePermission="product:manage" />
            <h3>包装图片</h3>
            <ImageGallery businessType="sku" businessId={imageSku.id} category="packaging_photo" writePermission="product:manage" />
          </>
        )}
      </Modal>
    </div>
  )
}
