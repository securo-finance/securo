/**
 * The first-run conversation: taps through the tree, a sentence read by the
 * assistant, and what is saved at the end.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor } from '@testing-library/react'

import { OnboardingConversation } from '@/components/onboarding-conversation'
import { renderWithProviders, t } from '@/test/utils'
import type { OnboardingState, User, Workspace } from '@/types'

const CATALOG: OnboardingState['catalog'] = {
  audiences: ['personal', 'couple', 'business'],
  intents: {
    personal: ['debt', 'spending', 'reserve', 'dream', 'investments'],
    couple: ['debt', 'spending', 'reserve', 'dream', 'investments', 'household'],
    business: ['separate_money', 'cash_flow', 'get_paid', 'expenses'],
  },
  branches: {
    reserve: { months: ['3', '6', '12'] },
    dream: { what: ['trip', 'home', 'car', 'other'], when: ['6m', '1y', '2y'] },
    household: { split: ['half', 'income', 'joint'] },
  },
  max_intents: 2,
}

const api = vi.hoisted(() => ({
  auth: { updateMe: vi.fn() },
  connections: { getProviders: vi.fn() },
  onboarding: {
    get: vi.fn(),
    save: vi.fn(),
    skip: vi.fn(),
    interpret: vi.fn(),
    followUp: vi.fn(),
    greeting: vi.fn(),
  },
}))
vi.mock('@/lib/api', () => api)
vi.mock('sonner', () => ({ toast: { error: vi.fn() } }))

const ACCOUNT: User = {
  id: 'u-1', email: 'ana@example.com', is_active: true, is_superuser: false, is_verified: true,
  is_2fa_enabled: false, preferences: { language: 'en' },
}
const auth = vi.hoisted(() => ({ user: null as User | null, updateUser: vi.fn() }))
vi.mock('@/contexts/auth-context', () => ({ useAuth: () => auth }))

const personal = { id: 'ws-1', name: 'Personal', kind: 'personal', role: 'owner', is_archived: false } as Workspace
const brazilian = { ...personal, tax_jurisdiction: 'BR', default_currency: 'BRL' } as Workspace
const ws = vi.hoisted(() => ({
  current: null as Workspace | null,
  workspaces: [] as Workspace[],
  hasModule: () => true,
  refresh: vi.fn(async () => {}),
  switchWorkspace: vi.fn(async () => {}),
}))
vi.mock('@/contexts/workspace-context', () => ({ useWorkspace: () => ws }))

const flags = vi.hoisted(() => ({ managedInstance: false, documentAiEnabled: false }))
vi.mock('@/hooks/use-feature-flags', () => ({ useFeatureFlags: () => flags }))

function state(overrides: Partial<OnboardingState> = {}): OnboardingState {
  return { catalog: CATALOG, answers: null, can_open_business: true, assistant: false, ...overrides }
}

beforeEach(() => {
  vi.clearAllMocks()
  // No pauses for reading or moving: the timing is not what these tests check.
  vi.stubGlobal('matchMedia', (query: string) => ({
    matches: query.includes('reduce'), media: query, addEventListener: () => {}, removeEventListener: () => {},
  }))
  localStorage.clear()
  localStorage.setItem('token', 'jwt')
  auth.user = ACCOUNT
  flags.managedInstance = false
  ws.current = personal
  ws.workspaces = [personal]
  api.onboarding.get.mockResolvedValue(state())
  api.onboarding.save.mockResolvedValue({ workspace_id: 'ws-1', switched: false })
  // clearAllMocks keeps implementations: reset the ones a test overrides.
  api.onboarding.skip.mockResolvedValue(undefined)
  api.onboarding.interpret.mockReset()
  api.onboarding.greeting.mockReset()
  api.onboarding.followUp.mockReset()
  api.onboarding.followUp.mockResolvedValue({ question: null, suggestions: [] })
  api.connections.getProviders.mockResolvedValue([])
  api.auth.updateMe.mockImplementation(async (body: Partial<User>) => ({ ...ACCOUNT, ...body }))
})

describe('OnboardingConversation', () => {
  it('goes through the tree with taps and saves what it learned', async () => {
    const onDone = vi.fn()
    const { user } = renderWithProviders(<OnboardingConversation onDone={onDone} />)

    expect(screen.getByText("Hi! I'm Securo. A few quick taps and I'll set things up around what you want.")).toBeInTheDocument()
    await user.type(screen.getByLabelText('Your first name'), 'Ana')
    await user.click(await screen.findByRole('button', { name: 'Continue' }))
    expect(await screen.findByText('Nice to meet you, Ana.')).toBeInTheDocument()

    await user.click(await screen.findByRole('button', { name: 'Just me' }))
    await user.click(await screen.findByRole('button', { name: 'Build an emergency fund' }))
    await user.click(await screen.findByRole('button', { name: /Save for a dream/ }))
    await user.click(await screen.findByRole('button', { name: 'Continue' }))

    // The follow-up question is the first intent's.
    expect(await screen.findByText('How many months of safety do you want?')).toBeInTheDocument()
    await user.click(await screen.findByRole('button', { name: '6 months' }))
    expect(await screen.findByText("With your numbers in, I'll work out how big your reserve should be.")).toBeInTheDocument()
    // Self-hosted: nothing is said about PDFs.
    expect(screen.queryByText(t('onboardingChat.pdfNotYet'))).not.toBeInTheDocument()
    expect(screen.queryByText(t('onboardingChat.pdfNotYetGeneric'))).not.toBeInTheDocument()
    // No bank provider configured: importing leads.
    expect(screen.queryByRole('button', { name: 'Connect my bank' })).not.toBeInTheDocument()
    await user.click(await screen.findByRole('button', { name: 'Later' }))

    await waitFor(() => expect(onDone).toHaveBeenCalledWith({ destination: 'dashboard', greeting: undefined }))
    expect(api.onboarding.save).toHaveBeenCalledWith({
      audience: 'personal', intents: ['reserve', 'dream'], branch: { months: '6' }, notes: [], source: 'chips', numbers: 'dashboard',
    })
    expect(api.auth.updateMe).toHaveBeenCalledWith({
      preferences: expect.objectContaining({
        display_name: 'Ana', first_access_confirmed: true, onboarding_completed: true, getting_started: 'active',
      }),
    })
    expect(api.onboarding.greeting).not.toHaveBeenCalled()
  })

  it('says on a hosted instance that PDF statements are not read yet', async () => {
    flags.managedInstance = true
    ws.current = brazilian
    const { user } = renderWithProviders(<OnboardingConversation onDone={vi.fn()} />)

    await user.click(await screen.findByRole('button', { name: 'Skip' }))
    await user.click(await screen.findByRole('button', { name: 'Just me' }))
    await user.click(await screen.findByRole('button', { name: 'See where my money goes' }))
    await user.click(await screen.findByRole('button', { name: 'Continue' }))

    const lead = await screen.findByText(t('onboardingChat.numbers.spending'))
    const notice = screen.getByText(t('onboardingChat.pdfNotYet'))
    // Ahead of the lead, which for some intents asks where the numbers come from.
    expect(notice.compareDocumentPosition(lead) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    expect(screen.queryByText(t('onboardingChat.pdfNotYetGeneric'))).not.toBeInTheDocument()
  })

  it('does not promise the Brazilian bank guide to a workspace outside Brazil', async () => {
    flags.managedInstance = true
    ws.current = { ...personal, tax_jurisdiction: null, default_currency: 'EUR' }
    const { user } = renderWithProviders(<OnboardingConversation onDone={vi.fn()} />)

    await user.click(await screen.findByRole('button', { name: 'Skip' }))
    await user.click(await screen.findByRole('button', { name: 'Just me' }))
    await user.click(await screen.findByRole('button', { name: 'See where my money goes' }))
    await user.click(await screen.findByRole('button', { name: 'Continue' }))

    const lead = await screen.findByText(t('onboardingChat.numbers.spending'))
    const notice = screen.getByText(t('onboardingChat.pdfNotYetGeneric'))
    expect(notice.compareDocumentPosition(lead) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    expect(screen.queryByText(t('onboardingChat.pdfNotYet'))).not.toBeInTheDocument()
  })

  it('still says it when the instance flags arrive after the numbers step', async () => {
    ws.current = brazilian
    const onDone = vi.fn()
    const { user, rerender } = renderWithProviders(<OnboardingConversation onDone={onDone} />)

    await user.click(await screen.findByRole('button', { name: 'Skip' }))
    await user.click(await screen.findByRole('button', { name: 'Just me' }))
    await user.click(await screen.findByRole('button', { name: 'See where my money goes' }))
    await user.click(await screen.findByRole('button', { name: 'Continue' }))
    expect(await screen.findByText(t('onboardingChat.numbers.spending'))).toBeInTheDocument()
    expect(screen.queryByText(t('onboardingChat.pdfNotYet'))).not.toBeInTheDocument()

    flags.managedInstance = true
    rerender(<OnboardingConversation onDone={onDone} />)

    expect(await screen.findByText(t('onboardingChat.pdfNotYet'))).toBeInTheDocument()
    expect(screen.getAllByText(t('onboardingChat.pdfNotYet'))).toHaveLength(1)
  })

  it('does not offer a business past the account limit', async () => {
    api.onboarding.get.mockResolvedValue(state({ can_open_business: false }))
    const { user } = renderWithProviders(<OnboardingConversation onDone={vi.fn()} />)

    await user.click(await screen.findByRole('button', { name: 'Skip' }))

    expect(await screen.findByRole('button', { name: 'Just me' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'My business' })).not.toBeInTheDocument()
  })

  it('opens a business with the name given, and switches to it', async () => {
    api.onboarding.save.mockResolvedValue({ workspace_id: 'ws-biz', switched: true })
    const onDone = vi.fn()
    const { user } = renderWithProviders(<OnboardingConversation onDone={onDone} />)

    await user.click(await screen.findByRole('button', { name: 'Skip' }))
    await user.click(await screen.findByRole('button', { name: 'My business' }))
    const nameField = screen.getByLabelText('Business name')
    await user.clear(nameField)
    await user.type(nameField, 'Atelier Lima')
    await user.click(await screen.findByRole('button', { name: 'Continue' }))
    await user.click(await screen.findByRole('button', { name: 'Bill and get paid on time' }))
    await user.click(await screen.findByRole('button', { name: 'Continue' }))
    await user.click(await screen.findByRole('button', { name: 'Import a statement' }))

    await waitFor(() => expect(onDone).toHaveBeenCalledWith({ destination: 'import', greeting: undefined }))
    expect(api.onboarding.save).toHaveBeenCalledWith(expect.objectContaining({
      audience: 'business', intents: ['get_paid'], business_name: 'Atelier Lima', numbers: 'import',
    }))
    // In the background, so the shell does not unmount the conversation meanwhile.
    expect(ws.refresh).toHaveBeenCalledWith({ background: true })
    expect(ws.switchWorkspace).toHaveBeenCalledWith('ws-biz')
  })

  /** Ends in a business workspace the save switches to, through taps only. */
  async function endInBusiness(user: ReturnType<typeof renderWithProviders>['user']) {
    await user.click(await screen.findByRole('button', { name: 'Skip' }))
    await user.click(await screen.findByRole('button', { name: 'My business' }))
    await user.type(screen.getByLabelText('Business name'), 'Atelier Lima')
    await user.click(await screen.findByRole('button', { name: 'Continue' }))
    await user.click(await screen.findByRole('button', { name: 'Bill and get paid on time' }))
    await user.click(await screen.findByRole('button', { name: 'Continue' }))
    await user.click(await screen.findByRole('button', { name: 'Later' }))
  }

  it('lets the assistant of the workspace it switches to speak, when the first one has none', async () => {
    api.onboarding.get
      .mockResolvedValueOnce(state({ assistant: false }))
      .mockResolvedValue(state({ assistant: true }))
    api.onboarding.save.mockResolvedValue({ workspace_id: 'ws-biz', switched: true })
    api.onboarding.greeting.mockResolvedValue({ agent_id: 'ag-biz', conversation_id: 'cv-biz' })
    const onDone = vi.fn()
    const { user } = renderWithProviders(<OnboardingConversation onDone={onDone} />)

    await endInBusiness(user)

    await waitFor(() =>
      expect(onDone).toHaveBeenCalledWith({ destination: 'dashboard', greeting: { agentId: 'ag-biz', conversationId: 'cv-biz' } }),
    )
    expect(ws.switchWorkspace).toHaveBeenCalledWith('ws-biz')
    expect(api.onboarding.greeting).toHaveBeenCalledTimes(1)
  })

  it('falls back to the dashboard when the workspace it switches to has no assistant', async () => {
    api.onboarding.get
      .mockResolvedValueOnce(state({ assistant: true }))
      .mockResolvedValue(state({ assistant: false }))
    api.onboarding.save.mockResolvedValue({ workspace_id: 'ws-biz', switched: true })
    const onDone = vi.fn()
    const { user } = renderWithProviders(<OnboardingConversation onDone={onDone} />)

    await endInBusiness(user)

    await waitFor(() => expect(onDone).toHaveBeenCalledWith({ destination: 'dashboard', greeting: undefined }))
    expect(api.onboarding.greeting).not.toHaveBeenCalled()
    expect(screen.queryByText(/^Whenever you need me/)).not.toBeInTheDocument()
  })

  it('reads a sentence with the assistant, skips what it answered, and lets it speak first', async () => {
    api.onboarding.get.mockResolvedValue(state({ assistant: true }))
    api.onboarding.interpret.mockResolvedValue({ audience: 'personal', intents: ['dream'], branch: { what: 'trip', when: '1y' } })
    api.onboarding.greeting.mockResolvedValue({ agent_id: 'ag-1', conversation_id: 'cv-1' })
    const onDone = vi.fn()
    const { user } = renderWithProviders(<OnboardingConversation onDone={onDone} />)

    await user.click(await screen.findByRole('button', { name: 'Skip' }))
    await user.click(await screen.findByRole('button', { name: 'Just me' }))
    await user.type(screen.getByLabelText('Tell me in your own words'), 'a trip to Japan next year{Enter}')

    expect(await screen.findByText('Got it: Save for a dream · A trip · In a year.')).toBeInTheDocument()
    expect(api.onboarding.interpret).toHaveBeenCalledWith('a trip to Japan next year', 'personal')
    // Both follow-up questions were answered: straight to the numbers.
    expect(screen.queryByText('What are you saving for?')).not.toBeInTheDocument()
    await user.click(await screen.findByRole('button', { name: 'Later' }))

    await waitFor(() =>
      expect(onDone).toHaveBeenCalledWith({ destination: 'dashboard', greeting: { agentId: 'ag-1', conversationId: 'cv-1' } }),
    )
    // Its last words point at the chat, and go with it.
    expect(screen.getByText(/^Whenever you need me, count on me\./)).toBeInTheDocument()
    expect(api.onboarding.greeting).toHaveBeenCalledWith(expect.stringMatching(/^Whenever you need me/), 'Getting started')
    expect(screen.getByTestId('onboarding-column')).toHaveAttribute('data-leaving', 'chat')
    expect(api.onboarding.save).toHaveBeenCalledWith(expect.objectContaining({ source: 'assistant', intents: ['dream'] }))
  })

  it('asks again with taps when the sentence maps to nothing or the assistant fails', async () => {
    api.onboarding.get.mockResolvedValue(state({ assistant: true }))
    api.onboarding.interpret.mockRejectedValueOnce(new Error('down')).mockResolvedValueOnce({ intents: [] })
    const { user } = renderWithProviders(<OnboardingConversation onDone={vi.fn()} />)

    await user.click(await screen.findByRole('button', { name: 'Skip' }))
    await user.click(await screen.findByRole('button', { name: 'Just me' }))
    await user.type(screen.getByLabelText('Tell me in your own words'), 'hmm{Enter}')
    await user.type(await screen.findByLabelText('Tell me in your own words'), 'something{Enter}')

    await waitFor(() => expect(screen.getAllByText("I couldn't place that. Pick the closest option above.")).toHaveLength(2))
    expect(screen.getByRole('button', { name: 'Build an emergency fund' })).toBeInTheDocument()
  })

  it('offers no free-text box when the workspace has no assistant', async () => {
    api.onboarding.get.mockResolvedValue(state({ assistant: false }))
    const { user } = renderWithProviders(<OnboardingConversation onDone={vi.fn()} />)

    await user.click(await screen.findByRole('button', { name: 'Skip' }))
    await user.click(await screen.findByRole('button', { name: 'Just me' }))

    expect(await screen.findByRole('button', { name: 'Build an emergency fund' })).toBeInTheDocument()
    expect(screen.queryByLabelText('Tell me in your own words')).not.toBeInTheDocument()
    expect(api.onboarding.interpret).not.toHaveBeenCalled()
  })

  it('says the assistant is not set up, and drops the box, when it turns out to be missing', async () => {
    api.onboarding.get.mockResolvedValue(state({ assistant: true }))
    api.onboarding.interpret.mockRejectedValueOnce({ response: { status: 404, data: { detail: { code: 'no_assistant' } } } })
    const { user } = renderWithProviders(<OnboardingConversation onDone={vi.fn()} />)

    await user.click(await screen.findByRole('button', { name: 'Skip' }))
    await user.click(await screen.findByRole('button', { name: 'Just me' }))
    await user.type(screen.getByLabelText('Tell me in your own words'), 'quero juntar dinheiro{Enter}')

    expect(
      await screen.findByText("The assistant isn't set up in this workspace yet, so I can't read sentences. Pick the closest option above."),
    ).toBeInTheDocument()
    expect(screen.queryByText("I couldn't place that. Pick the closest option above.")).not.toBeInTheDocument()
    expect(screen.queryByLabelText('Tell me in your own words')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Build an emergency fund' })).toBeInTheDocument()
  })

  it('a greeting that fails still ends the conversation', async () => {
    api.onboarding.get.mockResolvedValue(state({ assistant: true }))
    api.onboarding.greeting.mockRejectedValue(new Error('502'))
    const onDone = vi.fn()
    const { user } = renderWithProviders(<OnboardingConversation onDone={onDone} />)

    await user.click(await screen.findByRole('button', { name: 'Skip' }))
    await user.click(await screen.findByRole('button', { name: 'Just me' }))
    await user.click(await screen.findByRole('button', { name: 'See where my money goes' }))
    await user.click(await screen.findByRole('button', { name: 'Continue' }))
    await user.click(await screen.findByRole('button', { name: 'Later' }))

    await waitFor(() => expect(onDone).toHaveBeenCalledWith({ destination: 'dashboard', greeting: undefined }))
    expect(api.onboarding.greeting).toHaveBeenCalledTimes(1)
  })

  it('an answer from the assistant that lands after skipping changes nothing', async () => {
    api.onboarding.get.mockResolvedValue(state({ assistant: true }))
    let answer: (v: unknown) => void = () => {}
    api.onboarding.interpret.mockImplementation(() => new Promise((resolve) => { answer = resolve }))
    let release: () => void = () => {}
    api.onboarding.skip.mockImplementation(() => new Promise<void>((resolve) => { release = resolve }))
    const onDone = vi.fn()
    const { user } = renderWithProviders(<OnboardingConversation onDone={onDone} />)

    await user.click(await screen.findByRole('button', { name: 'Skip' }))
    await user.click(await screen.findByRole('button', { name: 'Just me' }))
    await user.type(screen.getByLabelText('Tell me in your own words'), 'a trip{Enter}')
    await user.click(await screen.findByRole('button', { name: 'Skip setup' }))
    await waitFor(() => expect(api.onboarding.skip).toHaveBeenCalled())
    answer({ intents: ['dream'], branch: {} })

    // Still ending: no question came back while the skip is saving.
    await new Promise((r) => setTimeout(r, 0))
    expect(screen.queryByText('What are you saving for?')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'A trip' })).not.toBeInTheDocument()
    release()
    await waitFor(() => expect(onDone).toHaveBeenCalledWith({ destination: 'dashboard' }))
    expect(api.onboarding.save).not.toHaveBeenCalled()
  })

  it('skips everything from the header', async () => {
    const onDone = vi.fn()
    const { user } = renderWithProviders(<OnboardingConversation onDone={onDone} />)

    await user.click(await screen.findByRole('button', { name: 'Skip setup' }))

    await waitFor(() => expect(onDone).toHaveBeenCalledWith({ destination: 'dashboard' }))
    expect(api.onboarding.skip).toHaveBeenCalled()
    expect(api.onboarding.save).not.toHaveBeenCalled()
  })

  it('does not ask a name the account already has', async () => {
    auth.user = { ...ACCOUNT, preferences: { language: 'en', display_name: 'Leo Martins' } }
    const onDone = vi.fn()
    const { user } = renderWithProviders(<OnboardingConversation onDone={onDone} />)

    expect(screen.getByText(/^Hi, Leo! I'm Securo\./)).toBeInTheDocument()
    expect(screen.queryByLabelText('Your first name')).not.toBeInTheDocument()
    await user.click(await screen.findByRole('button', { name: 'Just me' }))
    await user.click(await screen.findByRole('button', { name: 'See where my money goes' }))
    await user.click(await screen.findByRole('button', { name: 'Continue' }))
    await user.click(await screen.findByRole('button', { name: 'Later' }))

    await waitFor(() => expect(onDone).toHaveBeenCalled())
    // Kept as it was, not overwritten by an empty answer.
    expect(api.auth.updateMe).toHaveBeenCalledWith({
      preferences: expect.objectContaining({ display_name: 'Leo Martins' }),
    })
  })

  it('reads who it is for and what they want from one sentence', async () => {
    api.onboarding.get.mockResolvedValue(state({ assistant: true }))
    api.onboarding.interpret.mockResolvedValue({ audience: 'couple', intents: ['household'], branch: {} })
    const onDone = vi.fn()
    const { user } = renderWithProviders(<OnboardingConversation onDone={onDone} />)

    await user.click(await screen.findByRole('button', { name: 'Skip' }))
    await screen.findByRole('button', { name: 'Just me' })
    await user.type(screen.getByLabelText('Tell me in your own words'), 'my wife and I want to split the bills{Enter}')

    expect(await screen.findByText('Got it: Me and my partner or family · Run the household money together.')).toBeInTheDocument()
    expect(api.onboarding.interpret).toHaveBeenCalledWith('my wife and I want to split the bills', undefined)
    // Straight to the follow-up of household: how they split.
    expect(await screen.findByText('How do you split expenses?')).toBeInTheDocument()
  })

  it('asks the assistant one follow-up, offers its answers and keeps the reply', async () => {
    api.onboarding.get.mockResolvedValue(state({ assistant: true }))
    api.onboarding.followUp.mockResolvedValue({
      question: 'Roughly how much will the trip cost?',
      suggestions: [{ label: 'Under $3k', value: '2000.00' }, { label: '$3k to $8k', value: '5500.00' }],
    })
    const onDone = vi.fn()
    const { user } = renderWithProviders(<OnboardingConversation onDone={onDone} />)

    await user.click(await screen.findByRole('button', { name: 'Skip' }))
    await user.click(await screen.findByRole('button', { name: 'Just me' }))
    await user.click(await screen.findByRole('button', { name: 'Save for a dream' }))
    await user.click(await screen.findByRole('button', { name: 'Continue' }))
    await user.click(await screen.findByRole('button', { name: 'A trip' }))
    await user.click(await screen.findByRole('button', { name: 'In a year' }))

    expect(await screen.findByText('Roughly how much will the trip cost?')).toBeInTheDocument()
    expect(api.onboarding.followUp).toHaveBeenCalledWith({ audience: 'personal', intents: ['dream'], branch: { what: 'trip', when: '1y' } })
    await user.click(await screen.findByRole('button', { name: '$3k to $8k' }))
    await user.click(await screen.findByRole('button', { name: 'Later' }))

    await waitFor(() => expect(onDone).toHaveBeenCalled())
    expect(api.onboarding.save).toHaveBeenCalledWith(expect.objectContaining({
      // The amount behind the suggestion goes with it, for the goal it prices.
      notes: [{ question: 'Roughly how much will the trip cost?', answer: '$3k to $8k', value: '5500.00' }],
    }))
  })

  it('goes straight to the numbers when the assistant has nothing to ask', async () => {
    api.onboarding.get.mockResolvedValue(state({ assistant: true }))
    const { user } = renderWithProviders(<OnboardingConversation onDone={vi.fn()} />)

    await user.click(await screen.findByRole('button', { name: 'Skip' }))
    await user.click(await screen.findByRole('button', { name: 'Just me' }))
    await user.click(await screen.findByRole('button', { name: 'Build an emergency fund' }))
    await user.click(await screen.findByRole('button', { name: 'Continue' }))
    await user.click(await screen.findByRole('button', { name: '6 months' }))

    expect(await screen.findByRole('button', { name: 'Later' })).toBeInTheDocument()
    expect(api.onboarding.followUp).toHaveBeenCalledTimes(1)
  })

  it('types each of its lines before showing it, and offers the choices only once the question is there', async () => {
    vi.stubGlobal('matchMedia', (query: string) => ({ matches: false, media: query, addEventListener: () => {}, removeEventListener: () => {} }))
    const { user } = renderWithProviders(<OnboardingConversation onDone={vi.fn()} />)
    // Past the welcome first.
    await user.click(screen.getByRole('dialog', { name: 'Welcome' }))

    expect(await screen.findByLabelText('Securo is typing')).toBeInTheDocument()
    expect(screen.queryByText('What should I call you?')).not.toBeInTheDocument()
    expect(await screen.findByText('What should I call you?', {}, { timeout: 3000 })).toBeInTheDocument()
    await waitFor(() => expect(screen.queryByLabelText('Securo is typing')).not.toBeInTheDocument())
    expect(screen.getByLabelText('Your first name')).toBeVisible()
  })

  it('opens on the logo and a welcome written letter by letter, then the conversation', async () => {
    vi.stubGlobal('matchMedia', (query: string) => ({ matches: false, media: query, addEventListener: () => {}, removeEventListener: () => {} }))
    auth.user = { ...ACCOUNT, preferences: { language: 'en', display_name: 'Leo Martins' } }
    renderWithProviders(<OnboardingConversation onDone={vi.fn()} />)

    const welcome = screen.getByRole('dialog', { name: 'Welcome, Leo' })
    // Written as it goes: partly there, then whole, with the tagline after it.
    await waitFor(() => expect(welcome.textContent).toMatch(/^Wel/), { timeout: 2000 })
    expect(welcome.textContent).not.toContain('Welcome, Leo')
    await waitFor(() => expect(welcome.textContent).toContain('Welcome, Leo'), { timeout: 3000 })
    expect(screen.getByText('Your money, on your terms.')).toBeInTheDocument()

    // Then out to the conversation, on its own.
    expect(await screen.findByText(/^Hi, Leo! I'm Securo\./, {}, { timeout: 5000 })).toBeInTheDocument()
    expect(screen.queryByRole('dialog', { name: 'Welcome, Leo' })).not.toBeInTheDocument()
  }, 10000)

  it('skips the welcome with a key, and has none when motion is reduced', async () => {
    vi.stubGlobal('matchMedia', (query: string) => ({ matches: false, media: query, addEventListener: () => {}, removeEventListener: () => {} }))
    const { user, unmount } = renderWithProviders(<OnboardingConversation onDone={vi.fn()} />)
    expect(screen.getByRole('dialog', { name: 'Welcome' })).toBeInTheDocument()
    await user.keyboard('{Enter}')
    await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Welcome' })).not.toBeInTheDocument())
    unmount()

    vi.stubGlobal('matchMedia', (query: string) => ({ matches: query.includes('reduce'), media: query, addEventListener: () => {}, removeEventListener: () => {} }))
    renderWithProviders(<OnboardingConversation onDone={vi.fn()} />)
    expect(screen.queryByRole('dialog', { name: 'Welcome' })).not.toBeInTheDocument()
    expect(screen.getByText('What should I call you?')).toBeInTheDocument()
  })





  it('shows a reply typed to the follow-up once', async () => {
    api.onboarding.get.mockResolvedValue(state({ assistant: true }))
    api.onboarding.followUp.mockResolvedValue({ question: 'How much will it cost?', suggestions: [] })
    const { user } = renderWithProviders(<OnboardingConversation onDone={vi.fn()} />)

    await user.click(screen.getByRole('button', { name: 'Skip' }))
    await user.click(await screen.findByRole('button', { name: 'Just me' }))
    await user.click(await screen.findByRole('button', { name: 'Save for a dream' }))
    await user.click(await screen.findByRole('button', { name: 'Continue' }))
    await user.click(await screen.findByRole('button', { name: 'A trip' }))
    await user.click(await screen.findByRole('button', { name: 'In a year' }))
    await screen.findByText('How much will it cost?')
    await user.type(await screen.findByLabelText('Tell me in your own words'), 'About 6000{Enter}')

    await screen.findByRole('button', { name: 'Later' })
    expect(screen.getAllByText('About 6000')).toHaveLength(1)
  })

  it('lets nothing else answer while the assistant reads a sentence', async () => {
    api.onboarding.get.mockResolvedValue(state({ assistant: true }))
    api.onboarding.interpret.mockImplementation(() => new Promise(() => {}))
    const { user } = renderWithProviders(<OnboardingConversation onDone={vi.fn()} />)

    await user.click(screen.getByRole('button', { name: 'Skip' }))
    await screen.findByRole('button', { name: 'Just me' })
    await user.type(screen.getByLabelText('Tell me in your own words'), 'we share the bills{Enter}')

    await waitFor(() => expect(screen.getByRole('button', { name: 'Just me' }).closest('[inert]')).not.toBeNull())
    // Skipping the whole setup stays possible.
    expect(screen.getByRole('button', { name: 'Skip setup' }).closest('[inert]')).toBeNull()
  })

  it('offers to retry when the questions do not load', async () => {
    api.onboarding.get.mockRejectedValueOnce(new Error('offline')).mockResolvedValue(state())
    const { user } = renderWithProviders(<OnboardingConversation onDone={vi.fn()} />)

    await user.click(screen.getByRole('button', { name: 'Skip' }))
    await user.click(await screen.findByRole('button', { name: 'Retry' }))

    expect(await screen.findByRole('button', { name: 'Just me' })).toBeInTheDocument()
    expect(screen.queryByText("I couldn't load the questions.")).not.toBeInTheDocument()
  })

  it('still finishes when the browser refuses to store its note', async () => {
    const setItem = vi.spyOn(Storage.prototype, 'setItem').mockImplementation((key: string) => {
      if (key.startsWith('onboarding_completed')) throw new Error('QuotaExceededError')
    })
    const onDone = vi.fn()
    const { user } = renderWithProviders(<OnboardingConversation onDone={onDone} />)

    await user.click(screen.getByRole('button', { name: 'Skip setup' }))

    await waitFor(() => expect(onDone).toHaveBeenCalled())
    expect(api.onboarding.skip).toHaveBeenCalled()
    setItem.mockRestore()
  })
})
