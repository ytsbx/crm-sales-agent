import { Link } from 'react-router-dom'
const qa = typeof document !== 'undefined' && Boolean(document.querySelector('meta[name="crm-costing-trial"]'))

export const costingTrial = qa || import.meta.env.VITE_COSTING_ENABLED === 'true'

export function CostingTrialLink({ version, item, sample = false }: { version: number; item: number; sample?: boolean }) {
  if (!costingTrial || !Number.isSafeInteger(version) || !Number.isSafeInteger(item) || version < 1 || item < 1) return null
  if (!qa) return <Link className="crm-text-action" style={{ color: 'var(--crm-primary)' }}
    to={`/costing/${sample ? 'sample' : 'quote'}/${version}/${item}`}>定制核价</Link>
  return <a className="crm-text-action" style={{ color: 'var(--crm-primary)' }}
    href={`/trial/${sample ? 'sample/' : ''}${version}/${item}/`}>定制核价</a>
}
