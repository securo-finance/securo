/**
 * The hex/RGB text box next to the color pickers in the category and group
 * dialogs (#2268): it follows the picker both ways, saves the normalized
 * `#rrggbb`, and holds the save while what it holds is not a color.
 */
import { createContext } from 'react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, screen, waitFor, within } from '@testing-library/react'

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

beforeEach(() => {
  vi.clearAllMocks()
  api.categories.listIncludingHidden.mockResolvedValue([])
  api.categoryGroups.listIncludingHidden.mockResolvedValue([])
  api.categories.create.mockResolvedValue({})
  api.categoryGroups.create.mockResolvedValue({})
})

const picker = () => screen.getByLabelText<HTMLInputElement>('Color picker')
const colorText = () => screen.getByLabelText<HTMLInputElement>('Hex or RGB color')
const typeName = (name: string) =>
  fireEvent.change(screen.getByRole('dialog').querySelector('input[name="name"]')!, {
    target: { value: name },
  })

async function openDialog(button: 'Add Category' | 'Add Group') {
  renderWithProviders(<CategoriesPage />)
  fireEvent.click(await screen.findByRole('button', { name: button }))
  await screen.findByRole('dialog')
}

describe('the color text box in the category dialog', () => {
  it('moves the picker when a color is typed, and saves it as #rrggbb', async () => {
    await openDialog('Add Category')
    expect(colorText().value).toBe('#6366f1')

    fireEvent.change(colorText(), { target: { value: 'rgb(225, 185, 157)' } })
    expect(picker().value).toBe('#e1b99d')

    fireEvent.change(colorText(), { target: { value: '#22C55E' } })
    expect(picker().value).toBe('#22c55e')

    typeName('Rent')
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(api.categories.create).toHaveBeenCalled())
    expect(api.categories.create.mock.calls[0][0]).toMatchObject({ color: '#22c55e' })
  })

  it('follows the picker, and shows the normalized hex once it loses focus', async () => {
    await openDialog('Add Category')

    fireEvent.change(picker(), { target: { value: '#ff8800' } })
    expect(colorText().value).toBe('#ff8800')

    fireEvent.change(colorText(), { target: { value: '0, 128, 255' } })
    expect(colorText().value).toBe('0, 128, 255')
    fireEvent.blur(colorText())
    expect(colorText().value).toBe('#0080ff')
  })

  it('shows an error and holds the save while the text is not a color', async () => {
    await openDialog('Add Category')
    typeName('Rent')

    fireEvent.change(colorText(), { target: { value: '#e1b9' } })
    expect(screen.getByRole('alert')).toHaveTextContent(
      'Enter a color like #E1B99D or rgb(225, 185, 157).',
    )
    expect(colorText()).toHaveAttribute('aria-invalid', 'true')
    const save = screen.getByRole('button', { name: 'Save' })
    expect(save).toBeDisabled()
    fireEvent.submit(save.closest('form')!)
    expect(api.categories.create).not.toHaveBeenCalled()

    fireEvent.change(colorText(), { target: { value: '#e1b99d' } })
    expect(screen.queryByRole('alert')).toBeNull()
    expect(save).toBeEnabled()
  })

  it('keeps a typed color when the group changes afterwards', async () => {
    api.categoryGroups.listIncludingHidden.mockResolvedValue([
      {
        id: 'housing',
        user_id: 'user-1',
        name: 'Housing',
        icon: 'folder',
        color: '#e1b99d',
        position: 0,
        is_system: false,
        is_hidden: false,
        categories: [],
      },
    ])
    await openDialog('Add Category')
    await screen.findByRole('option', { name: 'Housing' })

    fireEvent.change(colorText(), { target: { value: '#22c55e' } })
    fireEvent.change(
      document.querySelector<HTMLSelectElement>('select[name="group_id"]')!,
      { target: { value: 'housing' } },
    )

    expect(picker().value).toBe('#22c55e')
    expect(colorText().value).toBe('#22c55e')

    typeName('Rent')
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(api.categories.create).toHaveBeenCalled())
    expect(api.categories.create.mock.calls[0][0]).toMatchObject({
      color: '#22c55e',
      group_id: 'housing',
    })
  })

  it('keeps a typed color that matches the current one when the group changes afterwards', async () => {
    api.categoryGroups.listIncludingHidden.mockResolvedValue([
      {
        id: 'housing',
        user_id: 'user-1',
        name: 'Housing',
        icon: 'folder',
        color: '#e1b99d',
        position: 0,
        is_system: false,
        is_hidden: false,
        categories: [],
      },
    ])
    await openDialog('Add Category')
    await screen.findByRole('option', { name: 'Housing' })
    expect(picker().value).toBe('#6366f1')

    fireEvent.change(colorText(), { target: { value: '#6366F1' } })
    fireEvent.change(
      document.querySelector<HTMLSelectElement>('select[name="group_id"]')!,
      { target: { value: 'housing' } },
    )

    expect(picker().value).toBe('#6366f1')

    typeName('Rent')
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(api.categories.create).toHaveBeenCalled())
    expect(api.categories.create.mock.calls[0][0]).toMatchObject({
      color: '#6366f1',
      group_id: 'housing',
    })
  })
})

