import { describe, expect, it, vi } from 'vitest'
import { screen, within } from '@testing-library/react'

import CollectionsPage from '@/pages/collections'
import { renderWithProviders, t } from '@/test/utils'

vi.mock('@/lib/api', () => ({
  collections: { list: vi.fn().mockResolvedValue([]) },
  accounts: {
    list: vi.fn().mockResolvedValue([
      { id: 'a-1', name: 'A savings account with a very long name given by the bank', currency: 'EUR' },
    ]),
  },
  assetGroups: { list: vi.fn().mockResolvedValue([]) },
}))

describe('Collections page', () => {
  it('lets the dialog form shrink so a long account name cannot push past its edge', async () => {
    const { user } = renderWithProviders(<CollectionsPage />)

    await user.click(screen.getByRole('button', { name: t('collections.add') }))
    const dialog = await screen.findByRole('dialog')
    const form = within(dialog).getByPlaceholderText(t('collections.namePlaceholder')).closest('form')

    // jsdom has no layout, so the class that stops the grid item growing is what can be asserted.
    expect(form).toHaveClass('min-w-0')
  })
})
