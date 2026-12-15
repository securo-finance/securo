/**
 * A new category starts with the color of the group chosen for it (#2269).
 *
 * Picking a group fills in that group's color, and changing the group moves
 * the color along until the person picks a color by hand. Without a group the
 * default stays. Editing an existing category never changes its color by
 * itself.
 */
import { createContext } from 'react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, screen, waitFor } from '@testing-library/react'

import CategoriesPage from '@/pages/categories'
import { renderWithProviders } from '@/test/utils'

const api = vi.hoisted(() => ({
  categories: {
    listIncludingHidden: vi.fn(),
    usage: vi.fn(),
    delete: vi.fn(),
    create: vi.fn(),
    update: vi.fn(),
    ruleUsage: vi.fn(),
  },
  categoryGroups: {
    listIncludingHidden: vi.fn(),
    create: vi.fn(),
    update: vi.fn(),
    delete: vi.fn(),
  },
}))

vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { id: 'user-1' } }),
}))

vi.mock('@/lib/api', () => ({
  categories: api.categories,
  categoryGroups: api.categoryGroups,
}))

vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({ canWrite: true }),
  WorkspaceContext: createContext<{ canWrite: boolean } | undefined>({ canWrite: true }),
}))

const group = (id: string, name: string, color: string) => ({
  id,
  user_id: 'user-1',
  name,
  icon: 'folder',
  color,
  position: 0,
  is_system: false,
  is_hidden: false,
  categories: [],
})

const HOUSING = group('housing', 'Housing', '#e1b99d')
const LEISURE = group('leisure', 'Leisure', '#22c55e')

const RENT = {
  id: 'rent',
  user_id: 'user-1',
  name: 'Rent',
  icon: 'circle-help',
  color: '#123456',
  group_id: null,
  is_system: false,
  is_hidden: false,
  treat_as_transfer: false,
  is_ignored: false,
}

beforeEach(() => {
  vi.clearAllMocks()
  api.categories.listIncludingHidden.mockResolvedValue([RENT])
  api.categoryGroups.listIncludingHidden.mockResolvedValue([HOUSING, LEISURE])
  api.categories.create.mockResolvedValue({})
  api.categories.update.mockResolvedValue({})
})

const colorInput = () => document.querySelector<HTMLInputElement>('input[name="color"]')!
const groupSelect = () => document.querySelector<HTMLSelectElement>('select[name="group_id"]')!

async function openNewCategory() {
  renderWithProviders(<CategoriesPage />)
  // Wait for the groups, so the select lists them.
  await screen.findByText('Housing')
  fireEvent.click(await screen.findByRole('button', { name: 'Add Category' }))
  await screen.findByRole('dialog')
}

describe('the color of a new category', () => {
  it('starts with the default and takes the group color when a group is chosen', async () => {
    await openNewCategory()
    expect(colorInput().value).toBe('#6366f1')

    fireEvent.change(groupSelect(), { target: { value: 'housing' } })
    expect(colorInput().value).toBe('#e1b99d')

    fireEvent.change(screen.getByRole('dialog').querySelector('input[name="name"]')!, {
      target: { value: 'Rent 2' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(api.categories.create).toHaveBeenCalled())
    expect(api.categories.create.mock.calls[0][0]).toMatchObject({
      group_id: 'housing',
      color: '#e1b99d',
    })
  })

  it('follows the group when it changes, and goes back to the default without one', async () => {
    await openNewCategory()

    fireEvent.change(groupSelect(), { target: { value: 'housing' } })
    fireEvent.change(groupSelect(), { target: { value: 'leisure' } })
    expect(colorInput().value).toBe('#22c55e')

    fireEvent.change(groupSelect(), { target: { value: '' } })
    expect(colorInput().value).toBe('#6366f1')
  })

  it('keeps a color picked by hand when the group changes afterwards', async () => {
    await openNewCategory()

    fireEvent.change(groupSelect(), { target: { value: 'housing' } })
    fireEvent.change(colorInput(), { target: { value: '#ff0000' } })
    fireEvent.change(groupSelect(), { target: { value: 'leisure' } })

    expect(colorInput().value).toBe('#ff0000')
  })
})

describe('the color of an existing category', () => {
  it('stays as saved when its group changes', async () => {
    renderWithProviders(<CategoriesPage />)
    await screen.findByText('Rent')
    // The groups have Edit buttons too: take the one on Rent's own row.
    let row = screen.getByText('Rent').parentElement!
    while (!row.querySelector('button[title="Edit"]')) row = row.parentElement!
    fireEvent.click(row.querySelector('button[title="Edit"]')!)
    await screen.findByRole('dialog')
    expect(colorInput().value).toBe('#123456')

    fireEvent.change(groupSelect(), { target: { value: 'housing' } })
    expect(colorInput().value).toBe('#123456')

    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(api.categories.update).toHaveBeenCalled())
    expect(api.categories.update.mock.calls[0][1]).toMatchObject({
      group_id: 'housing',
      color: '#123456',
    })
  })
})