describe('a color stored before the API checked it', () => {
  // The API now takes only #rgb or #rrggbb, but older rows may hold any text.
  // Editing one must not open with an invalid color and Save held.
  const group = {
    id: 'housing',
    user_id: 'user-1',
    name: 'Housing',
    icon: 'folder',
    color: 'blue',
    position: 0,
    is_system: false,
    is_hidden: false,
    categories: [] as unknown[],
  }
  const category = {
    id: 'rent',
    user_id: 'user-1',
    group_id: 'housing',
    name: 'Rent',
    icon: 'home',
    color: 'red',
    is_system: false,
    is_hidden: false,
    treat_as_transfer: false,
    is_ignored: false,
  }

  beforeEach(() => {
    api.categoryGroups.listIncludingHidden.mockResolvedValue([{ ...group, categories: [category] }])
    api.categories.listIncludingHidden.mockResolvedValue([category])
    api.categories.update.mockResolvedValue({})
    api.categoryGroups.update.mockResolvedValue({})
  })

  async function edit(name: string) {
    renderWithProviders(<CategoriesPage />)
    const row = (await screen.findAllByText(name))[0].closest('div.flex')!.parentElement!
    fireEvent.click(within(row).getAllByTitle('Edit')[0])
    await screen.findByRole('dialog')
  }

  it('opens a category with the default color and saves it', async () => {
    await edit('Rent')

    expect(colorText().value).toBe('#6366f1')
    expect(screen.queryByRole('alert')).toBeNull()
    const save = screen.getByRole('button', { name: 'Save' })
    expect(save).toBeEnabled()

    fireEvent.click(save)
    await waitFor(() => expect(api.categories.update).toHaveBeenCalled())
    expect(api.categories.update.mock.calls[0][1]).toMatchObject({ color: '#6366f1' })
  })

  it('opens a group with the default color and saves it', async () => {
    await edit('Housing')

    expect(colorText().value).toBe('#6b7280')
    expect(screen.queryByRole('alert')).toBeNull()
    const save = screen.getByRole('button', { name: 'Save' })
    expect(save).toBeEnabled()

    fireEvent.click(save)
    await waitFor(() => expect(api.categoryGroups.update).toHaveBeenCalled())
    expect(api.categoryGroups.update.mock.calls[0][1]).toMatchObject({ color: '#6b7280' })
  })
})

describe('the color text box in the group dialog', () => {
  it('saves a typed color, and holds the save while the text is not a color', async () => {
    await openDialog('Add Group')
    typeName('Home')

    fireEvent.change(colorText(), { target: { value: 'nope' } })
    const save = screen.getByRole('button', { name: 'Save' })
    expect(save).toBeDisabled()
    fireEvent.submit(save.closest('form')!)
    expect(api.categoryGroups.create).not.toHaveBeenCalled()

    fireEvent.change(colorText(), { target: { value: '225, 185, 157' } })
    expect(picker().value).toBe('#e1b99d')
    fireEvent.click(save)
    await waitFor(() => expect(api.categoryGroups.create).toHaveBeenCalled())
    expect(api.categoryGroups.create.mock.calls[0][0]).toMatchObject({ color: '#e1b99d' })
  })
})
