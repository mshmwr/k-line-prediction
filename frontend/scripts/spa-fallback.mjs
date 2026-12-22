#!/usr/bin/env node
/**
 * GitHub Pages has no rewrite rules: copy dist/index.html to dist/404.html so a
 * deep link like /app still loads the React app. Harmless on Firebase Hosting,
 * which rewrites ** to /index.html itself.
 */
import { copyFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const dist = resolve(dirname(fileURLToPath(import.meta.url)), '..', 'dist')
copyFileSync(resolve(dist, 'index.html'), resolve(dist, '404.html'))
console.log('spa-fallback: wrote dist/404.html')
