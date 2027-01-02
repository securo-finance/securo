/**
 * A category or group with a blank name is refused by the API (422). The page
 * says so under the name field, in the reader's language, instead of keeping
 * the create dialog open with no word or showing the API's English text.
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

const FOOD = {
  id: 'food',
  user_id: 'user-1',
  name: 'Food',
  icon: 'circle-help',
  color: '#6366f1',
  group_id: null,
  is_system: true,
  is_hidden: false,
  treat_as_transfer: false,
  is_ignored: false,
}


const blankRefusal = {
  isAxiosError: true,
  response: {
    status: 422,
    data: { detail: [{ loc: ['body', 'name'], msg: 'Value error, name must not be blank', type: 'value_error' }] },
  },
}

beforeEach(() => {
  vi.clearAllMocks()
  api.categories.listIncludingHidden.mockResolvedValue([FOOD])
  api.categoryGroups.listIncludingHidden.mockResolvedValue([])
})

function nameInput() {
  return screen.getByRole('dialog').querySelector('input[name="name"]') as HTMLInputElement
}

describe('a blank category or group name', () => {
  it('is said under the field before anything is sent', async () => {
    renderWithProviders(<CategoriesPage />)
    fireEvent.click(await screen.findByRole('button', { name: 'Add Category' }))
    await screen.findByRole('dialog')

    fireEvent.change(nameInput(), { target: { value: '   ' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))

    expect(await screen.findByRole('alert')).toHaveTextContent('Enter a name')
    expect(nameInput()).toHaveAttribute('aria-invalid', 'true')
    expect(api.categories.create).not.toHaveBeenCalled()

    // Typing again clears it.
    fireEvent.change(nameInput(), { target: { value: 'Pets' } })
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('is said under the field for an empty name, not left to the browser', async () => {
    renderWithProviders(<CategoriesPage />)
    fireEvent.click(await screen.findByRole('button', { name: 'Add Category' }))
    await screen.findByRole('dialog')

    // An empty required field used to stop the submit in the browser, with
    // its own untranslated bubble, before the page could say anything.
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))

    expect(await screen.findByRole('alert')).toHaveTextContent('Enter a name')
    expect(nameInput()).toHaveAttribute('aria-invalid', 'true')
    expect(nameInput()).toBeRequired()
    expect(api.categories.create).not.toHaveBeenCalled()
  })

  it('is said under the field for a new group with an empty name', async () => {
    renderWithProviders(<CategoriesPage />)
    fireEvent.click(await screen.findByRole('button', { name: 'Add Group' }))
    await screen.findByRole('dialog')

    fireEvent.change(nameInput(), { target: { value: '' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))

    expect(await screen.findByRole('alert')).toHaveTextContent('Enter a name')
    expect(nameInput()).toBeRequired()
    expect(api.categoryGroups.create).not.toHaveBeenCalled()
  })

  it('is said under the field when the API refuses a new category', async () => {
    api.categories.create.mockRejectedValue(blankRefusal)
    renderWithProviders(<CategoriesPage />)
    fireEvent.click(await screen.findByRole('button', { name: 'Add Category' }))
    await screen.findByRole('dialog')

    // Whatever the page thought of the name, the API's answer is what shows.
    fireEvent.change(nameInput(), { target: { value: 'Pets' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))

    expect(await screen.findByRole('alert')).toHaveTextContent('Enter a name')
    expect(api.categories.create).toHaveBeenCalled()
    expect(screen.getByRole('dialog')).toBeInTheDocument()
  })

  it('is said under the field when the API refuses a rename, not in English API text', async () => {
    api.categories.update.mockRejectedValue(blankRefusal)
    renderWithProviders(<CategoriesPage />)
    await screen.findByText('Food')
    fireEvent.click(screen.getAllByTitle('Edit')[0])
    await screen.findByRole('dialog')

    fireEvent.change(nameInput(), { target: { value: 'Pets' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))

    expect(await screen.findByRole('alert')).toHaveTextContent('Enter a name')
    expect(screen.queryByText(/must not be blank/)).not.toBeInTheDocument()
  })

  it('is said under the field when the API refuses a new group', async () => {
    api.categoryGroups.create.mockRejectedValue(blankRefusal)
    renderWithProviders(<CategoriesPage />)
    fireEvent.click(await screen.findByRole('button', { name: 'Add Group' }))
    await screen.findByRole('dialog')

    fireEvent.change(nameInput(), { target: { value: 'Pets' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))

    expect(await screen.findByRole('alert')).toHaveTextContent('Enter a name')
    expect(api.categoryGroups.create).toHaveBeenCalled()
  })

  it('is not pinned on a name typed in after the refused save was sent', async () => {
    let refuse: (reason: unknown) => void = () => {}
    api.categories.create.mockReturnValue(new Promise((_, reject) => { refuse = reject }))
    renderWithProviders(<CategoriesPage />)
    fireEvent.click(await screen.findByRole('button', { name: 'Add Category' }))
    await screen.findByRole('dialog')

    fireEvent.change(nameInput(), { target: { value: 'Pets' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(api.categories.create).toHaveBeenCalled())
    fireEvent.change(nameInput(), { target: { value: 'Pet food' } })
    refuse(blankRefusal)

    await waitFor(() => expect(screen.getByRole('button', { name: 'Save' })).toBeEnabled())
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    expect(nameInput()).not.toHaveAttribute('aria-invalid')
  })
})
