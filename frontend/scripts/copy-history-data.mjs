#!/usr/bin/env node
/**
 * Copy the history CSVs (history_database/, written by the daily scraper) into
 * public/data/history/ so the static site can serve them to the in-browser
 * predictor. Runs before `vite` and `vite build`; the copies are gitignored.
 */
import { copyFileSync, existsSync, mkdirSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const frontendRoot = resolve(dirname(fileURLToPath(import.meta.url)), '..')
const srcDir = resolve(frontendRoot, '..', 'history_database')
const outDir = resolve(frontendRoot, 'public', 'data', 'history')
const files = ['Binance_ETHUSDT_1h.csv', 'Binance_ETHUSDT_d.csv']

mkdirSync(outDir, { recursive: true })
for (const name of files) {
  const src = resolve(srcDir, name)
  if (!existsSync(src)) {
    console.error(`copy-history-data: missing ${src}`)
    process.exit(1)
  }
  copyFileSync(src, resolve(outDir, name))
}
console.log(`copy-history-data: copied ${files.length} CSVs to public/data/history/`)
