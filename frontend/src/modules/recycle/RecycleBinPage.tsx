import { ProductChoice } from '../../shared/components/ProductChoice'
import { formatBeijingTime } from '../../shared/beijing-time'
/**
 * 回收站。
 *
 * 三块集中在一个页面（主人 2026-10-07 定的口径）：
 *   - 线索：可恢复（复用线索模块现成的删/恢复）
 *   - 产品 / SKU：可恢复。恢复产品会把它名下被删的 SKU **一起**捡回来
 *   - 客户：**只有"直接删除"的能恢复**（2026-10-08 加）。被合并掉的标出
 *     "已并入某某"并给跳转，**不给恢复按钮** —— 它名下已经被搬空，恢复只会得到
 *     一个空壳，还会把"已经被合并"这个事实盖掉。这两类靠 `removed_via` 分。
 *
 * 每个分区的数据各自分页、各自刷新，互不干扰；没有权限的分区直接不显示。
 */

import { useEffect, useMemo, useState, type CSSProperties } from 'react'
import { useDebouncedValue } from '../../shared/use-debounced-value'

/** 卡片按内容收住，不被页面容器拉满（回收站每页最多 10 行，用不着撑整屏）。 */
const HUG = { flex: '0 0 auto' } as CSSProperties
import { useNavigate } from 'react-router-dom'
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Button, Input, Modal, Popconfirm, Select, Table, Tabs, Tag, Toast } from '@douyinfe/semi-ui'

import { emptyText } from '../../shared/hooks/emptyText'
import { api } from '../../shared/api/client'
import { listSamples, restoreSample, type SampleRequestRow } from '../../shared/api/sample'
import type { LibraryMaterial } from '../../shared/api/library'
import type { PageResult } from '../../shared/types'
import MaskedContact from '../../shared/components/MaskedContact'
import FormLabel from '../../shared/components/FormLabel'
import PageHeader from '../../shared/components/PageHeader'
import HelpTip from '../../shared/components/HelpTip'
import SectionCard from '../../shared/components/SectionCard'
import { listUsers } from '../../shared/api/system'
import { usePermissions } from '../../shared/hooks/permissions'
import { useAuthStore } from '../../shared/store/auth'
import {
  isOwnerRequiredError,
  listRecycleCustomers,
  listRecycleLeads,
  listRecycleProducts,
  listRecycleSkus,
  listRecycleTemplates,
  restoreCustomer,
  restoreLead,
  restoreProduct,
  restoreSku,
  type MergeRef,
  type RecycleCustomer,
  type RecycleLead,
  type RecycleProduct,
  type RecycleSku,
  type RemovedVia,
} from '../../shared/api/recycle'

const fmt = (value: string | null) => (value ? formatBeijingTime(value) : '-')

/** 分页参数：四个分区共用一套写法，各存各的页码。 */
function usePageSize(initial = 10) {
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(initial)
  const [keyword, setKeyword] = useState('')
  /* 输入即查（2026-12-08 主人）：input 是框里即时文字，keyword 停 300ms 才提交，
     否则每敲一个字打一次接口 */
  const [input, setInput] = useState('')
  const debouncedInput = useDebouncedValue(input)
  useEffect(() => { setKeyword(debouncedInput.trim()); setPage(1) }, [debouncedInput])
  return {
    page,
    pageSize,
    keyword,
    input,
    search: (value: string) => { setInput(value) },
    setPage,
    // 改每页条数要回到第一页，否则可能停在一个不存在的页码上（表格空）
    changePageSize: (size: number) => {
      setPageSize(size)
      setPage(1)
    },
  }
}

/**
 * 把当前页钳到有效范围内。
 *
 * 为什么必须做：**恢复**会让总数变小。停在最后一页时恢复掉那页唯一的记录，
 * 页码就会落到一个已经不存在的位置上 —— 界面显示"回收站里没有线索"，
 * 右上角却又写着"共 10 条"，看着像数据坏了（实际只是页码没跟上）。
 *
 * 放在"数据刷新之后"做（依赖 total），而不是恢复成功那一刻：那一刻拿不到
 * 新的总数。产品恢复会同时缩短产品、SKU 两张表的记录，所以两张表都要各自钳一次。
 */
function useClampPage(
  total: number | undefined,
  page: number,
  pageSize: number,
  setPage: (page: number) => void,
) {
  useEffect(() => {
    if (total === undefined) return
    const lastPage = Math.max(1, Math.ceil(total / pageSize))
    if (page > lastPage) setPage(lastPage)
  }, [total, page, pageSize, setPage])
}

/** 去向里"打不开的那些情况"该显示什么 —— 别让用户对着空白猜。 */
const MERGE_STATE_TEXT: Record<MergeRef['state'], string> = {
  ok: '-',
  forbidden: '合并目标无查看权限',
  gone: '合并目标已不存在',
  loop: '合并去向异常',
  truncated: '合并链过长，最终去向待核实',
}

/** 链没走通的两种状态：没有可跳转的目标，说明文案本身已经是一句完整的话。 */
const CHAIN_UNRESOLVED: ReadonlyArray<MergeRef['state']> = ['loop', 'truncated']

const HINT: CSSProperties = { color: 'var(--crm-text-3)' }

/**
 * 「这条是怎么没的」的文案。
 *
 * 客户和 SKU 各有自己的两种来源，**同一个 `direct` 在两边叫法不同**
 * （客户是"直接删除"、SKU 是"单独删除"），所以各配一张表，别共用一张。
 */
const CUSTOMER_REMOVED_TEXT: Record<RemovedVia, string> = {
  direct: '直接删除',
  merged: '被合并移除',
  with_product: '-',
}

const SKU_REMOVED_TEXT: Record<RemovedVia, string> = {
  direct: '单独删除',
  with_product: '随产品删除',
  merged: '-',
}

/**
 * 「谁删的」那一栏的统一渲染。
 *
 * 留痕里没有操作人就如实说「历史操作人待核实」——**不拿负责人顶替**：
 * 负责人说的是"这客户归谁管"，跟"谁删的"是两件事，混起来会让人找错人。
 */
const renderDeletedBy = (name: string | null, pending: boolean) =>
  pending
    ? <span style={HINT} title="留痕里没记下当时是谁删的，需要去流水账核实">待核实</span>
    : (name ?? '-')


