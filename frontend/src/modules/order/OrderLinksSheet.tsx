import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Button, Input, Modal, Select, SideSheet, Table, Tabs, Toast } from '@douyinfe/semi-ui'

import { listCustomers } from '../../shared/api/customer'
import {
  listBuyerLinks, listDrpLinks, listSalesLinks,
  saveBuyerLink, saveDrpLink, saveSalesLink,
  type BuyerLink, type DrpLink, type SalesLink,
} from '../../shared/api/shipment'
import { listUsers } from '../../shared/api/system'

/** 订单中心的「对照维护」抽屉（2026-12-11：独立出货台账取消后，管理动作归到这里）。 */
export default function OrderLinksSheet({ visible, onClose }: { visible: boolean; onClose: () => void }) {
  const queryClient = useQueryClient()
  const [tab, setTab] = useState('buyer')
  const [modal, setModal] = useState<'buyer' | 'drp' | 'sales' | null>(null)
  const [shopId, setShopId] = useState('')
  const [buyerId, setBuyerId] = useState('')
  const [drpId, setDrpId] = useState('')
  const [jstName, setJstName] = useState('')
  const [customerId, setCustomerId] = useState<number | null>(null)
  const [userId, setUserId] = useState<number | null>(null)
  const [keyword, setKeyword] = useState('')

  const buyers = useQuery({ queryKey: ['shipment-buyer-links'], queryFn: () => listBuyerLinks({ page: 1, page_size: 100 }), enabled: visible })
  const drps = useQuery({ queryKey: ['shipment-drp-links'], queryFn: () => listDrpLinks({ page: 1, page_size: 100 }), enabled: visible })
  const sales = useQuery({ queryKey: ['shipment-sales-links'], queryFn: () => listSalesLinks({ page: 1, page_size: 100 }), enabled: visible })
  const customers = useQuery({
    queryKey: ['shipment-customer-search', keyword],
    queryFn: () => listCustomers({ keyword: keyword || undefined, page: 1, page_size: 20 }),
    enabled: modal === 'buyer' || modal === 'drp',
  })
  const users = useQuery({
    queryKey: ['shipment-owner-options'],
    queryFn: () => listUsers({ page: 1, page_size: 200, status: 'active' }),
    enabled: modal === 'sales',
  })

  const closeModal = () => {
    setModal(null); setShopId(''); setBuyerId(''); setDrpId(''); setJstName('')
    setCustomerId(null); setUserId(null); setKeyword('')
  }
  const save = useMutation({
    mutationFn: async () => {
      if (modal === 'buyer') return saveBuyerLink({ shop_id: shopId.trim(), buyer_id: buyerId.trim(), customer_id: customerId as number })
      if (modal === 'drp') return saveDrpLink({ drp_co_id: drpId.trim(), customer_id: customerId as number })
      return saveSalesLink({ jst_name: jstName.trim(), user_id: userId as number })
    },
    onSuccess: () => {
      Toast.success('对照已保存，同键的历史未归属单会一起挂上')
      closeModal()
      void queryClient.invalidateQueries({ queryKey: ['shipment-buyer-links'] })
      void queryClient.invalidateQueries({ queryKey: ['shipment-drp-links'] })
      void queryClient.invalidateQueries({ queryKey: ['shipment-sales-links'] })
      for (const key of ['jst-orders', 'jst-distributors', 'jst-receivables', 'analysis-board', 'customers']) {
        void queryClient.invalidateQueries({ queryKey: [key] })
      }
    },
    onError: (e: Error) => Toast.error(e.message || '保存失败'),
  })
  const canSave = save.isPending === false && (
    (modal === 'buyer' && !!shopId.trim() && !!buyerId.trim() && customerId != null)
    || (modal === 'drp' && !!drpId.trim() && customerId != null)
    || (modal === 'sales' && !!jstName.trim() && userId != null)
  )

  return (
    <SideSheet title="对照维护" visible={visible} onCancel={onClose} width={720}>
      <Tabs activeKey={tab} onChange={(k) => setTab(String(k))}>
        <Tabs.TabPane tab="买家对照" itemKey="buyer">
          <div style={{ marginBottom: 8, fontSize: 13 }}>认领一次自动建立；这里也能手工补。同店铺同买家的出货自动挂该客户</div>
          <Button size="small" onClick={() => setModal('buyer')}>新增对照</Button>
          <Table<BuyerLink> rowKey="id" size="small" pagination={false} style={{ marginTop: 8 }}
            dataSource={buyers.data?.items ?? []} empty="暂无买家对照"
            columns={[
              { title: '店铺', dataIndex: 'shop_id' }, { title: '买家编号', dataIndex: 'buyer_id' },
              { title: '买家名', dataIndex: 'buyer_name', render: (v: string | null) => v || '—' },
              { title: '客户 ID', dataIndex: 'customer_id', width: 100 },
            ]} />
        </Tabs.TabPane>
        <Tabs.TabPane tab="分销商对照" itemKey="drp">
          <div style={{ marginBottom: 8, fontSize: 13 }}>供销单按分销商编号认客户</div>
          <Button size="small" onClick={() => setModal('drp')}>新增对照</Button>
          <Table<DrpLink> rowKey="id" size="small" pagination={false} style={{ marginTop: 8 }}
            dataSource={drps.data?.items ?? []} empty="暂无分销商对照"
            columns={[
              { title: '分销商编号', dataIndex: 'drp_co_id' },
              { title: '分销商名', dataIndex: 'drp_name', render: (v: string | null) => v || '—' },
              { title: '客户 ID', dataIndex: 'customer_id', width: 100 },
            ]} />
        </Tabs.TabPane>
        <Tabs.TabPane tab="业务员映射" itemKey="sales">
          <div style={{ marginBottom: 8, fontSize: 13 }}>聚水潭单上的人名 → CRM 员工；指认后同名历史单一起回填</div>
          <Button size="small" onClick={() => setModal('sales')}>指认业务员</Button>
          <Table<SalesLink> rowKey="id" size="small" pagination={false} style={{ marginTop: 8 }}
            dataSource={sales.data?.items ?? []} empty="暂无映射"
            columns={[
              { title: '聚水潭人名', dataIndex: 'jst_name' },
              { title: 'CRM 员工', dataIndex: 'user_name', render: (v: string | null) => v || '待指认' },
              { title: '来源', dataIndex: 'source', width: 90, render: (v: string) => v === 'auto' ? '自动' : '人工' },
            ]} />
        </Tabs.TabPane>
      </Tabs>

      <Modal title={modal === 'buyer' ? '新增买家对照' : modal === 'drp' ? '新增分销商对照' : '指认业务员'}
        visible={modal != null} okText="保存" okButtonProps={{ disabled: !canSave }}
        confirmLoading={save.isPending} onOk={() => save.mutate()} onCancel={closeModal}>
        <div style={{ display: 'grid', gap: 10 }}>
          {modal === 'buyer' && <>
            <Input value={shopId} onChange={setShopId} placeholder="店铺 ID（必填）" />
            <Input value={buyerId} onChange={setBuyerId} placeholder="买家编号（必填）" />
          </>}
          {modal === 'drp' && <Input value={drpId} onChange={setDrpId} placeholder="分销商编号（必填）" />}
          {modal === 'sales' && <>
            <Input value={jstName} onChange={setJstName} placeholder="聚水潭单上的人名（必填）" />
            <Select filter showClear placeholder="选 CRM 员工" style={{ width: '100%' }}
              value={userId ?? undefined}
              onChange={(v) => setUserId(typeof v === 'number' ? v : null)}
              optionList={(users.data?.items ?? []).map((u) => ({ label: u.name || u.username, value: u.id }))} />
          </>}
          {(modal === 'buyer' || modal === 'drp') && (
            <Select filter remote showClear placeholder="搜索客户名称" style={{ width: '100%' }}
              value={customerId ?? undefined} onSearch={setKeyword}
              onChange={(v) => setCustomerId(typeof v === 'number' ? v : null)}
              loading={customers.isLoading}
              optionList={(customers.data?.items ?? []).map((c) => ({ label: c.name, value: c.id }))} />
          )}
        </div>
      </Modal>
    </SideSheet>
  )
}
