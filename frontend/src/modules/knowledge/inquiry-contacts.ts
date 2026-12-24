export type Person = { name: string; mobile: string }
type Fields = Record<string, string>

export function inquiryContacts(customer: string, fields: Fields, fallback: Person[]) {
  if (fields.contact_rows) {
    try {
      const rows = JSON.parse(fields.contact_rows)
      if (Array.isArray(rows) && rows.length > 0 && rows.length <= 3 &&
          rows.every(row => typeof row?.name === 'string' && typeof row.mobile === 'string')) return rows as Person[]
    } catch { /* Older drafts still have the combined OA value. */ }
  }
  const saved = fields.customer_contact?.trim()
  if (!saved) return fallback.length ? fallback : [{name: '', mobile: ''}]
  const detail = saved === customer ? '' : saved.startsWith(customer + '、') ? saved.slice(customer.length + 1) : saved
  const parts = detail.split('、')
  const rows: Person[] = []
  for (const part of parts) {
    const last = rows.at(-1)
    const isPhone = /^[+\d＊*()（） -]{5,}$/.test(part)
    if (isPhone && last && !last.mobile) last.mobile = part
    else if (rows.length === 3) return [{ name: detail, mobile: '' }]
    else rows.push(isPhone ? {name: '', mobile: part} : {name: part, mobile: ''})
  }
  return rows
}

export function oaContact(customer: string, rows: Person[]) {
  return [customer, ...rows.flatMap(row => [row.name, row.mobile])].map(s => s.trim()).filter(Boolean).join('、')
}

export function phoneKey(value: string) {
  return value.normalize('NFKC').replace(/[\s()‐‑–—-]/g, '').replace(/^\+86(?=1\d{10}$)/, '')
}

export function contactChoice(person: Person, existing: {mobile?: string | null}[]) {
  const name = person.name.trim()
  const phone = phoneKey(person.mobile)
  if (/[*＊]/.test(name + person.mobile)) return '请填写完整信息'
  if (!name || !/^\+?\d{5,20}$/.test(phone) || name.length > 64 || person.mobile.trim().length > 32)
    return '请填写完整姓名和电话'
  if (existing.some(row => phoneKey(row.mobile || '') === phone)) return '该电话已在客户档案中'
  return ''
}
