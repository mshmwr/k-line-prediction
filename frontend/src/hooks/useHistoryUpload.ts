import { useEffect, useState } from 'react'
import { DATA_FILES, fetchJson } from '../utils/dataPaths'

export type HistoryEntry = { filename: string; latest: string | null; bar_count: number; freshness_hours: number | null }
export type HistoryInfo = { '1H': HistoryEntry; '1D': HistoryEntry }

type HistoryInfoFile = Record<'1H' | '1D', { filename: string; earliest: string | null; latest: string | null; bar_count: number }>

/** Whole hours between the latest bar (UTC) and now; mirrors the old /api/history-info. */
export function freshnessHours(latest: string | null, is1d: boolean, now: number = Date.now()): number | null {
  if (!latest) return null
  const iso = is1d ? `${latest.slice(0, 10)}T00:00:00Z` : `${latest.slice(0, 16).replace(' ', 'T')}:00Z`
  const t = Date.parse(iso)
  if (Number.isNaN(t)) return null
  return Math.floor((now - t) / 3600000)
}

export function toHistoryInfo(file: HistoryInfoFile, now: number = Date.now()): HistoryInfo {
  const entry = (tf: '1H' | '1D'): HistoryEntry => ({
    filename: file[tf].filename,
    latest: file[tf].latest,
    bar_count: file[tf].bar_count,
    freshness_hours: freshnessHours(file[tf].latest, tf === '1D', now),
  })
  return { '1H': entry('1H'), '1D': entry('1D') }
}

/**
 * Reads data/history-info.json (written by the daily GitHub Actions job) once on mount.
 * Used on: AppPage
 */
export function useHistoryUpload(): { historyInfo: HistoryInfo | null } {
  const [historyInfo, setHistoryInfo] = useState<HistoryInfo | null>(null)

  useEffect(() => {
    fetchJson<HistoryInfoFile>(DATA_FILES.historyInfo)
      .then(data => setHistoryInfo(toHistoryInfo(data)))
      .catch(() => {})
  }, [])

  return { historyInfo }
}
