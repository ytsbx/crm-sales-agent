import type { ContactPreview } from '../../shared/api/lead'

export default function ContactPreviewPanel({ plan, selected, choose }: {
  plan: ContactPreview
  selected?: number
  choose: (id: number) => void
}) {
  if (plan.action === 'personal') return <p className="workflow-guide">个人客户直接关联本人，不另建联系人。</p>
  const contacts = plan.contacts
  const matched = contacts.find(c => c.id === selected)
  const multiple = plan.action === 'reuse' && contacts.filter(c => c.reasons.length).length > 1
  const message = plan.action === 'skip' ? '线索未填联系人姓名和手机号，仅关联公司。'
    : plan.action === 'create' ? '将在这家公司下新增联系人'
    : matched ? `将关联已有联系人「${matched.name}」，保留原资料`
    : '匹配到多位联系人，请选择本次要关联的人'
  return <section aria-label="联系人核对" style={{fontSize:13, lineHeight:1.65, overflowWrap:'anywhere'}}>
    <strong>已有联系人（{contacts.length}）</strong>
    <div style={{maxHeight:160, overflowY:'auto', marginTop:5}}>
      {!contacts.length && <span className="workflow-guide">公司档案里还没有联系人</span>}
      {[...contacts].sort((a,b) => b.reasons.length - a.reasons.length).map(c => (
        <label key={c.id} style={{display:'flex', alignItems:'center', flexWrap:'wrap', gap:'2px 10px',
          padding:'6px 8px', borderRadius:5, background:selected === c.id ? 'var(--semi-color-primary-light-default)' : undefined}}>
          {multiple && !!c.reasons.length && <input type="radio" name="matched-contact" checked={selected === c.id}
            onChange={() => choose(c.id)} />}
          <strong>{c.name}</strong>
          <span style={{color:'var(--semi-color-text-2)'}}>{[c.title,c.mobile,c.email].filter(Boolean).join(' · ')}</span>
          {!!c.reasons.length && <span style={{color:'var(--semi-color-primary)'}}>{c.reasons.join('、')}一致</span>}
        </label>
      ))}
    </div>
    <div style={{marginTop:10, padding:'10px 12px', borderRadius:8, background:'var(--semi-color-fill-0)'}}>
      <strong>本次线索联系人</strong>
      <div>{[plan.name,plan.mobile,plan.email].filter(Boolean).join(' · ')}</div>
      <div role="status" style={{marginTop:4, color:plan.action === 'reuse' && !matched ? 'var(--semi-color-warning)' : 'var(--semi-color-primary)'}}>{message}</div>
    </div>
  </section>
}
