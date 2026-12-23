import { uploadInBackground } from '../../shared/components/UploadProgress'
import { useRef, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Button, Input, Modal, Popconfirm, Table, Toast } from '@douyinfe/semi-ui'
import { useSearchParams } from 'react-router-dom'

import { LibraryHome } from './SharedMaterials'
import SectionCard from '../../shared/components/SectionCard'
import HelpTip from '../../shared/components/HelpTip'
import { formatBeijingTime } from '../../shared/beijing-time'
import { showDownloadResult } from '../../shared/download-feedback'
import { downloadFile, fileForm } from '../../shared/api/file'
import {
  createLibraryMaterial,
  deleteLibraryMaterial,
  listLibraryMaterials,
  type LibraryMaterial,
} from '../../shared/api/library'
import { usePermissions } from '../../shared/hooks/permissions'
import { useAuthStore } from '../../shared/store/auth'

export default function LibraryPage() {
  return <LibraryHome internal={<InternalMaterials />} />
}

function InternalMaterials() {
  const [searchParams, setSearchParams] = useSearchParams()
  const materialParam = searchParams.get('material')
  const materialId = materialParam && /^\d+$/.test(materialParam) && Number.isSafeInteger(Number(materialParam)) && Number(materialParam) > 0 ? Number(materialParam) : null
  const queryClient = useQueryClient()
  const { can, isAdmin } = usePermissions()
  const userId = useAuthStore((state) => state.user?.id)
  const canUpload = can('order:manage') && can('file:manage')

  const [files, selectFiles] = useState<{file:File; title:string}[]>([])
  const fileInput = useRef<HTMLInputElement>(null)

  const materialsQuery = useQuery({
    queryKey: ['library-materials'],
    queryFn: listLibraryMaterials,
  })
  const linkedMaterial = materialsQuery.data?.find((row) => row.id === materialId)

  function upload() {
    for (const {file,title} of files) {
      uploadInBackground(file,'/files/upload',fileForm(file),['library-materials'],'内部资料',undefined,{
        after: async file_id => { await createLibraryMaterial({title:title.trim(),file_id}) },
      })
    }
    selectFiles([])
  }

  const deleteMutation = useMutation({
    mutationFn: deleteLibraryMaterial,
    onSuccess: () => {
      Toast.success('已移入回收站，可在回收站恢复')
      void queryClient.invalidateQueries({ queryKey: ['library-materials'] })
      void queryClient.invalidateQueries({ queryKey: ['recycle', 'templates'] })
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  const canDelete = (row: LibraryMaterial) => isAdmin || row.uploaded_by === userId

  return (
    <div className="page-container">
      <Modal title={linkedMaterial?.title ?? '查看资料'} visible={materialParam !== null}
        onCancel={() => setSearchParams((current) => { const next = new URLSearchParams(current); next.delete('material'); return next }, { replace: true })}
        footer={null} width={560}>
        {materialId === null ? <p>资料链接无效，请重新打开</p>
          : materialsQuery.isPending ? <p>正在读取资料…</p>
          : materialsQuery.isError ? <p>读取资料失败<Button onClick={() => void materialsQuery.refetch()}>重试</Button></p>
          : !linkedMaterial ? <p>资料已删除或当前账号无权查看</p>
          : <div style={{ display: 'grid', gap: 12 }}>
            <p>版本：{linkedMaterial.version} · 上传人：{linkedMaterial.uploader_name ?? '未记录'}</p>
            <p>{linkedMaterial.file?.file_name ?? '未关联文件'}</p>
            {linkedMaterial.file && <Button theme="solid" type="primary"
              onClick={() => void showDownloadResult(downloadFile(linkedMaterial.file!.file_id, linkedMaterial.file!.file_name))}>下载文件</Button>}
          </div>}
      </Modal>

      <SectionCard className="auto-height">
        <div style={{ display: 'grid', gap: 14 }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 12, color: 'var(--crm-text-3)' }}>
            <span>支持 PDF / Word / PPT / Excel / 图片 / 文本 / ZIP，单个文件不超过系统上传上限</span>
            <HelpTip
              forLabel="资料库"
              text="这里放培训课件、产品资料、流程说明等内部资料；合同模板和月结协议在「合同管理 → 合同资料库」里，不混在一起。删除只移入回收站，原文件会保留"
            />
          </div>

          {canUpload ? (
            <div>
              <Button onClick={()=>fileInput.current?.click()}>选择文件（可多选）</Button>
              <input ref={fileInput} type="file" multiple hidden
                accept=".pdf,.doc,.docx,.ppt,.pptx,.xls,.xlsx,.txt,.md,.csv,.png,.jpg,.jpeg,.webp,.zip"
                onChange={e=>{
                  const added=Array.from(e.target.files ?? [],file=>({file,title:file.name.replace(/\.[^.]+$/, '').slice(0,128)}))
                  selectFiles([...files,...added])
                  e.target.value=''
                }}/>
              <div style={{maxHeight:240,overflow:'auto'}}>
                {files.map(({file,title},i)=><div key={i} style={{display:'flex',gap:12,alignItems:'center',marginBlock:8}}>
                  <span style={{width:'40%',overflowWrap:'anywhere'}}>{file.name}</span>
                  <Input prefix="资料名称" value={title} maxLength={128}
                    onChange={value=>selectFiles(files.map((item,n)=>i===n?{...item,title:value}:item))}/>
                  <Button theme="borderless" onClick={()=>selectFiles(files.filter((_,n)=>i!==n))}>移除</Button>
                </div>)}
              </div>
              {!!files.length && <Button theme="solid" disabled={files.some(item=>!item.title.trim())} onClick={upload}>上传 {files.length} 份资料</Button>}
            </div>
          ) : (
            <div style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
              上传资料需要「订单管理」和「文件管理」权限；没有权限时只能查看和下载已有资料
            </div>
          )}

          <div className="list-search-row" style={{ marginBottom: 0 }}>
            <span className="list-search-note">共 {materialsQuery.data?.length ?? 0} 份培训资料</span>
          </div>

          <Table<LibraryMaterial>
            rowKey="id"
            size="small"
            loading={materialsQuery.isFetching}
            dataSource={materialsQuery.data ?? []}
            empty={materialsQuery.isPending ? '正在读取资料库…' : '资料库还是空的——点「选择文件」上传第一份培训资料'}
            pagination={(materialsQuery.data?.length ?? 0) > 20 ? { pageSize: 20 } : false}
            columns={[
              {
                title: '资料名称',
                dataIndex: 'title',
                width: '36%',
                ellipsis: true,
                render: (value: string, record: LibraryMaterial) => (
                  <div style={{ minWidth: 0 }}>
                    <span className="cell-strong" title={value}>{value}</span>
                    <div style={{ marginTop: 2, fontSize: 11, color: 'var(--crm-text-3)' }}>
                      v{record.version}{record.is_current ? ' · 当前' : ''}
                    </div>
                  </div>
                ),
              },
              {
                title: '原文件',
                dataIndex: 'file',
                width: '30%',
                ellipsis: true,
                render: (value: LibraryMaterial['file']) => {
                  if (!value) return <span style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>—</span>
                  return (
                    <button
                      type="button"
                      className="crm-text-action"
                      title={value.file_name}
                      onClick={() => void showDownloadResult(downloadFile(value.file_id, value.file_name))}
                    >
                      {value.file_name}
                    </button>
                  )
                },
              },
              {
                title: '上传人',
                dataIndex: 'uploader_name',
                width: '14%',
                render: (value: string | null) => value ?? '—',
              },
              {
                title: '上传时间',
                dataIndex: 'created_at',
                width: '16%',
                render: (value: string) => formatBeijingTime(value),
              },
              {
                title: '操作',
                width: '8%',
                render: (_: unknown, record: LibraryMaterial) => {
                  if (!record.file) return <span style={{ color: 'var(--crm-text-3)' }}>—</span>
                  return (
                    <div style={{ display: 'flex', gap: 10 }}>
                      <button
                        type="button"
                        className="crm-text-action"
                        onClick={() => void showDownloadResult(downloadFile(record.file!.file_id, record.file!.file_name))}
                      >
                        下载
                      </button>
                      {canDelete(record) && (
                        <Popconfirm
                          title="把这份资料移入回收站？"
                          content="原文件会保留，可在回收站恢复"
                          onConfirm={() => deleteMutation.mutate(record.id)}
                        >
                          <button type="button" className="crm-text-action" style={{ color: 'var(--crm-danger)' }}>
                            删除
                          </button>
                        </Popconfirm>
                      )}
                    </div>
                  )
                },
              },
            ]}
          />
        </div>
      </SectionCard>
    </div>
  )
}
