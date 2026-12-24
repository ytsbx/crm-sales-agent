import { Input } from '@douyinfe/semi-ui'

import type { Person } from './inquiry-contacts'

export default function InquiryContacts({ rows, disabled, change, failed }: {
  rows: Person[]; disabled: boolean; change: (rows: Person[]) => void; failed: boolean
}) {
  return <div className="inq-contacts">
    <div className="inq-contact-line"><span>联系人</span><span>联系电话</span></div>
    {rows.map((row, index) => <div className="inq-contact-line" key={index}>
      <Input aria-label={'联系人 ' + (index + 1)} placeholder="填写姓名" value={row.name} disabled={disabled}
        onChange={name => change(rows.map((person, i) => i === index ? {...person, name} : person))} />
      <Input aria-label={'联系电话 ' + (index + 1)} placeholder="填写联系电话" value={row.mobile} disabled={disabled}
        onChange={mobile => change(rows.map((person, i) => i === index ? {...person, mobile} : person))} />
    </div>)}
    <small>{failed && '未能读取联系人，请核对后填写。'}修改仅用于本次询价，不影响客户档案。</small>
  </div>
}
