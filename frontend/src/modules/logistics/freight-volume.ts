export function displayVolume(value: number | string) {
  const v = Number(value)
  if (!Number.isFinite(v) || v < 0) return '—'
  return (v > 0 && v < 0.000001 ? '<0.000001' : Number(v.toFixed(6))) + ' m³'
}
