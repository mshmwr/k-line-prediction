import { test, expect } from '@playwright/test'
import { mockApis } from './_fixtures/mock-apis.ts'

// The password gate (POST /api/auth + GET /api/business-logic on Cloud Run) was
// removed when the site became fully static: a static site cannot keep a
// password. The route stays, hidden from the nav, with a short notice.

test('/business-logic shows the static-site notice and no password form', async ({ page }) => {
  await mockApis(page)
  await page.goto('/business-logic')
  await expect(page.getByTestId('business-logic-unavailable')).toBeVisible()
  await expect(page.getByPlaceholder('Enter access password')).toHaveCount(0)
})

test('AC-021-NAVBAR: Prediction link never renders', async ({ page }) => {
  await mockApis(page)
  await page.goto('/business-logic')
  await expect(page.getByRole('link', { name: 'Prediction', exact: true })).toHaveCount(0)
})
