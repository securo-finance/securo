/**
 * What a category's credits count as decides the totals (#1177), so an edit
 * refreshes the views that show income and expenses.
 */
import { createContext } from 'react'
import { expect, it, vi } from 'vitest'
import { fireEvent, screen, waitFor } from '@testing-library/react'

import CategoriesPage from '@/pages/categories'
import { createTestQueryClient, renderWithProviders } from '@/test/utils'

const api = vi.hoisted(() => ({
  categories: { listIncludingHidden: vi.fn(), update: vi.fn() },
  categoryGroups: { listIncludingHidden: vi.fn() },
}))

vi.mock('@/lib/api', () => api)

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
  const queryClient = createTestQueryClient()
  const invalidate = vi.spyOn(queryClient, 'invalidateQueries')
  renderWithProviders(<CategoriesPage />, { queryClient })

  fireEvent.click(await screen.findByRole('button', { name: /edit/i }))
  await screen.findByRole('dialog')
  fireEvent.click(screen.getByRole('checkbox', { name: /^Income/ }))
  fireEvent.click(screen.getByRole('button', { name: 'Save' }))

  await waitFor(() =>
    expect(api.categories.update).toHaveBeenCalledWith('c', expect.objectContaining({ is_income: false })))
  await waitFor(() =>
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ['recurring', 'month-summary'] }))
})
