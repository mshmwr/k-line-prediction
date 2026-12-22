import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import svgr from 'vite-plugin-svgr'
import { resolve } from 'path'

// Base path: '/' for Firebase Hosting or a custom domain; '/<repo>/' for a
// GitHub Pages project site. deploy-site.yml sets VITE_BASE.
export default defineConfig({
  base: process.env.VITE_BASE || '/',
  plugins: [svgr({ svgrOptions: { icon: true } }), react()],
  resolve: {
    alias: {
      '@/content': resolve(__dirname, '../content'),  // K-052: repo-root content/ SSOT
    },
  },
  server: {
    fs: { allow: ['..'] },
  },
  build: {
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (
            id.includes('react-markdown') ||
            id.includes('remark') ||
            id.includes('rehype') ||
            id.includes('unified') ||
            id.includes('micromark') ||
            id.includes('mdast') ||
            id.includes('hast') ||
            id.includes('node_modules/bail') ||
            id.includes('decode-named-character-reference')
          ) {
            return 'vendor-markdown'
          }
          if (id.includes('lightweight-charts')) {
            return 'vendor-charts'
          }
          // ops-web-perf: extract analytics util to break eager vendor-charts preload.
          // ConsentBanner (shell) imports analytics → was pulling page-apppage into the
          // initial preload chain → vendor-charts preloaded on every route unnecessarily.
          // Extracting analytics to its own ~3KB chunk removes vendor-charts + 85KB of
          // page-apppage from the critical preload path. K-ops-web-perf 2026-05-07.
          if (id.includes('/frontend/src/utils/analytics')) {
            return 'utils-analytics'
          }
          if (
            id.includes('node_modules/react/') ||
            id.includes('node_modules/react-dom/') ||
            id.includes('node_modules/react-router')
          ) {
            return 'vendor-react'
          }
          // K-049 Phase 3: route-level chunking. Vite auto-splits lazy()
          // imports, but an explicit page-file branch guarantees a distinct
          // chunk per top-level route (AC-049-SUSPENSE-1: dist/assets/*.js
          // count ≥ 6 = 5 routes + vendor).
          if (
            id.includes('/frontend/src/pages/') ||
            id.includes('/frontend/src/AppPage.tsx')
          ) {
            const match = id.match(/\/(HomePage|AppPage|AboutPage|DiaryPage|BusinessLogicPage)\.tsx/)
            if (match) return `page-${match[1].toLowerCase()}`
          }
        },
      },
    },
  },
  test: {
    environment: 'jsdom',
    globals: true,
    setupFiles: ['./src/setupTests.ts'],
    exclude: ['e2e/**', 'node_modules/**', 'dist/**'],
  },
})
