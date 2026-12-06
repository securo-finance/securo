import { waitFor } from '@testing-library/react'
import { useEffect } from 'react'
import { beforeEach, expect, it, vi } from 'vitest'
import { i18n, renderWithProviders, t } from '@/test/utils'
import { useQuotaNotice } from './use-quota'

const mocks = vi.hoisted(() => ({
  mine: vi.fn(),
  toastError: vi.fn(),
  creator: 'me' as string | null,
}))
vi.mock('@/lib/api', () => ({ quotas: { mine: mocks.mine } }))
vi.mock('sonner', () => ({ toast: { error: mocks.toastError } }))
vi.mock('@/contexts/auth-context', () => ({ useAuth: () => ({ user: { id: 'me' } }) }))
vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({ current: { id: 'ws-1', created_by_user_id: mocks.creator } }),
}))

const refusal = (counter: string, maximum: number) => ({
  isAxiosError: true,
  response: { status: 403, data: { detail: { code: 'quota_exceeded', counter, current: maximum, maximum, message: 'x' } } },
})

type Notice = ReturnType<typeof useQuotaNotice>
let notice: Notice

function Probe({ onNotice }: { onNotice: (value: Notice) => void }) {
  const value = useQuotaNotice()
  useEffect(() => onNotice(value))
  return null
}

async function mount(infoUrl: string | null) {
  mocks.mine.mockResolvedValue({ enforced: true, info_url: infoUrl, counters: [] })
  renderWithProviders(<Probe onNotice={(value) => { notice = value }} />)
  await waitFor(() => expect(mocks.mine).toHaveBeenCalled())
  await waitFor(() => expect(notice.quotas).toBeDefined())
}

beforeEach(() => {
  vi.resetAllMocks()
  mocks.creator = 'me'
})

it('tells the account it holds the limit in a workspace it created', async () => {
  await mount(null)

  expect(notice.handle(refusal('max_bank_connections', 2))).toBe(true)

  expect(mocks.toastError).toHaveBeenCalledWith(
    t('quota.reached.max_bank_connections', { maximum: 2, count: 2 }),
    undefined,
  )
})

it('tells an invited member the limit belongs to the workspace owner', async () => {
  mocks.creator = 'someone-else'
  await mount(null)

  notice.handle(refusal('max_members_per_workspace', 3))

  expect(mocks.toastError).toHaveBeenCalledWith(
    t('quota.ownerReached.max_members_per_workspace', { maximum: 3, count: 3 }),
    undefined,
  )
})

it('names the counter and offers no removal when the limit is 0', async () => {
  await mount(null)

  notice.handle(refusal('max_bank_connections', 0))

  expect(mocks.toastError).toHaveBeenCalledWith(
    "Bank connections: this account's limit is 0 on this instance, so none can be added.",
    undefined,
  )
})

it('says how far down to go, not to remove one, since a lowered limit can leave usage well above it', async () => {
  await mount(null)

  notice.handle(refusal('max_personal_workspaces', 2))

  expect(mocks.toastError).toHaveBeenCalledWith(
    'This account has reached its limit of 2 personal workspaces. Archive workspaces until fewer than 2 are left, then create another.',
    undefined,
  )
})

it.each([
  ['max_personal_workspaces', 'me', 'This account has reached its limit of 1 personal workspace. Archive workspaces until none are left, then create another.'],
  ['max_business_workspaces', 'me', 'This account has reached its limit of 1 business workspace. Archive workspaces until none are left, then create another.'],
  ['max_bank_connections', 'me', 'This account has reached its limit of 1 bank connection across the workspaces it created. Remove connections until none are left, then add another.'],
  ['max_members_per_workspace', 'me', 'This workspace has reached its limit of 1 member. Remove members until none are left, then add another.'],
  ['max_assistant_messages_per_month', 'me', "This month's limit of 1 assistant message has been reached. It starts again on the first day of next month."],
  ['max_bank_connections', 'someone-else', "This workspace's owner has reached their limit of 1 bank connection. Anyone who can edit this workspace can remove its connections; a new one fits once the owner has none left."],
  ['max_members_per_workspace', 'someone-else', "This workspace has reached its owner's limit of 1 member. Members have to be removed until none are left to add another."],
])('reads a limit of 1 on %s (creator %s) in the singular', async (counter, creator, text) => {
  mocks.creator = creator
  await mount(null)

  notice.handle(refusal(counter, 1))

  expect(mocks.toastError).toHaveBeenCalledWith(text, undefined)
})

it('reads a limit of 1 in the singular in Portuguese too, and 2 in the plural', async () => {
  await i18n.changeLanguage('pt-BR')
  try {
    await mount(null)

    notice.handle(refusal('max_bank_connections', 1))
    notice.handle(refusal('max_bank_connections', 2))

    expect(mocks.toastError.mock.calls.map(([text]) => text)).toEqual([
      'Esta conta atingiu o limite de 1 conexão bancária nos espaços de trabalho que criou. Remova conexões até não restar nenhuma e depois adicione outra.',
      'Esta conta atingiu o limite de 2 conexões bancárias nos espaços de trabalho que criou. Remova conexões até restarem menos de 2 e depois adicione outra.',
    ])
  } finally {
    await i18n.changeLanguage('en')
  }
})

it('reads a limit of 0 in Portuguese without a pronoun that disagrees with the counter', async () => {
  await i18n.changeLanguage('pt-BR')
  try {
    await mount(null)
    notice.handle(refusal('max_bank_connections', 0))
    notice.handle(refusal('max_personal_workspaces', 0))
    mocks.creator = 'someone-else'
    await mount(null)
    notice.handle(refusal('max_bank_connections', 0))
    notice.handle(refusal('max_members_per_workspace', 0))

    expect(mocks.toastError.mock.calls.map(([text]) => text)).toEqual([
      'Conexões bancárias: o limite desta conta nesta instância é 0, então nada pode ser adicionado.',
      'Espaços de trabalho pessoais: o limite desta conta nesta instância é 0, então nada pode ser adicionado.',
      'Conexões bancárias: o dono deste espaço de trabalho tem limite 0 nesta instância, então nada pode ser adicionado.',
      'Membros por espaço de trabalho: o dono deste espaço de trabalho tem limite 0 nesta instância, então nada pode ser adicionado.',
    ])
  } finally {
    await i18n.changeLanguage('en')
  }
})

it('links to the operator page only when the instance sets one', async () => {
  const open = vi.spyOn(window, 'open').mockImplementation(() => null)
  await mount('/help/limits')

  notice.handle(refusal('max_personal_workspaces', 1))

  const [, options] = mocks.toastError.mock.calls[0]
  expect(options.action.label).toBe(t('quota.learnMore'))
  options.action.onClick()
  expect(open).toHaveBeenCalledWith('/help/limits', '_blank', 'noopener,noreferrer')
})

it('leaves any other error to the caller', async () => {
  await mount(null)

  expect(notice.handle({ response: { status: 403, data: { detail: 'Not enough permissions' } } })).toBe(false)
  expect(mocks.toastError).not.toHaveBeenCalled()
})
