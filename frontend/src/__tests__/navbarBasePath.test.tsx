import { afterEach, describe, expect, it, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import UnifiedNavBar from '../components/UnifiedNavBar'

// The App link is a plain <a> (new tab), so the router basename does not apply to it.
describe('UnifiedNavBar App link', () => {
  afterEach(() => {
    vi.unstubAllEnvs()
  })

  it.each([
    ['/', '/app'],
    ['/k-line-prediction/', '/k-line-prediction/app'],
  ])('with base %s points to %s', (base, href) => {
    vi.stubEnv('BASE_URL', base)
    render(<MemoryRouter><UnifiedNavBar /></MemoryRouter>)
    const links = screen.getAllByRole('link', { name: 'App' })
    expect(links.length).toBeGreaterThan(0)
    for (const link of links) expect(link).toHaveAttribute('href', href)
  })
})
