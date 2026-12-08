/* 2026-12-08 主人拍板：ERP（聚水潭）原名里的 # 在显示层统一清洗。
   规则：数字后的 # → 「号」（80#紫悦舒眠 → 80号紫悦舒眠）；
   数字前的 # → 数字后加「号」（保温盖#70 → 保温盖70号）；其余孤立 # 删除。
   数据库与聚水潭同步原文不动，对账 / ERP 匹配不受影响；
   合同导出等对外文本由后端生成、不走本函数，保留 ERP 原文。
   搜索配套：后端产品 / SKU 关键词同时匹配 replace(name,'#','号')，
   所以打「80号」和打「80#」都能搜到。 */
export function displayName(name: string | null | undefined): string {
  if (!name) return ''
  return name
    .replace(/(\d)\s*#/g, '$1号')
    .replace(/#\s*(\d)/g, '$1号')
    .replace(/#/g, '')
}