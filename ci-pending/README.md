# Pending workflow files

These three files belong in `.github/workflows/`. They were committed here because
the token used to push this branch cannot change files under `.github/workflows/`.

Move them with an account that can (GitHub web UI or local git):

```bash
git mv -f ci-pending/daily.yml .github/workflows/daily.yml
git mv -f ci-pending/deploy-site.yml .github/workflows/deploy-site.yml
git mv -f ci-pending/weekly-optimize.yml .github/workflows/weekly-optimize.yml   # replaces the old one
git rm .github/workflows/scrape-history.yml .github/workflows/daily-predict.yml  # Cloud Run / Firestore jobs
git rm ci-pending/README.md
```

Then set the repository variable `DEPLOY_TARGET` (`pages` or `firebase`).
