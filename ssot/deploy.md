---
title: K-Line Prediction — Deploy Checklist
type: ruleset
tags: [K-Line-Prediction, Deploy, StaticSite, GitHubActions]
updated: 2026-12-22
---

## Summary

The site is fully static (since the static-site migration, 2026-12). There is no
Cloud Run service, no Firestore and no Docker image. GitHub Actions builds the
frontend with the committed data and deploys it.

## How a deploy happens

- `.github/workflows/deploy-site.yml` builds `frontend/dist` and deploys it to the
  host named by the repository variable `DEPLOY_TARGET`:
  - `pages` → GitHub Pages (base path `/<repo>/`, override with variable `SITE_BASE`)
  - `firebase` → Firebase Hosting, static files only; needs secret `FIREBASE_SERVICE_ACCOUNT`
  - unset → build only
- It runs on every push to `main` (code changes), and is called at the end of
  `daily.yml` (new data) and `weekly-optimize.yml` (new params).

## Data files (written by Actions, read by the site)

| File | Writer |
|---|---|
| `history_database/Binance_ETHUSDT_{1h,d}.csv` | `scripts/scrape_history.py` (copied into `frontend/public/data/history/` at build time) |
| `frontend/public/data/predictions.json` | `scripts/daily_predict.py`, `scripts/historical_backtest.py` |
| `frontend/public/data/summary.json` | same |
| `frontend/public/data/params.json` | `scripts/weekly_optimize.py` (absent = defaults 180 / 0.4 / 10) |
| `frontend/public/data/optimize-runs.json` | `scripts/weekly_optimize.py` |
| `frontend/public/data/history-info.json` | `scripts/export_site_data.py` |

## Checklist before merging a deploy-affecting PR

1. `cd backend && pytest` (Python jobs).
2. `cd frontend && npx tsc --noEmit && npx vitest run && npm run build`.
3. After changing `backend/predictor.py`, regenerate the browser parity fixture:
   `python backend/tests/fixtures/generate_predictor_parity_cases.py`, then run
   `npx vitest run src/__tests__/predictor.parity.test.ts`.
4. Building with `VITE_BASE=/k-line-prediction/` must work when the target is Pages
   (all public-file fetches go through `utils/dataPaths.ts::publicUrl`).
