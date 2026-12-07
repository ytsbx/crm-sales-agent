import EmptyState, { emptyTextNode } from '../../shared/components/EmptyState'
import { formatBeijingTime } from '../../shared/beijing-time'
import { useTabLabel } from '../../shared/hooks/useTabLabel'
import { useMemo, useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  Banner,
  Button,
  Checkbox,
  Input,
  Modal,
  Popconfirm,
  Select,
  Table,
  Tabs,
  Tag,
  TextArea,
  Toast,
} from '@douyinfe/semi-ui'

import { ApiError } from '../../shared/api/client'
import { auditFieldLabel } from '../../shared/audit-labels'
import {
  confirmLocalSkuMaster,
  confirmSkuMasterDiff,
  createSku,
  deleteProduct,
  disableSku,
  enableSku,
  getProduct,
  getSkuMaster,
  listSkuIdentitySources,
  replaySkuIdentity,
  renameSkuIdentity,
  stopSkuIdentity,
  setSkuFieldAuthority,
  listProductSkus,
  updateProduct,
  updateSku,
  type ProductPayload,
  type SkuMasterDiff,
  type SkuMasterField,
  type SkuIdentitySource,
  type SkuPayload,
} from '../../shared/api/product'
import { usePermissions } from '../../shared/hooks/permissions'
import DetailHeader from '../../shared/components/DetailHeader'
import ProductBundlesPanel from './ProductBundlesPanel'
import HelpTip from '../../shared/components/HelpTip'
import { useNotePrompt } from '../../shared/components/NotePromptModal'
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
import GuardedButton from '../../shared/components/GuardedButton'

/**
 * 主数据差异的中文口径与核定结论。
 *
 * 为什么在前端再放一份文案：后端返回的是稳定取值（keep_local 这类），
 * 页面要给业务同事看中文。允许的结论**不由前端决定** —— 用的是后端随差异下发的
 * `allowed_resolutions`，所以"同名不同码不能选自动合并"这类规则只在一个地方维护。
 */
const DIFF_TYPE_LABELS: Record<string, string> = {
  unit_conflict: '单位冲突',
  package_conflict: '包装冲突',
  field_conflict: '字段不一致',
  confirmed_value_differs: '与已确认版本不一致',
  null_overwrite: '来源上报了空值',
  code_rename: '来源改码',
  stopped_source: '来源标记停用',
  same_name_diff_code: '同名不同码',
  unmatched_sku_source: '本地还没有这条 SKU',
}

const RESOLUTION_LABELS: Record<string, string> = {
  keep_local: '以本地为准',
  take_external: '以来源为准',
  manual: '人工已处理',
  ignore: '不是差异',
  rename_local: '按来源新编码改本地编码',
  disable_local: '按来源停用本地 SKU',
}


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

/** 正式报价对客要印的三个字段，与后端 `master.QUOTE_DISPLAY_FIELDS` 对齐。 */
const QUOTE_FIELD_NAMES: readonly string[] = ['name', 'specification', 'unit']

/**
 * 参与**运费计算**的字段（主人 2026-10-10 要求标注影响面）。
 *
 * 为什么单独列出来：这几个字段确认与否不影响能不能发送，但会影响运费试算的
 * 结果 —— 不标注的话，用户不知道该不该顺手确认它们。
 * 与后端 `master.MASTER_FIELDS` 同一份口径，只挑与计费相关的。
 */
const FREIGHT_FIELD_NAMES: readonly string[] = [
  'weight',
  'length',
  'width',
  'height',
  'carton_qty',
  'carton_volume',
]

