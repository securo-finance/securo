/**
 * What a category's credits count as decides the totals (#1177), so an edit
 * refreshes the views that show income and expenses.
 */
import { createContext } from 'react'
import { expect, it, vi } from 'vitest'
import { fireEvent, screen, waitFor } from '@testing-library/react'

import CategoriesPage from '@/pages/categories'
import { RecurringMonthSummary } from '@/components/recurring-month-summary'
import { renderWithProviders } from '@/test/utils'

const api = vi.hoisted(() => ({
  categories: { listIncludingHidden: vi.fn(), update: vi.fn() },
  categoryGroups: { listIncludingHidden: vi.fn() },
  recurring: { monthSummary: vi.fn() },
}))

vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { id: 'user-1' } }),
}))

vi.mock('@/lib/api', () => api)

vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => 'en-US',
  useDateLocale: () => 'en-US',
}))

vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({ canWrite: true }),
  WorkspaceContext: createContext<{ canWrite: boolean } | undefined>({ canWrite: true }),
}))

it('refreshes the recurring month summary after the income flag changes', async () => {
  api.categoryGroups.listIncludingHidden.mockResolvedValue([])
  api.categories.listIncludingHidden.mockResolvedValue([{
    id: 'c', user_id: 'u', group_id: null, name: 'Freelance', icon: 'x', color: '#000000',
    is_system: false, is_hidden: false, treat_as_transfer: false, is_ignored: false, is_income: true,
  }])
  api.categories.update.mockResolvedValue({})
  const month = { currency: 'USD', net: '0', transfer_count: 0, unconverted_count: 0 }
  api.recurring.monthSummary
    .mockResolvedValueOnce({ ...month, income: '100', expenses: '0' })
    .mockResolvedValue({ ...month, income: '0', expenses: '-100' })
  // The real summary next to the page, so a change of its query key fails here.
  renderWithProviders(<><RecurringMonthSummary /><CategoriesPage /></>)
  expect(await screen.findByText('$100.00')).toBeInTheDocument()

  fireEvent.click(await screen.findByRole('button', { name: /edit/i }))
  await screen.findByRole('dialog')
  fireEvent.click(screen.getByRole('checkbox', { name: /^Income/ }))
  fireEvent.click(screen.getByRole('button', { name: 'Save' }))

  await waitFor(() =>
    expect(api.categories.update).toHaveBeenCalledWith('c', expect.objectContaining({ is_income: false })))
  expect(await screen.findByText('-$100.00')).toBeInTheDocument()
  expect(screen.queryByText('$100.00')).not.toBeInTheDocument()
})
