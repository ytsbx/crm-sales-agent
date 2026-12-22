import { useSearchParams } from 'react-router-dom'
import { formatBeijingDate } from '../../shared/beijing-time'

const valid = (v: string) => /^\d{4}-\d\d-\d\d$/.test(v) && v >= '0001-01-01' && Number.isFinite(Date.parse(v)) && new Date(v).toISOString().startsWith(v)

export function usePeriod() {
  const [params, setParams] = useSearchParams()
  const today = formatBeijingDate(new Date())
  const yesterday = new Date(Date.parse(today) - 86_400_000).toISOString().slice(0, 10)
  const month = params.get('month') || ''
  const day = params.get('day') || ''
  const from = params.get('from') || ''
  const to = params.get('to') || ''
  const mode = valid(day) ? 'day' : valid(from) && valid(to) && from <= to ? 'range' : 'month'
  const current = today.slice(0, 7)
  const selected = valid(month + '-01') ? month : current
  const first = selected + '-01'
  const last = new Date(first)
  last.setUTCMonth(last.getUTCMonth() + 1, 0)
  const start = mode === 'day' ? day : mode === 'range' ? from : first
  const end = mode === 'day' ? day : mode === 'range' ? to : selected === current ? yesterday : last.toISOString().slice(0,10)
  function update(values: Record<string, string>) {
    const next = new URLSearchParams(params)
    for (const k of ['month','day','from','to']) next.delete(k)
    for (const [k,v] of Object.entries(values)) next.set(k,v)
    setParams(next, { replace: true })
  }
  return { start, end, mode, current, today, yesterday, update }
}

export function PeriodFilter() {
  const {start,end,mode,current,today,yesterday,update} = usePeriod()
  const quarter = String(Math.floor((Number(current.slice(5))-1)/3)*3+1).padStart(2,'0')
  const quarterStart = today.slice(0,5) + quarter + '-01'
  const yearStart = today.slice(0,5) + '01-01'
  const previous = new Date(current + '-01')
  previous.setUTCMonth(previous.getUTCMonth()-1)
  const prev = previous.toISOString().slice(0,7)
  return <div className="sales-period">
    <div role="group" aria-label="统计周期">
      <button aria-pressed={mode==='month'} onClick={()=>update({month:start.slice(0,7)})}>按月</button>
      <button aria-pressed={mode==='day'} onClick={()=>update({day:end})}>按日</button>
      <button aria-pressed={mode==='range'} onClick={()=>update({from:start,to:end < start ? start : end})}>自定义</button>
    </div>
    {mode==='month' ? <input type="month" aria-label="统计月份" value={start.slice(0,7)} max={current}
      onChange={e=>{const month=e.target.value; if(valid(month+'-01') && month<=current) update({month})}}/>
      : mode==='day' ? <input type="date" aria-label="统计日期" value={start} max={today}
        onChange={e=>{const day=e.target.value; if(valid(day) && day<=today) update({day})}}/>
      : <><input type="date" aria-label="开始日期" value={start} max={today}
        onChange={e=>{const from=e.target.value; if(valid(from) && from<=today) update({from,to:from>end?from:end})}}/>至
        <input type="date" aria-label="结束日期" value={end} min={start} max={today}
        onChange={e=>{const to=e.target.value; if(valid(to) && to>=start && to<=today) update({from:start,to})}}/></>}
    <button onClick={()=>update({month:prev})}>上月</button>
    <button onClick={()=>update({month:current})}>本月</button>
    <button disabled={quarterStart > yesterday} onClick={()=>update({from:quarterStart,to:yesterday})}>本季度</button>
    <button disabled={yearStart > yesterday} onClick={()=>update({from:yearStart,to:yesterday})}>本年</button>
    {start <= end && <span>统计至 {end}{end === yesterday ? '（昨日）' : end === today ? '（含今日）' : ''}</span>}
  </div>
}