export default function ProductDetailPage() {
  /* 三处原来都是 window.prompt（改来源编码、停用来源、填权威来源）：
     浏览器原生弹窗没法做必填、也不能解释"改的是哪条来源"。 */
  const notePrompt = useNotePrompt()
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
  /** 正在看"来源/待核实/差异"的 SKU（null = 没打开面板）。 */
  const [masterSku, setMasterSku] = useState<Sku | null>(null)
  // 勾选要确认的字段：默认对客三字段（它们影响正式发送）。
  // 每次打开弹窗都重置为默认，避免上一次的勾选残留造成误确认。
  const [confirmFields, setConfirmFields] = useState<string[]>([...QUOTE_FIELD_NAMES])
  // 已归档字段默认收起：核对时先看“还要处理什么”，而不是一上来扫 13 行。
  const [showConfirmed, setShowConfirmed] = useState(false)
  const [resolutions, setResolutions] = useState<Record<number, string>>({})
  const [notes, setNotes] = useState<Record<number, string>>({})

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

  /**
   * 主数据来源/差异只在**打开面板时**才拉：按 SKU 逐个预取会给列表页带来
   * 一堆没人看的请求，而这套数据（来源、确认版本、差异）本来就是按需查看的。
   */
  const masterQuery = useQuery({
    queryKey: ['sku-master', masterSku?.id],
    queryFn: () => getSkuMaster(masterSku!.id),
    enabled: masterSku !== null,
  })
  const identityQuery = useQuery({
    queryKey: ['sku-identities', masterSku?.id],
    queryFn: () => listSkuIdentitySources(masterSku!.id),
    enabled: masterSku !== null,
  })
  const identityActionMutation = useMutation({
    mutationFn: async ({ action, source }: { action: 'replay' | 'rename' | 'stop'; source: SkuIdentitySource }) => {
      if (action === 'replay') return replaySkuIdentity(source.id)
      if (action === 'rename') {
        const next = await notePrompt.ask({
          title: '修改来源编码',
          label: '新编码',
          description: `改的是「${source.system_type}」这条台账的编码（当前：${source.external_code}），改完按新编码对齐主数据。`,
          defaultValue: source.external_code,
          required: true,
          okText: '保存',
        })
        if (!next) throw new Error('未填写新编码')
        return renameSkuIdentity(source.id, next)
      }
      const note = await notePrompt.ask({
        title: '停用这个编码来源',
        label: '停用说明',
        description: '停用后这条来源不再参与编码对齐，历史记录保留；之后想恢复要重新登记。',
        placeholder: '例如：对方已更换编码规则，改用新供应商编码',
        required: false,
        tone: 'warning',
        okText: '停用',
      })
      if (note === null) return { cancelled: true } as const
      return stopSkuIdentity(source.id, note)
    },
    onSuccess: (data) => {
      if (data && typeof data === 'object' && 'cancelled' in data && data.cancelled === true) return
      Toast.success('来源台账已更新')
      void queryClient.invalidateQueries({ queryKey: ['sku-identities', masterSku?.id] })
      void queryClient.invalidateQueries({ queryKey: ['sku-master', masterSku?.id] })
    },
    onError: (error: Error) => Toast.error(error.message),
  })
  const authorityMutation = useMutation({
    mutationFn: ({ fieldName, authority }: { fieldName: string; authority: string | null }) =>
      setSkuFieldAuthority({ sku_id: masterSku!.id, field_name: fieldName, authority }),
    onSuccess: () => {
      Toast.success('字段权威归属已保存')
      void queryClient.invalidateQueries({ queryKey: ['sku-master', masterSku?.id] })
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  const confirmDiffMutation = useMutation({
    mutationFn: ({ diffId, resolution, note }: { diffId: number; resolution: string; note?: string }) =>
      confirmSkuMasterDiff(diffId, { resolution, note }),
    onSuccess: (data) => {
      Toast.success(data.message)
      void queryClient.invalidateQueries({ queryKey: ['sku-master', masterSku?.id] })
      void queryClient.invalidateQueries({ queryKey: ['product-skus', productId] })
    void queryClient.invalidateQueries({ queryKey: ['product-bundles'] })
    },
  })

  /**
   * 正式报价对客要印的三个字段（与后端 `QUOTE_DISPLAY_FIELDS` 对齐）。
   *
   * "确认过"的判据是 `confirmed_version > 0` —— 与后端闸门
   * `require_confirmed_master` **同一个判据**，不是另写一套。
   * 注意：值可以是空串（例如没有规格的产品），那是**合法的已确认值**，
   * 所以判据是"确认版本号大于 0"，不是"值非空"。
   */
  const quoteFieldsMissingLabels = (masterQuery.data?.fields ?? [])
    .filter((f) => QUOTE_FIELD_NAMES.includes(f.field_name) && !(f.confirmed_version > 0))
    .map((f) => f.field_label)
  // ⚠️ 必须是"**三个都**确认过"才算齐 —— 用 `.some()` 写成了"任一已确认"，
  // 于是"只确认了名称、规格和单位还没确认"时按钮不显示，用户仍然卡住、
  // 而这正是最容易出现也最难解释的半截状态（后端闸门要三个都齐）。
  // 后端闸门也是"缺任何一个就拒"，两边判据必须一致。
  const quoteFieldsConfirmed = masterQuery.data
    ? QUOTE_FIELD_NAMES.every((name) =>
        (masterQuery.data.fields ?? []).some(
          (f) => f.field_name === name && f.confirmed_version > 0,
        ),
      )
    : true

  // 本地改了、还没重新确认的字段（后端算好 `local_differs_from_confirmed`，
  // 前端不自己比 —— 判据只写一处）
  const changedSinceConfirm = (masterQuery.data?.fields ?? [])
    .filter((f) => f.local_differs_from_confirmed)
    .map((f) => f.field_label)
  const quoteFieldStatus = quoteFieldsConfirmed
    ? '名称、规格、单位已归档'
    : quoteFieldsMissingLabels.length === QUOTE_FIELD_NAMES.length
      ? '名称、规格、单位尚未归档'
      : `尚未归档：${quoteFieldsMissingLabels.join('、') || '名称、规格、单位'}`

  const confirmLocalMutation = useMutation({
    mutationFn: ({ skuId, fields }: { skuId: number; fields: string[] }) =>
      confirmLocalSkuMaster(skuId, { fields, note: '产品详情页本地核对确认' }),
    onSuccess: (data) => {
      Toast.success(data.message)
      void queryClient.invalidateQueries({ queryKey: ['sku-master', masterSku?.id] })
      void queryClient.invalidateQueries({ queryKey: ['product-skus', productId] })
    void queryClient.invalidateQueries({ queryKey: ['product-bundles'] })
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

  const allReviewFields = masterQuery.data?.fields ?? []
  // 先处理“还没归档、归档后又改了、后端明确标了冲突/待确认”的字段。
  // 这不是前端自己发明状态：confirmed_version / local_differs_from_confirmed / status
  // 都是后端随主数据一起返回的稳定判据。
  const needsReviewFields = allReviewFields.filter(
    (field) =>
      field.confirmed_version === 0 ||
      field.local_differs_from_confirmed ||
      field.status === 'conflict' ||
      field.status === 'pending_confirmation',
  )
  const confirmedFields = allReviewFields.filter((field) => !needsReviewFields.includes(field))
  const MASTER_MODAL_WIDTH = 1040

  const displayValue = (value: string | number | null | undefined) =>
    value === null || value === undefined || value === '' ? '未填写' : String(value)
  const sourceLabel = (field: SkuMasterField) =>
    field.source_system === 'JST' ? '聚水潭' : field.source_system || '未记录来源'
  const identityStatusLabel = (status: string) =>
    ({ matched: '已匹配', pending: '待匹配', conflict: '有冲突', renamed: '已改码', stopped: '已停用' })[status] ?? status
  const identityStatusColor = (status: string) =>
    status === 'matched' ? 'green' : status === 'conflict' ? 'red' : status === 'pending' ? 'orange' : 'grey'
  const reviewStatus = (field: SkuMasterField) => {
    if (field.status === 'conflict') return <Tag color="red" size="small">有冲突</Tag>
    if (field.status === 'pending_confirmation') return <Tag color="orange" size="small">待确认</Tag>
    if (field.local_differs_from_confirmed) return <Tag color="orange" size="small">资料已修改</Tag>
    if (field.confirmed_version > 0) return <Tag color="green" size="small">已归档</Tag>
    return <Tag color="grey" size="small">未归档</Tag>
  }

  /**
   * 一行一项，而不是四列表格：
   * 用户先看字段名、当前值、为什么需要处理；来源和归档版本作为次要信息。
   * 这样 1280/1440 下不会再把状态列挤到横向滚动区。
   */
  const renderReviewRow = (field: SkuMasterField, muted = false) => (
    <div
      className={`sku-review-row${muted ? ' is-muted' : ''}${field.status === 'conflict' ? ' is-conflict' : ''}`}
      key={field.field_name}
    >
      {canManage && (
        <Checkbox
          className="sku-review-check"
          aria-label={`选择${field.field_label}`}
          checked={confirmFields.includes(field.field_name)}
          onChange={(event) =>
            setConfirmFields((previous) =>
              event.target.checked
                ? [...new Set([...previous, field.field_name])]
                : previous.filter((name) => name !== field.field_name),
            )
          }
        />
      )}
      <div className="sku-review-row-copy">
        <div className="sku-review-row-top">
          <strong>{field.field_label}</strong>
          {FREIGHT_FIELD_NAMES.includes(field.field_name) && <span className="sku-review-freight">用于运费</span>}
          {reviewStatus(field)}
        </div>
        <div className="sku-review-row-value">{displayValue(field.local_value)}</div>
        <div className="sku-review-row-meta">
          <span>
            {field.confirmed_version > 0
              ? `上次归档：${field.confirmed_value ?? '空值'}（v${field.confirmed_version}）`
              : '尚未归档'}
          </span>
          <span>{field.source_system ? `来源：${sourceLabel(field)} · ${field.source_status}` : '本地资料，无外部来源'}</span>
        </div>
      </div>
    </div>
  )

  const renderSourceField = (field: SkuMasterField) => (
    <div className="sku-source-field-row" key={field.field_name}>
      <div className="sku-source-field-label">{field.field_label}</div>
      <div className="sku-source-field-value">{displayValue(field.local_value)}</div>
      <div className="sku-source-field-source">
        <strong>{sourceLabel(field)}</strong>
        {field.source_system && <small>{field.source_value ?? '未提供来源值'} · {field.source_status}</small>}
      </div>
      <div className="sku-source-field-authority">
        <span>{field.authority_label === '未拍板' ? '未指定' : field.authority_label}</span>
        {canManage && (
          <Button
            size="small"
            theme="borderless"
            onClick={async () => {
              const next = await notePrompt.ask({
                title: '设置维护依据',
                label: '维护依据',
                description: '这个字段以谁的值为准（例如「供应商官网」「采购确认单」）；留空表示还没拍板。',
                defaultValue: field.authority ?? field.source_system ?? '',
                required: false,
                maxLength: 60,
                okText: '保存',
              })
              if (next !== null) authorityMutation.mutate({ fieldName: field.field_name, authority: next || null })
            }}
          >
            设置
          </Button>
        )}
      </div>
      <div className="sku-source-field-time">
        {field.source_updated_at ? formatBeijingTime(field.source_updated_at) : '未记录'}
      </div>
    </div>
  )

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
      // 列头原来留空，可这一格夹在「状态」和「成本状态」中间，
      // 下面孤零零一个「来源 / 差异」，读起来像状态的一部分（2026-11-20 截图）。
      // 补一个「主数据」把它认回来。
      title: '主数据',
      // 138 的时候这一格还被表格挤到 ~80 宽，「来源/待核实/差异」折成三行，
      // 每行的行高被它一个人撑到 96（2026-11-20 巡检）。文案收成「来源 / 差异」，
      // 再 nowrap 锁一行 —— 点开面板里「来源、待核实、差异」三块一样都在。
      width: 104,
      render: (_: unknown, record: Sku) => (
        <button type="button" className="crm-text-action"
          style={{ color: 'var(--crm-primary)', whiteSpace: 'nowrap' }}
          onClick={() => {
            setResolutions({})
            setNotes({})
            confirmDiffMutation.reset()
            setMasterSku(record)
            // 每次打开都重置为默认勾选（对客三字段）：
            // 上一次的勾选残留会造成"以为只确认重量、结果把名称也确认了"这类误操作。
            setConfirmFields([...QUOTE_FIELD_NAMES])
            setShowConfirmed(false)
          }}
        >
          来源 / 差异
        </button>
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
      {notePrompt.node}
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
          // 与上面各列 width **之和一致**（994）。列宽总和才是真实内容宽度，
          // `scroll.x` 必须对齐它；写大了会在 1440 窗口下多出横向滚动条。
          scroll={{ x: 994 }}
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
        }} onImages={setImageSku} onMaster={(sku) => {
          setResolutions({})
          setNotes({})
          confirmDiffMutation.reset()
          setMasterSku(sku)
          setConfirmFields([...QUOTE_FIELD_NAMES])
          setShowConfirmed(false)
        }} onToggle={(sku) => toggleMutation.mutate({ id: sku.id, enable: sku.status !== 'active' })} />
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

      {/*
        第八批 §8.14：每个关键字段的**来源、更新时间、外部身份与人工确认版本**，
        以及待确认差异的人工核定入口。
        来源未核实一律显示「待核实」、权威归属未定显示「未拍板」——
        这两句话来自后端数据（`source_status` / `authority_label`），不是页面写死的文案。
      */}
      <Modal
        title="商品资料核对"
        visible={masterSku !== null}
        width={MASTER_MODAL_WIDTH}
        style={{ maxWidth: 'calc(100vw - 40px)' }}
        footer={masterQuery.data && !masterQuery.isError ? (
          canManage ? (
            <div className="sku-review-footer">
              <div className="sku-review-footer-copy">
                <span>已选 <strong>{confirmFields.length}</strong> 项资料</span>
                <span className="sku-review-muted">
                  {confirmFields.length ? '归档只记录本次核对结果，不改当前值' : '先勾选要归档的资料'}
                </span>
              </div>
              <Popconfirm
                title="核对并归档选中资料？"
                content={`将按当前本地值确认这 ${confirmFields.length} 个字段。`}
                onConfirm={() => {
                  if (!masterSku || !confirmFields.length) return
                  confirmLocalMutation.mutate({ skuId: masterSku.id, fields: confirmFields })
                }}
              >
                <Button
                  type="primary"
                  theme="solid"
                  disabled={!confirmFields.length}
                  loading={confirmLocalMutation.isPending}
                >
                  核对并归档选中资料
                </Button>
              </Popconfirm>
            </div>
          ) : (
            <div className="sku-review-footer is-readonly">只读权限：可以查看资料和来源，不能归档。</div>
          )
        ) : null}
        onCancel={() => setMasterSku(null)}
      >
        {masterQuery.isLoading && <div className="sku-review-loading">加载中…</div>}
        {masterQuery.isError && emptyTextNode(masterQuery, '暂无主数据资料')}
        {masterQuery.data && !masterQuery.isError && (
          <div className="sku-review-panel">
            <div className="sku-review-head">
              <div className="sku-review-head-copy">
                <div className="sku-review-title-row">
                  <h2>{masterSku?.name || masterSku?.sku_code || 'SKU'}</h2>
                  {masterSku && <span className="sku-review-code">{masterSku.sku_code}</span>}
                </div>
                <p className="sku-review-status-line">
                  {quoteFieldStatus}
                  {changedSinceConfirm.length > 0 && ` · ${changedSinceConfirm.length} 项归档后已修改`}
                </p>
              </div>
              <div className="sku-review-head-stats">
                <div className={needsReviewFields.length ? 'is-warn' : 'is-ok'}>
                  <strong>{needsReviewFields.length}</strong>
                  <span>待处理</span>
                </div>
                <div>
                  <strong>{confirmedFields.length}</strong>
                  <span>已归档</span>
                </div>
                <div className={masterQuery.data.pending_diff_count > 0 ? 'is-warn' : 'is-ok'}>
                  <strong>{masterQuery.data.pending_diff_count}</strong>
                  <span>来源差异</span>
                </div>
              </div>
            </div>

            <Tabs type="line" defaultActiveKey="review" key={masterSku?.id}>
              <Tabs.TabPane tab="资料核对" itemKey="review">
                {masterQuery.data.pending_diffs.length > 0 && (
                  <section className="sku-master-differences sku-review-diff-section" aria-label="待确认差异">
                    <p className="sku-review-diff-hint">先处理这些来源差异，再核对并归档本地资料。</p>
                    <div className="sku-master-diff-heading">
                      <strong>待确认差异（{masterQuery.data.pending_diff_count}）</strong>
                      <span>
                        {masterQuery.data.latest_confirmed_version > 0
                          ? `最近已确认版本 v${masterQuery.data.latest_confirmed_version}`
                          : '暂无人工确认版本'}
                      </span>
                    </div>
                    {masterQuery.data.pending_diffs.map((diff: SkuMasterDiff) => {
                      const resolution = resolutions[diff.id] ?? ''
                      const note = notes[diff.id] ?? ''
                      const blockedReason = !diff.allowed_resolutions.includes(resolution)
                        ? '先选择如何处理这条差异'
                        : diff.requires_note && !note.trim()
                          ? '请填写核定依据，例如核对了哪份资料'
                          : ''
                      const effect = diff.field_name && resolution === 'keep_local'
                        ? '保留当前本地值，并将它记为确认值。'
                        : diff.field_name && resolution === 'take_external'
                          ? '来源符合该字段的维护规则时，会用外部值更新本地资料并记录确认版本。'
                          : ''
                      return (
                        <div key={diff.id} className="sku-master-diff">
                          <div className="sku-master-diff-heading">
                            <strong>{diff.field_label || 'SKU 资料'}</strong>
                            <Tag color="orange">{DIFF_TYPE_LABELS[diff.diff_type] ?? diff.diff_type}</Tag>
                          </div>
                          <dl className="sku-master-diff-values">
                            <div>
                              <dt>本地值</dt>
                              <dd>{String(diff.current_value ?? '未填写')}</dd>
                            </div>
                            <div>
                              <dt>外部来源值{diff.system_type ? `（${diff.system_type}）` : ''}</dt>
                              <dd>{String(diff.incoming_value ?? '空值')}</dd>
                            </div>
                          </dl>
                          {canManage ? (
                            <>
                              <div className="sku-master-diff-fields">
                                <div>
                                  <FormLabel required>处理方式</FormLabel>
                                  <Select
                                    aria-label="处理方式"
                                    style={{ width: '100%' }}
                                    placeholder="选择处理方式"
                                    value={resolution}
                                    onChange={(value: unknown) =>
                                      setResolutions((previous) => ({ ...previous, [diff.id]: String(value) }))
                                    }
                                    optionList={diff.allowed_resolutions.map((item) => ({
                                      value: item,
                                      label: RESOLUTION_LABELS[item] ?? item,
                                    }))}
                                  />
                                </div>
                                <div>
                                  <FormLabel required={diff.requires_note}>{diff.requires_note ? '核定依据' : '备注（可选）'}</FormLabel>
                                  <Input
                                    aria-label={diff.requires_note ? '核定依据' : '备注'}
                                    placeholder={diff.requires_note ? '必填，例如已核对样品标签' : '例如已与产品负责人确认'}
                                    value={note}
                                    onChange={(value: string) => setNotes((previous) => ({ ...previous, [diff.id]: value }))}
                                  />
                                </div>
                              </div>
                              {effect && <p className="sku-master-diff-detail">{effect}</p>}
                              <GuardedButton
                                action="确认结论"
                                theme="outline"
                                disabled={Boolean(blockedReason)}
                                blockedReasons={blockedReason ? [blockedReason] : []}
                                loading={confirmDiffMutation.isPending}
                                onClick={() => confirmDiffMutation.mutate({ diffId: diff.id, resolution, note })}
                              >
                                确认结论
                              </GuardedButton>
                            </>
                          ) : (
                            <p className="sku-master-diff-detail">需要产品维护权限才能核定。可以请产品负责人核对这条差异。</p>
                          )}
                          {confirmDiffMutation.error && confirmDiffMutation.variables?.diffId === diff.id && (
                            <Banner type="danger" fullMode={false} closeIcon={null} description={confirmDiffMutation.error.message}>
                              <Button theme="borderless" loading={masterQuery.isFetching} onClick={async () => {
                                const result = await masterQuery.refetch()
                                if (result.isError) {
                                  Toast.error(result.error.message)
                                  return
                                }
                                setResolutions((previous) => ({ ...previous, [diff.id]: '' }))
                                confirmDiffMutation.reset()
                              }}>刷新差异</Button>
                            </Banner>
                          )}
                        </div>
                      )
                    })}
                  </section>
                )}

                {needsReviewFields.length > 0 ? (
                  <section className="sku-review-section">
                    <div className="sku-review-section-head">
                      <div>
                        <h3>待处理资料</h3>
                        <p>未归档、归档后已修改，或来源有冲突的字段。</p>
                      </div>
                    </div>
                    <div className="sku-review-list">
                      {needsReviewFields.map((field) => renderReviewRow(field))}
                    </div>
                  </section>
                ) : (
                  <div className="sku-review-all-good">
                    <strong>
                      {masterQuery.data.pending_diffs.length > 0
                        ? '本地资料已归档，来源差异仍需处理'
                        : '当前资料已全部归档'}
                    </strong>
                    <span>
                      {masterQuery.data.pending_diffs.length > 0
                        ? '上面的差异处理完后，再检查本地值是否需要重新归档。'
                        : '没有待处理项；如需重新确认，展开下面的已归档资料。'}
                    </span>
                  </div>
                )}

                {confirmedFields.length > 0 && (
                  <section className="sku-review-section">
                    <button
                      type="button"
                      className="sku-review-collapse"
                      aria-expanded={showConfirmed}
                      onClick={() => setShowConfirmed((previous) => !previous)}
                    >
                      <span>已归档资料</span>
                      <span>
                        {confirmedFields.length} 项
                        <span className="sku-review-collapse-action">{showConfirmed ? '收起' : '展开'}</span>
                      </span>
                    </button>
                    {showConfirmed && (
                      <div className="sku-review-list is-confirmed">
                        {confirmedFields.map((field) => renderReviewRow(field, true))}
                      </div>
                    )}
                  </section>
                )}
              </Tabs.TabPane>

              <Tabs.TabPane tab="来源记录" itemKey="sources">
                <p className="sku-review-source-note">
                  商品关联和字段来源分开记录；已关联聚水潭，不代表每个字段都已核对来源。
                </p>

                <section className="sku-review-section">
                  <div className="sku-review-section-head">
                    <div>
                      <h3>已关联的外部商品</h3>
                      <p>用于核对编码、名称和来源状态。</p>
                    </div>
                  </div>
                  {identityQuery.isLoading ? (
                    <p className="sku-review-loading-inline">加载中…</p>
                  ) : identityQuery.isError ? (
                    <p className="sku-review-error-inline">来源记录读取失败，请稍后重试。</p>
                  ) : (identityQuery.data?.items ?? []).length === 0 ? (
                    <div className="sku-review-empty-line">暂无外部来源记录；这不影响本地资料核对。</div>
                  ) : (
                    <div className="sku-source-cards">
                      {(identityQuery.data?.items ?? []).map((source) => (
                        <div className="sku-source-card" key={source.id}>
                          <div className="sku-source-card-main">
                            <div className="sku-source-card-title">
                              <strong>{source.system_type === 'JST' ? '聚水潭' : source.system_type}</strong>
                              <span>{source.external_code}</span>
                              <Tag color={identityStatusColor(source.match_status)} size="small">
                                {identityStatusLabel(source.match_status)}
                              </Tag>
                            </div>
                            <div className="sku-source-card-name">{source.external_name || '未提供外部名称'}</div>
                            <div className="sku-source-card-meta">
                              {source.last_seen_at && <span>最近同步 {formatBeijingTime(source.last_seen_at)}</span>}
                              {source.match_basis && <span>{source.match_basis}</span>}
                            </div>
                          </div>
                          {canManage && (
                            <div className="sku-source-card-actions">
                              {source.match_status === 'pending' && (
                                <Button size="small" theme="borderless" onClick={() => identityActionMutation.mutate({ action: 'replay', source })}>
                                  重放匹配
                                </Button>
                              )}
                              {source.match_status !== 'stopped' && (
                                <>
                                  <Button size="small" theme="borderless" onClick={() => identityActionMutation.mutate({ action: 'rename', source })}>
                                    登记改码
                                  </Button>
                                  <Button size="small" theme="borderless" type="danger" onClick={() => identityActionMutation.mutate({ action: 'stop', source })}>
                                    标记停用
                                  </Button>
                                </>
                              )}
                            </div>
                          )}
                        </div>
                      ))}
                    </div>
                  )}
                </section>

                <section className="sku-review-section">
                  <div className="sku-review-section-head">
                    <div>
                      <h3>
                        字段来源与维护依据
                        <HelpTip
                          forLabel="维护依据"
                          text="这个字段以哪个系统为准。空着表示还没拍板，暂时按当前值使用。"
                        />
                      </h3>
                      <p>来源未核实时不默认任一系统为权威；维护依据空着表示还没拍板。</p>
                    </div>
                  </div>
                  <div className="sku-source-field-list">
                    <div className="sku-source-field-row is-head" aria-hidden>
                      <span>资料项</span>
                      <span>当前资料</span>
                      <span>字段来源</span>
                      <span>维护依据</span>
                      <span>来源更新时间</span>
                    </div>
                    {masterQuery.data.fields.map((field) => renderSourceField(field))}
                  </div>
                </section>

                {masterQuery.data.notes.length > 0 && (
                  <details className="sku-review-notes">
                    <summary>处理说明</summary>
                    <ul>
                      {masterQuery.data.notes.map((note) => <li key={note}>{note}</li>)}
                    </ul>
                  </details>
                )}
              </Tabs.TabPane>
            </Tabs>
          </div>
        )}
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
