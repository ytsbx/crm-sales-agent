import { Checkbox, Input } from '@douyinfe/semi-ui'
import type { Person } from './inquiry-contacts'

export default function InquiryContacts({ rows, disabled, change, failed, choices, selected, toggle }: {
  rows: Person[]; disabled: boolean; change: (rows: Person[]) => void; failed: boolean
  choices: string[]; selected: boolean[]; toggle: (index: number, checked: boolean) => void
}) {
  return <div className="inq-contacts">
    <div className="inq-contact-line"><span>联系人</span><span>联系电话</span></div>
    {rows.map((row, index) => <div className="inq-contact-entry" key={index}>
      <div className="inq-contact-line">
        <Input aria-label={'联系人 ' + (index + 1)} placeholder="填写姓名" value={row.name} disabled={disabled}
          onChange={name => change(rows.map((person, i) => i === index ? {...person, name} : person))} />
        <Input aria-label={'联系电话 ' + (index + 1)} placeholder="填写联系电话" value={row.mobile} disabled={disabled}
          onChange={mobile => change(rows.map((person, i) => i === index ? {...person, mobile} : person))} />
      </div>
      <div className="inq-contact-choice">
        <Checkbox checked={selected[index]} disabled={disabled || !!choices[index]}
          onChange={event => toggle(index, !!event.target.checked)}>添加到客户档案</Checkbox>
        <small>{choices[index] || '提交至天初 OA 成功后新增，保存草稿不添加'}</small>
      </div>
    </div>)}
    {failed && <small role="alert">未能读取客户档案，当前填写仅用于本次询价。</small>}
  </div>
}
