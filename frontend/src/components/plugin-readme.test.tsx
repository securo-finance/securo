import { describe, expect, it } from 'vitest'
import { fireEvent, screen } from '@testing-library/react'

import { PluginReadme } from '@/components/plugin-readme'
import { renderWithProviders } from '@/test/utils'

const REPO = 'https://github.com/acme/securo-bank'
const COMMIT = 'c'.repeat(40)
const RAW = `https://raw.githubusercontent.com/acme/securo-bank/${COMMIT}`

function renderReadme(markdown: string) {
  return renderWithProviders(<PluginReadme markdown={markdown} repository={REPO} commit={COMMIT} />)
}

describe('PluginReadme images', () => {
  it('loads an image from the repository at the pinned commit, without a referrer', () => {
    renderReadme('![The report it adds](docs/report.png)')
    const img = screen.getByRole('img', { name: 'The report it adds' })
    expect(img).toHaveAttribute('src', `${RAW}/docs/report.png`)
    expect(img).toHaveAttribute('referrerpolicy', 'no-referrer')
    expect(img).toHaveAttribute('loading', 'lazy')
  })

  it('shows an image hosted anywhere else as a link, without loading it', () => {
    renderReadme('![Tracked](https://acme.example/pixel.png)')
    expect(screen.queryByRole('img')).toBeNull()
    expect(screen.getByRole('link', { name: 'Tracked' })).toHaveAttribute('href', 'https://acme.example/pixel.png')
  })

  it('keeps a pasted GitHub attachment a link', () => {
    renderReadme('![Pasted](https://github.com/user-attachments/assets/33bea010-af91-483e-8231-0d695b4724be)')
    expect(screen.queryByRole('img')).toBeNull()
    expect(screen.getByRole('link', { name: 'Pasted' })).toBeInTheDocument()
  })

  it('never renders a raw HTML image', () => {
    const { container } = renderReadme(`<img src="docs/report.png" alt="Raw">`)
    expect(container.querySelector('img')).toBeNull()
  })

  it('falls back to a link when the image does not load', () => {
    renderReadme('![Missing](docs/missing.png)')
    fireEvent.error(screen.getByRole('img', { name: 'Missing' }))
    expect(screen.queryByRole('img')).toBeNull()
    expect(screen.getByRole('link', { name: 'Missing' })).toHaveAttribute('href', `${RAW}/docs/missing.png`)
  })

  it('still points relative links at the repository', () => {
    renderReadme('[Changelog](CHANGELOG.md)')
    expect(screen.getByRole('link', { name: 'Changelog' })).toHaveAttribute(
      'href',
      `${REPO}/blob/${COMMIT}/CHANGELOG.md`,
    )
  })
})
