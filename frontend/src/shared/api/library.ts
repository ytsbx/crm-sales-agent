import { api } from './client'

export interface LibraryMaterialFile {
  file_id: number
  file_name: string
  mime_type?: string | null
  size: number
  uploaded_at?: string | null
}

export interface LibraryMaterial {
  id: number
  title: string
  doc_type: string
  doc_type_label: string
  version: number
  is_current: boolean
  file?: LibraryMaterialFile | null
  uploaded_by: number | null
  created_by?: number | null
  uploader_name?: string | null
  created_at: string
  /** 回收站列表里才有；正常列表为空。 */
  deleted_at?: string | null
}

/** 资料库列表：只返回培训资料，不含合同模板/月结协议。 */
export function listLibraryMaterials() {
  return api.get<LibraryMaterial[]>('/library/materials')
}

/** 文件先走 `/files/upload`，这里只登记标题和文件 id。 */
export function createLibraryMaterial(payload: { title: string; file_id: number }) {
  return api.post<LibraryMaterial>('/library/materials', payload)
}

/** 软删除：移入回收站，原文件保留。 */
export function deleteLibraryMaterial(materialId: number) {
  return api.delete<null>(`/library/materials/${materialId}`)
}

/** 从回收站恢复培训资料。 */
export function restoreLibraryMaterial(materialId: number) {
  return api.post<LibraryMaterial>(`/library/materials/${materialId}/restore`, {})
}
