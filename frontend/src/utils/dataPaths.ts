// Static data files shipped with the site (frontend/public/...).
// BASE_URL is '/' on Firebase Hosting and '/<repo>/' on GitHub Pages, so every
// fetch of a public file goes through publicUrl().

export function publicUrl(path: string): string {
  const base = import.meta.env.BASE_URL || '/'
  return `${base.endsWith('/') ? base : `${base}/`}${path.replace(/^\/+/, '')}`
}

export const DATA_FILES = {
  historyInfo: 'data/history-info.json',
  params: 'data/params.json',
  predictions: 'data/predictions.json',
  summary: 'data/summary.json',
  history1h: 'data/history/Binance_ETHUSDT_1h.csv',
  history1d: 'data/history/Binance_ETHUSDT_d.csv',
} as const

export async function fetchJson<T>(path: string): Promise<T> {
  const res = await fetch(publicUrl(path))
  if (!res.ok) throw new Error(`HTTP ${res.status} for ${path}`)
  return res.json() as Promise<T>
}