/** 窄屏（<1200）紧凑列宽开关：回收站各表的列加起来都超过 1024 的内容区
    （线索 870+、产品 870+、SKU 1040+），整张表被裁到卡片外。 */
function useCompactLayout() {
  const [compact, setCompact] = useState(() => window.innerWidth < 1200)
  useEffect(() => {
    const onResize = () => setCompact(window.innerWidth < 1200)
    window.addEventListener('resize', onResize)
    return () => window.removeEventListener('resize', onResize)
  }, [])
  return compact
}

function LeadsPanel() {
  const compact = useCompactLayout()
  const { can } = usePermissions()
  const queryClient = useQueryClient()
  const pager = usePageSize()

  const query = useQuery({
    queryKey: ['recycle', 'leads', pager.page, pager.pageSize, pager.keyword],
    queryFn: () => listRecycleLeads({ page: pager.page, page_size: pager.pageSize, keyword: pager.keyword }),
  })
  // 恢复会让总数变小，停在最后一页时要把页码拉回来（见 useClampPage）
  useClampPage(query.data?.total, pager.page, pager.pageSize, pager.setPage)

  const restoreMutation = useMutation({
    mutationFn: (id: number) => restoreLead(id),
    onSuccess: () => {
      Toast.success('线索已恢复')
      // 恢复之后它就该回到线索列表里 —— 两个列表都要刷
      void queryClient.invalidateQueries({ queryKey: ['recycle', 'leads'] })
      void queryClient.invalidateQueries({ queryKey: ['leads'] })
      void queryClient.invalidateQueries({ queryKey: ['an-leads'] })
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  const columns = [
    {
      title: '线索名称',
      dataIndex: 'name',
      // 宽屏下原来不写宽，Semi 按九列平均分，长名字被截成「苏州线索 24 [...]」；
      // 名称和公司是这行里最长的两段，给足宽度，时间/删除人各让出一点。
      width: compact ? 130 : 200,
      ellipsis: true,
    },
    { title: '公司', dataIndex: 'company_name', width: compact ? 90 : 175, ellipsis: true, render: (v: string | null) => v ?? '-' },
    ...(compact
      ? []
      : [{ title: '联系人', dataIndex: 'contact_name', width: 80, render: (v: string | null) => v ?? '-' }]),
    { title: '手机', dataIndex: 'mobile', width: compact ? 112 : 130, render: (v: string | null) => <MaskedContact value={v} /> },
    { title: '跟进人', dataIndex: 'owner_name', width: compact ? 84 : 110, render: (v: string | null) => v ?? '未分配' },
    {
      title: '原状态',
      dataIndex: 'status_label',
      width: compact ? 88 : 100,
      render: (v: string) => <Tag>{v}</Tag>,
    },
    {
      title: compact ? '删除时间 / 人' : '删除时间',
      dataIndex: 'deleted_at',
      width: compact ? 112 : 150,
      render: (v: string, record: RecycleLead) =>
        compact ? (
          <div style={{ display: 'grid', gap: 2 }}>
            <span title={formatBeijingTime(v)}>{formatBeijingTime(v).slice(0, 10)}</span>
            <span style={{ fontSize: 11, color: 'var(--crm-text-3)' }}>
              {record.deleted_by_name ?? '—'}
            </span>
          </div>
        ) : (
          fmt(v)
        ),
    },
    ...(compact
      ? []
      : [{
          // 线索只可能是被人直接删的，所以没有"删除方式"那一栏 —— 谁删的还是要看
          title: '删除人',
          dataIndex: 'deleted_by_name',
          width: 110,
          render: (v: string | null, record: RecycleLead) =>
            renderDeletedBy(v, record.deleted_by_pending),
        }]),
    ...(can('lead:assign')
      ? [
          {
            title: '操作',
            width: compact ? 82 : 70,
            render: (_: unknown, record: RecycleLead) => (
              <Popconfirm
                title="确认恢复这条线索？"
                content={record.status === 'invalid'
                  ? (record.owner_id != null ? '恢复后由原跟进人继续跟进' : '恢复后回到待领取的线索池')
                  : undefined}
                onConfirm={() => restoreMutation.mutate(record.id)}
              >
                <button type="button" className="crm-text-action">恢复</button>
              </Popconfirm>
            ),
          },
        ]
      : []),
  ]

  return (
    /* 卡片一律按内容收住：回收站每页最多 10 行，加上搜索行、表头、分页条
       也够不满一屏；跟着 .page-container 拉满只会在表格下面留半屏白
       （2026-11-21：3 条记录时整张卡被拉到 976px 高）。 */
    <SectionCard style={HUG}>
      {/* 一个 380 宽的搜索框孤零零占一整行，右边 700 多像素全是白（主人「右边又空」）。
          右边补上条数与范围说明，一眼知道这一屏有多少条、能看到谁的记录。 */}
      <div className="list-search-row">
        <Input showClear value={pager.input} onChange={pager.search} placeholder="搜索线索、公司、联系人或手机" style={{ width: 380 }} />
        <span className="list-search-note">共 {query.data?.total ?? 0} 条 · 只列自己有权查看的删除记录</span>
      </div>
        <Table<RecycleLead>
        className="recycle-table"
        columns={columns}
        dataSource={query.data?.items ?? []}
        loading={query.isLoading}
        rowKey="id"
        empty={emptyText(query, '回收站里没有线索', '被删除的线索会落在这里，随时能取回；客户类只读、不能恢复')}
        pagination={((query.data?.total ?? 0) <= pager.pageSize) ? false : {
          currentPage: pager.page,
          pageSize: pager.pageSize,
          total: query.data?.total ?? 0,
          showSizeChanger: true,
          onPageChange: pager.setPage,
          onPageSizeChange: pager.changePageSize,
        }}
      />
    </SectionCard>
  )
}

function ProductsPanel() {
  const compact = useCompactLayout()
  const { can } = usePermissions()
  const queryClient = useQueryClient()
  const canRestore = can('product:manage')

  const productPager = usePageSize()
  const skuPager = usePageSize()

  const productQuery = useQuery({
    queryKey: ['recycle', 'products', productPager.page, productPager.pageSize, productPager.keyword],
    queryFn: () => listRecycleProducts({ page: productPager.page, page_size: productPager.pageSize, keyword: productPager.keyword }),
  })
  const skuQuery = useQuery({
    queryKey: ['recycle', 'skus', skuPager.page, skuPager.pageSize, skuPager.keyword],
    queryFn: () => listRecycleSkus({ page: skuPager.page, page_size: skuPager.pageSize, keyword: skuPager.keyword }),
  })
  // 产品恢复会**同时**缩短产品和 SKU 两张表的记录，两张表各自钳一次页码
  useClampPage(productQuery.data?.total, productPager.page, productPager.pageSize, productPager.setPage)
  useClampPage(skuQuery.data?.total, skuPager.page, skuPager.pageSize, skuPager.setPage)

  const invalidateAll = () => {
    void queryClient.invalidateQueries({ queryKey: ['recycle', 'products'] })
    void queryClient.invalidateQueries({ queryKey: ['recycle', 'skus'] })
    void queryClient.invalidateQueries({ queryKey: ['products'] })
    void queryClient.invalidateQueries({ queryKey: ['skus'] })
  }

  const restoreProductMutation = useMutation({
    mutationFn: (id: number) => restoreProduct(id),
    onSuccess: (result) => {
      const restored = result.restored_skus.length
      const skipped = result.skipped_skus.length
      if (skipped > 0) {
        // 有被跳过的就如实说清楚，别只说"已恢复"让人以为全好了
        Toast.warning(
          `产品已恢复，连带恢复 ${restored} 个 SKU；有 ${skipped} 个因编码被占用未恢复`,
        )
      } else {
        Toast.success(restored > 0 ? `产品已恢复，连带恢复 ${restored} 个 SKU` : '产品已恢复')
      }
      invalidateAll()
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  const restoreSkuMutation = useMutation({
    mutationFn: (id: number) => restoreSku(id),
    onSuccess: () => {
      Toast.success('SKU 已恢复')
      invalidateAll()
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  const productColumns = [
    { title: '产品名称', dataIndex: 'name', width: compact ? 200 : 230, render: (v: string, row: RecycleProduct) => <ProductChoice src={row.source_image_url}>{v}</ProductChoice> },
    {
      title: '附带 SKU',
      dataIndex: 'deleted_sku_count',
      width: compact ? 96 : 130,
      // 恢复这个产品时会一并捡回来的 SKU 条数，先让人心里有数
      render: (count: number) => (count > 0 ? `${count} 个将一起恢复` : '无'),
    },
    {
      // 时间与人叠成一列：九列并排时「删除人」必被挤到滚动条外
      title: '删除时间 / 人',
      dataIndex: 'deleted_at',
      width: compact ? 118 : 160,
      render: (v: string, record: RecycleProduct) => (
        <div style={{ display: 'grid', gap: 2 }}>
          <span title={formatBeijingTime(v)}>{compact ? formatBeijingTime(v).slice(0, 10) : formatBeijingTime(v)}</span>
          <span style={{ fontSize: 11, color: 'var(--crm-text-3)' }}>
            {record.deleted_by_pending ? '历史操作人待核实' : (record.deleted_by_name ?? '—')}
          </span>
        </div>
      ),
    },
    ...(canRestore
      ? [
          {
            title: '操作',
            width: compact ? 82 : 90,
            render: (_: unknown, record: RecycleProduct) => (
              <Popconfirm title="确认恢复产品及随产品删除的 SKU？" onConfirm={() => restoreProductMutation.mutate(record.id)}>
                <button type="button" className="crm-text-action">恢复</button>
              </Popconfirm>
            ),
          },
        ]
      : []),
  ]

  const skuColumns = [
    { title: '名称', dataIndex: 'name', width: compact ? 160 : 210, render: (v: string | null, row: RecycleSku) => <ProductChoice src={row.source_image_url}>{v || row.sku_code}</ProductChoice> },
    ...(compact
      ? []
      : [{ title: '规格', dataIndex: 'specification', width: 140, render: (v: string | null) => v ?? '-' }]),
    { title: '编码', dataIndex: 'sku_code', width: compact ? 150 : 150 },
    ...(compact
      ? []
      : [{ title: '所属产品', dataIndex: 'product_name', width: 150, render: (v: string | null) => v ?? '-' }]),
    {
      title: '状态',
      dataIndex: 'product_deleted',
      width: compact ? 128 : 150,
      render: (productDeleted: boolean, record: RecycleSku) => {
        if (record.code_occupied) return <Tag color="red">编码被占用</Tag>
        if (productDeleted) return <Tag color="orange">随产品一起恢复</Tag>
        return <Tag>可单独恢复</Tag>
      },
    },
    {
      // 「随产品删除」标成橙色：它直接决定下一步该去恢复**产品**，
      // 而不是对着这条 SKU 点恢复（那样只会得到一句"请先恢复产品"）
      title: '删除方式',
      dataIndex: 'removed_via',
      width: compact ? 118 : 118,
      render: (via: RemovedVia | null) => {
        // 判不出来就说"待核实"，不硬安一个方式（历史数据常是这样）
        if (via === null) return <Tag>待核实</Tag>
        return via === 'with_product' ? (
          <Tag color="orange">{SKU_REMOVED_TEXT[via]}</Tag>
        ) : (
          <Tag>{SKU_REMOVED_TEXT[via]}</Tag>
        )
      },
    },
    {
      // 时间与人叠成一列：九列并排时「删除人」必被挤到滚动条外
      title: '删除时间 / 人',
      dataIndex: 'deleted_at',
      width: compact ? 118 : 160,
      render: (v: string, record: RecycleSku) => (
        <div style={{ display: 'grid', gap: 2 }}>
          <span title={formatBeijingTime(v)}>{compact ? formatBeijingTime(v).slice(0, 10) : formatBeijingTime(v)}</span>
          <span style={{ fontSize: 11, color: 'var(--crm-text-3)' }}>
            {record.deleted_by_pending ? '历史操作人待核实' : (record.deleted_by_name ?? '—')}
          </span>
        </div>
      ),
    },
    ...(canRestore
      ? [
          {
            title: '操作',
            width: compact ? 82 : 90,
            render: (_: unknown, record: RecycleSku) =>
              record.product_deleted ? (
                // 产品还在回收站时单独恢复 SKU 会造出孤儿，这里不给按钮
                <span style={{ color: 'var(--crm-text-3)' }}>-</span>
              ) : (
                <Popconfirm title="确认恢复这条 SKU？" onConfirm={() => restoreSkuMutation.mutate(record.id)}>
                  <button type="button" className="crm-text-action">恢复</button>
                </Popconfirm>
              ),
          },
        ]
      : []),
  ]

  return (
    <>
      <SectionCard title="已删除的产品（恢复时连带恢复它名下的 SKU）" style={HUG}>
        <div className="list-search-row">
          <Input showClear value={productPager.input} onChange={productPager.search} placeholder="搜索产品名称" style={{ width: 380 }} />
          <span className="list-search-note">共 {productQuery.data?.total ?? 0} 条 · 只列自己有权查看的删除记录</span>
        </div>
        <Table<RecycleProduct>
          className="recycle-table"
          columns={productColumns}
          dataSource={productQuery.data?.items ?? []}
          loading={productQuery.isLoading}
          rowKey="id"
          empty={emptyText(productQuery, '回收站里没有产品')}
          pagination={((productQuery.data?.total ?? 0) <= productPager.pageSize) ? false : {
            currentPage: productPager.page,
            pageSize: productPager.pageSize,
            total: productQuery.data?.total ?? 0,
            showSizeChanger: true,
            onPageChange: productPager.setPage,
            onPageSizeChange: productPager.changePageSize,
          }}
        />
      </SectionCard>
      <SectionCard title="已删除的 SKU" style={HUG}>
        <div className="list-search-row">
          <Input showClear value={skuPager.input} onChange={skuPager.search} placeholder="搜索SKU编码、名称或规格" style={{ width: 380 }} />
          <span className="list-search-note">共 {skuQuery.data?.total ?? 0} 条 · 只列自己有权查看的删除记录</span>
        </div>
        <Table<RecycleSku>
          className="recycle-table"
          columns={skuColumns}
          dataSource={skuQuery.data?.items ?? []}
          loading={skuQuery.isLoading}
          rowKey="id"
          empty={emptyText(skuQuery, '回收站里没有 SKU')}
          pagination={((skuQuery.data?.total ?? 0) <= skuPager.pageSize) ? false : {
            currentPage: skuPager.page,
            pageSize: skuPager.pageSize,
            total: skuQuery.data?.total ?? 0,
            showSizeChanger: true,
            onPageChange: skuPager.setPage,
            onPageSizeChange: skuPager.changePageSize,
          }}
        />
      </SectionCard>
    </>
  )
}

function CustomersPanel() {
  const compact = useCompactLayout()
  const navigate = useNavigate()
  const pager = usePageSize()
  const { can } = usePermissions()
  const queryClient = useQueryClient()
  const currentUser = useAuthStore((state) => state.user)
  // 恢复与删除**共用同一档钥匙**（后端也是这么定的）：主管/管理员凭
  // `customer:delete` 按数据范围恢复；业务员凭 `customer:delete_own` 只能恢复
  // **负责人是自己**的客户（2026-11-13 用户确认）。按归属判，不按"谁删的"判。
  const canRestoreAny = can('customer:delete')
  const canRestoreOwn = can('customer:delete_own')
  const canRestoreRow = (record: RecycleCustomer) =>
    canRestoreAny ||
    (canRestoreOwn && record.owner_id != null && record.owner_id === currentUser?.id)
  const showRestoreColumn = canRestoreAny || canRestoreOwn
  // 「恢复时把客户交给别人」= 一次改派，后端**额外**要分配权限（主人口径 2026-10-08）。
  // 界面跟着同一口径给入口：没这个权限就别把选人框弹出来让人白填一遍。
  const canAssign = can('customer:assign')

  const query = useQuery({
    queryKey: ['recycle', 'customers', pager.page, pager.pageSize, pager.keyword],
    queryFn: () => listRecycleCustomers({ page: pager.page, page_size: pager.pageSize, keyword: pager.keyword }),
  })
  useClampPage(query.data?.total, pager.page, pager.pageSize, pager.setPage)

  // 「指定接手人」弹窗只服务一种情况：**原跟进人已停用（或账号没了）** ——
  // 这种客户不指定人就恢复不出来（后端拿 `OWNER_REQUIRED_CODE` 拦）。
  // 其余情况点「恢复」是**一步到位**的，不该多弹一层。
  const [ownerPicker, setOwnerPicker] = useState<RecycleCustomer | null>(null)
  const [pickedOwnerId, setPickedOwnerId] = useState<number | null>(null)
  const [ownerSearch, setOwnerSearch] = useState('')
  const [ownerKeyword, setOwnerKeyword] = useState('')
  const [pickedOwnerOption, setPickedOwnerOption] = useState<{ label: string; value: number } | null>(null)
  useEffect(() => {
    const timer = setTimeout(() => setOwnerKeyword(ownerSearch.trim()), 250)
    return () => clearTimeout(timer)
  }, [ownerSearch])
  const usersQuery = useInfiniteQuery({
    queryKey: ['recycle-owner-options', ownerKeyword],
    initialPageParam: 1,
    queryFn: ({ pageParam }) => listUsers({ status: 'active', keyword: ownerKeyword, page: pageParam, page_size: 20 }),
    getNextPageParam: (lastPage, pages) =>
      pages.reduce((count, page) => count + page.items.length, 0) < lastPage.total && lastPage.items.length > 0
        ? pages.length + 1 : undefined,
    // 真要选人时才去拉名单；不预取后续页。
    enabled: ownerPicker !== null && canAssign,
  })
  const ownerOptions = (usersQuery.data?.pages.flatMap((page) => page.items) ?? [])
    .map((item) => ({ label: `${item.name}（${item.username}）`, value: item.id }))
  if (pickedOwnerOption && !ownerOptions.some((option) => option.value === pickedOwnerOption.value)) {
    ownerOptions.push(pickedOwnerOption)
  }
  const resetOwnerPick = () => {
    setPickedOwnerId(null)
    setPickedOwnerOption(null)
    setOwnerSearch('')
    setOwnerKeyword('')
  }
  const closeOwnerPicker = () => {
    setOwnerPicker(null)
    resetOwnerPick()
  }

  const restoreMutation = useMutation({
    // `ownerId` 只在弹窗里选人时才有值；两个入口共用一次提交与一套刷新
    mutationFn: (vars: { id: number; ownerId?: number | null }) =>
      restoreCustomer(vars.id, vars.ownerId ?? null),
    onSuccess: () => {
      Toast.success('客户已恢复')
      closeOwnerPicker()
      void queryClient.invalidateQueries({ queryKey: ['recycle', 'customers'] })
      void queryClient.invalidateQueries({ queryKey: ['customers'] })
    },
    onError: (error: Error, vars) => {
      // 「还没指定接手人」不是失败，是**这一步还没做完**：把选人框弹出来接着做。
      // 判据认后端给的**错误标识**，不匹配提示文字（文案改了也不会悄悄失效）。
      if (isOwnerRequiredError(error)) {
        if (vars.ownerId != null) {
          // 人已经选过了 → **把他的选择留着**（弹窗不关、选中项不清），只提示一句
          Toast.warning(error.message)
          return
        }
        const target = (query.data?.items ?? []).find((row) => row.id === vars.id)
        if (target && canAssign) {
          resetOwnerPick()
          setOwnerPicker(target)
          Toast.warning(error.message)
          return
        }
      }
      // 其余失败（被合并掉的、没权限、选到的人刚被停用……）原样显示后端那句话，
      // 别把它盖成一句"操作失败"
      Toast.error(error.message)
    },
  })

  /** 点「恢复」：原跟进人不能接手就先选人，否则直接恢复。 */
  const startRestore = (record: RecycleCustomer) => {
    if (record.original_owner_active === false) {
      if (!canAssign) {
        // 换跟进人要分配权限，硬点也是 403 —— 直接说清去找谁，别让人白点一次
        Toast.warning(
          '这条客户的原跟进人已停用，得另指定一位在职的接手人；' +
            '请找有「分配客户」权限的同事处理',
        )
        return
      }
      resetOwnerPick()
      setOwnerPicker(record)
      return
    }
    Modal.confirm({
      title: `确认恢复客户「${record.name}」？`,
      content: '恢复后客户将重新出现在客户中心，并按原归属恢复',
      onOk: () => restoreMutation.mutate({ id: record.id }),
    })
  }

  const submitOwnerPick = () => {
    if (!ownerPicker) return
    if (pickedOwnerId == null) {
      Toast.warning('请选择一位在职的接手人')
      return
    }
    restoreMutation.mutate({ id: ownerPicker.id, ownerId: pickedOwnerId })
  }

  /**
   * 渲染一个「去向」：能打开就给链接，打不开就说明为什么。
   *
   * `name` 可能为空 —— 目标客户不在数据范围内时后端**刻意不下发名字**，
   * 这时候绝不能拿它拼一句"已并入 null"。同理 `id` 为空就不给链接，
   * 免得用户点进一个 404 页面。
   */
  const renderTarget = (ref: MergeRef) => {
    if (ref.id != null) {
      return <button type="button" className="crm-text-action" onClick={() => navigate(`/customers/${ref.id}`)}>{ref.name ?? `客户编号 ${ref.id}`}</button>
    }
    if (ref.name) return <span>{ref.name}</span>
    return <span style={{ color: 'var(--crm-text-3)' }}>{MERGE_STATE_TEXT[ref.state]}</span>
  }

  const columns = [
    // 简称列等同于名称的后半截，占掉 120px 反而把名称挤成「宁波麦隆精…」—— 去掉
    { title: '客户名称', dataIndex: 'name', width: compact ? 118 : 200, ellipsis: true },
    {
      title: '原跟进人',
      dataIndex: 'original_owner_name',
      width: compact ? 100 : 130,
      // "待核实" ≠ "未分配"：前者是合并留痕里没记当时的负责人（只有管理员看得到），
      // 后者是这条客户本来就没有负责人。说成一样的会把人往错的方向带。
      render: (v: string | null, record: RecycleCustomer) => {
        if (record.owner_pending) return '待核实'
        if (!v) return '未分配'
        // 已停用（或账号已不存在）：这条客户恢复时**必须先指定接手人**。
        // 提前标出来 —— 用户点之前就知道会弹选人框，而不是被拒了才知道。
        if (record.original_owner_active === false) {
          return (
            <span>
              {v}
              <span style={{ color: 'var(--crm-text-3)', marginLeft: 4 }}>已停用</span>
            </span>
          )
        }
        return v
      },
    },
    {
      // 客户有两种"没掉"的方式：有人直接删的 / 被合并掉的。从前只能从「去向」那一栏
      // 去猜 —— 现在直接说明。两栏分工：这一栏说**动作**，那一栏说**结果**。
      title: (
        <span className="crm-help-label">
          操作方式
          <HelpTip forLabel="操作方式" text="这条客户是怎么没的：有人直接删除，还是被合并到了另一个客户" />
        </span>
      ),
      dataIndex: 'removed_via',
      width: compact ? 90 : 120,
      render: (via: RemovedVia) =>
        via === 'merged' ? (
          <Tag color="orange">{CUSTOMER_REMOVED_TEXT[via]}</Tag>
        ) : (
          <Tag>{CUSTOMER_REMOVED_TEXT[via]}</Tag>
        ),
    },
    {
      title: (
        <span className="crm-help-label">
          去向
          <HelpTip forLabel="去向" text="客户被并到了哪里。显示「-」表示是直接删除、没有接收方" />
        </span>
      ),
      dataIndex: 'merged_into',
      width: compact ? 128 : 250,
      render: (merged: RecycleCustomer['merged_into'], record: RecycleCustomer) => {
        // 没有去向＝没人接手。操作方式那一栏已经说了"直接删除"，这里不再重复一遍
        if (!merged) return <span style={HINT}>-</span>
        return (
          <div>
            <div>已并入 {renderTarget(merged)}</div>
            {/* A→B→C：B 自己也被并走了。后端只在"最终去处与直接历史不同"时才下发。
                链没走通（成环 / 超过追踪上限）时那句话本身已经说完了去向，不再拼"最终" */}
            {record.final_target ? (
              <div style={{ color: 'var(--crm-text-3)' }}>
                {CHAIN_UNRESOLVED.includes(record.final_target.state)
                  ? MERGE_STATE_TEXT[record.final_target.state]
                  : <>最终 {renderTarget(record.final_target)}</>}
              </div>
            ) : null}
          </div>
        )
      },
    },
    ...(compact
      ? []
      : [{
          // 合并原因：只有被合并掉的才有；直接删除的为空 —— 显示成"—"而不是一个空框
          title: '合并原因',
          dataIndex: 'merge_reason',
          width: 150,
          render: (v: string | null) => v || <span style={HINT}>-</span>,
        }]),
    {
      // 时间与人叠成一列：客户表九列并排时「删除人」会被挤到滚动条外
      title: '删除时间 / 人',
      dataIndex: 'deleted_at',
      width: compact ? 108 : 160,
      render: (v: string, record: RecycleCustomer) => (
        <div style={{ display: 'grid', gap: 2 }}>
          <span title={formatBeijingTime(v)}>{compact ? formatBeijingTime(v).slice(0, 10) : formatBeijingTime(v)}</span>
          <span style={{ fontSize: 11, color: 'var(--crm-text-3)' }}>
            {record.deleted_by_pending ? '历史操作人待核实' : (record.deleted_by_name ?? '—')}
          </span>
        </div>
      ),
    },
    ...(showRestoreColumn
      ? [
          {
            title: '操作',
            width: compact ? 78 : 90,
            render: (_: unknown, record: RecycleCustomer) => {
              // 被合并掉的不给恢复按钮；业务员只看得到自己负责的客户有入口
              if (record.removed_via !== 'direct' || !canRestoreRow(record)) {
                return <span style={{ color: 'var(--crm-text-3)' }}>-</span>
              }
              // 原跟进人已停用的那条会先弹选人框（`startRestore` 里分派）
              return <button type="button" className="crm-text-action" onClick={() => startRestore(record)}>恢复</button>
            },
          },
        ]
      : []),
  ]

  return (
    <>
      <SectionCard title="客户回收站" style={HUG}>
        {/* 说明原来整段塞在卡片标题里：加粗、字号接近区块标题，压得下面唯一一条
            数据抬不起头（2026-11-17 视觉审视 V2-13）。改成普通说明文字，
            真正要紧的两句（不可恢复 / 要先指定接手人）单独加一点色重，而不是整段加粗。 */}
        <p className="card-hint">
          被合并掉的客户会显示「已并入某某」，可点进合并后的客户，那一类不提供恢复；
          直接删除的可以恢复
          <span style={{ color: 'var(--crm-text-2)' }}>
            原跟进人已停用的，恢复时要先指定一位在职的接手人
          </span>
          {canRestoreOwn && !canRestoreAny ? '你只能恢复自己负责的客户' : ''}
        </p>
        <div className="list-search-row">
          <Input showClear value={pager.input} onChange={pager.search} placeholder="搜索客户名称或简称" style={{ width: 380 }} />
          <span className="list-search-note">共 {query.data?.total ?? 0} 条 · 只列自己有权查看的删除记录</span>
        </div>
        <Table<RecycleCustomer>
          className="recycle-table"
          columns={columns}
          dataSource={query.data?.items ?? []}
          loading={query.isLoading}
          rowKey="id"
          empty={emptyText(query, '回收站里没有客户')}
          pagination={((query.data?.total ?? 0) <= pager.pageSize) ? false : {
            currentPage: pager.page,
            pageSize: pager.pageSize,
            total: query.data?.total ?? 0,
            showSizeChanger: true,
            onPageChange: pager.setPage,
            onPageSizeChange: pager.changePageSize,
          }}
        />
      </SectionCard>
      <Modal
        width={520}
        title="指定接手人"
        visible={ownerPicker !== null}
        // 取消不清"已经选过的人"以外的东西；选项本身在这里清掉是安全的
        onCancel={closeOwnerPicker}
        onOk={submitOwnerPick}
        confirmLoading={restoreMutation.isPending}
        okText="恢复并交给这位"
        cancelText="取消"
      >
        <div style={{ display: 'grid', gap: 12 }}>
          <div style={{ fontSize: 13, color: 'var(--crm-text-2)', lineHeight: 1.7 }}>
            客户「{ownerPicker?.name}」的原跟进人
            {ownerPicker?.original_owner_name ? `（${ownerPicker.original_owner_name}）` : ''}
            已停用，照原样恢复出来没人能接手。请指定一位在职的同事：
          </div>
          <div>
            <FormLabel required>接手人</FormLabel>
            <Select
              value={pickedOwnerId ?? undefined}
              onChange={(value) => {
                const id = (value as number | undefined) ?? null
                setPickedOwnerId(id)
                setPickedOwnerOption(ownerOptions.find((option) => option.value === id) ?? null)
              }}
              placeholder="按姓名或登录账号搜索在职同事"
              style={{ width: '100%' }}
              filter
              remote
              onSearch={setOwnerSearch}
              loading={usersQuery.isFetching}
              optionList={ownerOptions}
              outerBottomSlot={usersQuery.isError ? (
                <Button theme="borderless" onClick={() => {
                  if (usersQuery.isFetchNextPageError) void usersQuery.fetchNextPage()
                  else void usersQuery.refetch()
                }}>加载失败，点击重试</Button>
              ) : usersQuery.hasNextPage ? (
                <Button theme="borderless" loading={usersQuery.isFetchingNextPage} onClick={() => {
                  if (!usersQuery.isFetching && ownerSearch.trim() === ownerKeyword) void usersQuery.fetchNextPage()
                }}>加载更多</Button>
              ) : undefined}
            />
          </div>
          <div style={{ fontSize: 12, color: 'var(--crm-text-3)', lineHeight: 1.7 }}>
            恢复后，原本挂在这位原跟进人名下的未完成待办、报价、订单等会跟着一起接过去；
            其他同事手里的活、订单的历史业绩归属一个字不动
          </div>
        </div>
      </Modal>
    </>
  )
}

function SamplesPanel() {
  const { can } = usePermissions()
  const cache = useQueryClient()
  const pager = usePageSize()
  const query = useQuery({ queryKey: ['recycle', 'samples', pager.page, pager.pageSize, pager.keyword],
    queryFn: () => listSamples({ include_deleted: true, page: pager.page, page_size: pager.pageSize, keyword: pager.keyword }) })
  useClampPage(query.data?.total, pager.page, pager.pageSize, pager.setPage)
  const restore = useMutation({ mutationFn: restoreSample,
    onSuccess: () => { Toast.success('样品申请已恢复'); void cache.invalidateQueries({ queryKey: ['recycle', 'samples'] }); void cache.invalidateQueries({ queryKey: ['samples'] }) },
    onError: (error: Error) => Toast.error(error.message) })
  return <SectionCard style={HUG}><div className="list-search-row"><Input showClear value={pager.input} onChange={pager.search} placeholder="搜索客户或商机" style={{ width: 380 }} /><span className="list-search-note">共 {query.data?.total ?? 0} 条 · 只列自己有权查看的删除记录</span></div>
    <Table<SampleRequestRow> className="recycle-table" rowKey="id" dataSource={query.data?.items ?? []} loading={query.isLoading} empty={emptyText(query, '回收站里没有样品')}
      columns={[{ title: '客户', dataIndex: 'customer_name' }, { title: '商机', dataIndex: 'opportunity_title' },
        { title: '跟进人', dataIndex: 'owner_name' }, { title: '原状态', dataIndex: 'status_label' },
        { title: '删除时间', dataIndex: 'deleted_at', render: fmt },
        ...(can('sample:manage') ? [{ title: '操作', render: (_: unknown, row: SampleRequestRow) => row.revision_locked
          ? <span style={HINT}>原版只读</span>
          : <Popconfirm title="确认恢复这张样品申请？" onConfirm={() => restore.mutate(row.id)}><button type="button" className="crm-text-action">恢复</button></Popconfirm> }] : [])]}
      pagination={((query.data?.total ?? 0) <= pager.pageSize) ? false : { currentPage: pager.page, pageSize: pager.pageSize, total: query.data?.total ?? 0, showSizeChanger: true,
        onPageChange: pager.setPage, onPageSizeChange: pager.changePageSize }} />
  </SectionCard>
}

interface RecycleContract { id: number; doc_no: string; title: string; customer_name: string | null; status_label: string; deleted_at: string | null }

function ContractsPanel() {
  const { can } = usePermissions()
  const cache = useQueryClient()
  const pager = usePageSize()
  const query = useQuery({ queryKey: ['recycle', 'contracts', pager.page, pager.pageSize, pager.keyword],
    queryFn: () => api.get<PageResult<RecycleContract>>('/recycle-bin/contracts', { page: pager.page, page_size: pager.pageSize, keyword: pager.keyword }) })
  useClampPage(query.data?.total, pager.page, pager.pageSize, pager.setPage)
  const restore = useMutation({ mutationFn: (id: number) => api.post(id < 0 ? `/contracts/preparations/${id}/restore` : `/contract-documents/${id}/restore`),
    onSuccess: () => { Toast.success('合同已恢复'); void cache.invalidateQueries({ queryKey: ['recycle', 'contracts'] }); void cache.invalidateQueries({ queryKey: ['contract-documents'] }) },
    onError: (error: Error) => Toast.error(error.message) })
  return <SectionCard style={HUG}><div className="list-search-row"><Input showClear value={pager.input} onChange={pager.search} placeholder="搜索合同编号、名称或客户" style={{ width: 380 }} /><span className="list-search-note">共 {query.data?.total ?? 0} 条 · 只列自己有权查看的删除记录</span></div><Table<RecycleContract> className="recycle-table" rowKey="id" dataSource={query.data?.items ?? []} loading={query.isLoading}
    empty={emptyText(query, '回收站里没有合同')} columns={[
      { title: '合同编号', dataIndex: 'doc_no' }, { title: '合同名称', dataIndex: 'title' },
      { title: '客户', dataIndex: 'customer_name' }, { title: '原状态', dataIndex: 'status_label' },
      { title: '删除时间', dataIndex: 'deleted_at', render: fmt },
      ...(can('order:manage') ? [{ title: '操作', render: (_: unknown, row: RecycleContract) => <Popconfirm title="确认恢复这份合同？相关自动待办可能随之恢复" onConfirm={() => restore.mutate(row.id)}><button type="button" className="crm-text-action">恢复</button></Popconfirm> }] : []),
    ]} pagination={((query.data?.total ?? 0) <= pager.pageSize) ? false : { currentPage: pager.page, pageSize: pager.pageSize, total: query.data?.total ?? 0, showSizeChanger: true, onPageChange: pager.setPage, onPageSizeChange: pager.changePageSize }} /></SectionCard>
}

function TemplatesPanel() {
  const { can, isAdmin } = usePermissions()
  const currentUserId = useAuthStore((state) => state.user?.id)
  const cache = useQueryClient()
  const pager = usePageSize()
  const query = useQuery({
    queryKey: ['recycle', 'templates', pager.page, pager.pageSize, pager.keyword],
    queryFn: () => listRecycleTemplates({ page: pager.page, page_size: pager.pageSize, keyword: pager.keyword }),
  })
  useClampPage(query.data?.total, pager.page, pager.pageSize, pager.setPage)

  const restore = useMutation({
    mutationFn: (row: LibraryMaterial) =>
      row.doc_type === 'shared'
        ? api.post('/library/shared/' + row.id + '/trash?restore=true')
        : row.doc_type === 'training'
        ? api.post(`/library/materials/${row.id}/restore`)
        : api.post(`/contract-templates/${row.id}/restore`),
    onSuccess: () => {
      Toast.success('资料已恢复')
      void cache.invalidateQueries({queryKey: ['shared-library']})
      void cache.invalidateQueries({ queryKey: ['recycle', 'templates'] })
      void cache.invalidateQueries({ queryKey: ['library-materials'] })
      void cache.invalidateQueries({ queryKey: ['contract-templates'] })
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  return (
    <SectionCard style={HUG}>
      <div className="list-search-row">
        <Input showClear value={pager.input} onChange={pager.search} placeholder="搜索资料名称" style={{ width: 380 }} />
        <span className="list-search-note">共 {query.data?.total ?? 0} 条</span>
      </div>
      <Table<LibraryMaterial>
        className="recycle-table"
        rowKey="recycleKey"
        dataSource={query.data?.items.map(row => ({...row, recycleKey: row.doc_type + '-' + row.id})) ?? []}
        loading={query.isLoading}
        empty={emptyText(query, '回收站里没有资料文件')}
        columns={[
          { title: '资料名称', dataIndex: 'title', ellipsis: true },
          { title: '类型', dataIndex: 'doc_type_label', width: 100 },
          {
            title: '原文件',
            dataIndex: 'file',
            ellipsis: true,
            render: (file: LibraryMaterial['file'], row: LibraryMaterial & {file_name?: string}) => row.file_name ?? file?.file_name ?? '—',
          },
          { title: '上传人', dataIndex: 'uploader_name', width: 110, render: (value: string | null) => value ?? '—' },
          { title: '删除时间', dataIndex: 'deleted_at', width: 160, render: fmt },
          {
            title: '操作',
            width: 90,
            render: (_: unknown, row: LibraryMaterial) => {
              if (row.doc_type === 'shared') return (
                <Popconfirm title="恢复到共享资料？旧分享链接仍会失效" onConfirm={() => restore.mutate(row)}>
                  <button type="button" className="crm-text-action">恢复</button>
                </Popconfirm>
              )
              if (!can('order:manage')) return <span style={HINT}>无维护权限</span>
              if (!isAdmin && row.created_by !== currentUserId) return <span style={HINT}>仅上传人可恢复</span>
              return (
                <Popconfirm title="确认恢复这份资料？" onConfirm={() => restore.mutate(row)}>
                  <button type="button" className="crm-text-action">恢复</button>
                </Popconfirm>
              )
            },
          },
        ]}
        pagination={((query.data?.total ?? 0) <= pager.pageSize) ? false : {
          currentPage: pager.page,
          pageSize: pager.pageSize,
          total: query.data?.total ?? 0,
          showSizeChanger: true,
          onPageChange: pager.setPage,
          onPageSizeChange: pager.changePageSize,
        }}
      />
    </SectionCard>
  )
}

export default function RecycleBinPage() {
  const { can } = usePermissions()

  // 只把有权限的分区放进 Tab（没权限的接口会 403，不如不显示）
  const tabs = useMemo(
    () =>
      [
        can('quote:manage') ? { tab: '定制询价', itemKey: 'inquiries' } : null,
        can('lead:view') ? { tab: '线索', itemKey: 'leads' } : null,
        can('product:view') ? { tab: '产品', itemKey: 'products' } : null,
        can('customer:view') ? { tab: '客户', itemKey: 'customers' } : null,
        can('order:view') ? { tab: '合同', itemKey: 'contracts' } : null,
        can('order:view') || can('product:view') ? { tab: '资料文件', itemKey: 'templates' } : null,
        can('sample:view') ? { tab: '样品', itemKey: 'samples' } : null,
      ].filter((item): item is { itemKey: string; tab: string } => item !== null),
    [can],
  )

  const [picked, setPicked] = useState<string | null>(null)
  // 默认停在第一个有权限的分区；用户点过之后就用他点的那个
  const activeKey = picked ?? tabs[0]?.itemKey ?? ''

  return (
    <div className="page-container">
      <PageHeader
        title="回收站"
        subtitle="查看和恢复已删除的记录，已合并客户仅支持查看"
      />
      {tabs.length === 0 ? (
        <SectionCard>你没有查看任何回收站分区的权限</SectionCard>
      ) : (
        // 原来 tab 条自己占一张卡、下面的内容又是一张卡，两张卡上下叠着，
        // 中间还留一条缝 —— 看着像「半截卡片」（2026-11-16 巡检）。
        // tab 条改成不带卡片的横条，直接骑在下面那张卡的头上。
        <div className="panel-tabs">
          <Tabs type="line" activeKey={activeKey} onChange={(key) => setPicked(key)} tabList={tabs} />
        </div>
      )}
      {activeKey === 'inquiries' && <InquiriesPanel />}
      {activeKey === 'leads' && <LeadsPanel />}
      {activeKey === 'products' && <ProductsPanel />}
      {activeKey === 'customers' && <CustomersPanel />}
      {activeKey === 'contracts' && <ContractsPanel />}
      {activeKey === 'templates' && <TemplatesPanel />}
      {activeKey === 'samples' && <SamplesPanel />}
    </div>
  )
}

interface DeletedInquiry {
  id: number
  inquiry_no: string | null
  title: string
  version: number
  deleted_at: string
}

function InquiriesPanel() {
  const cache = useQueryClient()
  const pager = usePageSize()
  const query = useQuery({
    queryKey: ['recycle', 'inquiries', pager.page, pager.pageSize, pager.keyword],
    queryFn: () => api.get<PageResult<DeletedInquiry>>('/recycle-bin/inquiries', {
      page: pager.page, page_size: pager.pageSize, keyword: pager.keyword,
    }),
  })
  useClampPage(query.data?.total, pager.page, pager.pageSize, pager.setPage)
  const restore = useMutation({
    mutationFn: (id: number) => api.post(`/custom-inquiries/${id}/restore`),
    onSuccess: () => {
      Toast.success('询价已恢复')
      for (const queryKey of [['recycle', 'inquiries'], ['custom-inquiries'], ['custom-inquiry-summary'], ['inquiry-history']]) {
        void cache.invalidateQueries({ queryKey })
      }
    },
    onError: (error: Error) => Toast.error(error.message),
  })
  const total = query.data?.total ?? 0
  return <SectionCard style={HUG}>
    <div className="list-search-row">
      <Input showClear value={pager.input} onChange={pager.search} placeholder="搜索询价编号或产品名称" style={{ width: 320 }} />
      <span className="list-search-note">共 {total} 条 · 恢复后以版本号最高的询价为当前版本</span>
    </div>
    <Table<DeletedInquiry> className="recycle-table" rowKey="id" dataSource={query.data?.items ?? []}
      loading={query.isLoading} empty={emptyText(query, '暂无已删除的定制询价')}
      columns={[
        { title: '询价编号', dataIndex: 'inquiry_no' },
        { title: '产品名称', dataIndex: 'title' },
        { title: '版本', dataIndex: 'version', render: v => 'V' + v },
        { title: '移入时间', dataIndex: 'deleted_at', render: fmt },
        { title: '操作', render: (_, row) => <Popconfirm title="恢复此版本的询价？" onConfirm={() => restore.mutate(row.id)}>
          <button type="button" disabled={restore.isPending} className="crm-text-action">恢复</button>
        </Popconfirm> },
      ]}
      pagination={total <= pager.pageSize ? false : { currentPage: pager.page, pageSize: pager.pageSize,
        total, showSizeChanger: true, onPageChange: pager.setPage, onPageSizeChange: pager.changePageSize }} />
  </SectionCard>
}
