import { useRef, useState } from 'react'
import { useLocation } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, screen, waitFor } from '@testing-library/react'

import { GlobalChatPanel } from '@/components/global-chat-panel'
import { useUnreadAnswers } from '@/hooks/use-active-runs'
import { renderWithProviders, t } from '@/test/utils'

/** What the agent button reads: the unread answers, as the app counts them. */
function UnreadCount() {
  return <output data-testid="unread">{useUnreadAnswers(true).length}</output>
}

const api = vi.hoisted(() => ({
  list: vi.fn(),
  getDefault: vi.fn(),
  messages: vi.fn(),
  conversations: vi.fn(),
  streamChat: vi.fn(),
  knowledge: vi.fn(),
  connections: vi.fn(),
  activeRun: vi.fn(),
  cancelRun: vi.fn(),
  followRun: vi.fn(),
  markRead: vi.fn(),
  unread: vi.fn(),
}))

const flags = vi.hoisted(() => ({ managedInstance: false }))
vi.mock('@/hooks/use-feature-flags', () => ({
  useFeatureFlags: () => ({ isLoading: false, agentsEnabled: true, managedInstance: flags.managedInstance }),
}))
vi.mock('@/contexts/workspace-context', () => ({ useWorkspace: () => ({ canWrite: true }) }))
// Proposal cards format their dates in the viewer's locale, which needs a session.
vi.mock('@/hooks/use-display-locale', () => ({ useDateLocale: () => 'en-GB', useDisplayLocale: () => 'en-GB' }))

vi.mock('@/lib/api', () => ({
  agents: {
    list: api.list,
    getDefault: api.getDefault,
    knowledge: { list: api.knowledge },
    connections: { list: api.connections },
    runs: { active: api.activeRun, cancel: api.cancelRun },
    conversations: {
      list: api.conversations,
      messages: api.messages,
      generateTitle: vi.fn().mockResolvedValue({}),
      markRead: api.markRead,
      unread: api.unread,
    },
  },
}))

vi.mock('@/lib/agents-stream', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/agents-stream')>()),
  streamChat: api.streamChat,
  followRun: api.followRun,
}))

// No answer is being written unless a test says so (ADR 0068).
beforeEach(() => {
  api.activeRun.mockResolvedValue({ run_id: null, status: null })
  api.cancelRun.mockResolvedValue(undefined)
  api.followRun.mockResolvedValue(undefined)
  api.markRead.mockResolvedValue(undefined)
  api.unread.mockResolvedValue({ count: 0, items: [] })
})

const STORAGE_KEY = 'securo.global-chat'
const agent = { id: 'agent-1', name: 'Helper' }

function stored() {
  return JSON.parse(localStorage.getItem(STORAGE_KEY) ?? '{}')
}

function httpError(status: number) {
  return Object.assign(new Error(`HTTP ${status}`), { response: { status } })
}

describe('GlobalChatPanel stored conversation', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
    localStorage.setItem(STORAGE_KEY, JSON.stringify({ agentId: 'agent-1', conversationByAgent: { 'agent-1': 'conv-gone' } }))
    api.list.mockResolvedValue([agent])
    api.getDefault.mockResolvedValue(agent)
    api.conversations.mockResolvedValue([])
    api.streamChat.mockResolvedValue(undefined)
  })

  it('forgets a conversation that was deleted elsewhere, so the next message starts a new one', async () => {
    api.messages.mockRejectedValue(httpError(404))
    const { user } = renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} />)

    await waitFor(() => expect(stored().conversationByAgent?.['agent-1']).toBeUndefined())
    // Only the one request: a 404 is not retried.
    expect(api.messages).toHaveBeenCalledTimes(1)

    const input = await screen.findByRole('textbox')
    await user.type(input, 'hello{Enter}')
    await waitFor(() => expect(api.streamChat).toHaveBeenCalled())
    expect(api.streamChat.mock.calls[0][0]).toMatchObject({ agentId: 'agent-1', conversationId: null })
  })

  it('keeps the conversation when loading it fails for another reason', async () => {
    api.messages.mockRejectedValue(httpError(500))
    renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} />)

    // Retried once, like any other failed load (the app default), then kept.
    await waitFor(() => expect(api.messages).toHaveBeenCalledTimes(2), { timeout: 3000 })
    expect(stored().conversationByAgent?.['agent-1']).toBe('conv-gone')
  })
})

describe('GlobalChatPanel message from elsewhere', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
    api.list.mockResolvedValue([agent])
    api.getDefault.mockResolvedValue(agent)
    api.conversations.mockResolvedValue([])
    api.messages.mockResolvedValue([])
    api.streamChat.mockResolvedValue(undefined)
  })

  it('sends a message typed in the dashboard to the default agent, once', async () => {
    const sent = vi.fn()
    const { rerender } = renderWithProviders(
      <GlobalChatPanel open onOpenChange={() => {}} initialMessage="How am I doing?" onInitialMessageSent={sent} />,
    )
    await waitFor(() => expect(api.streamChat).toHaveBeenCalledTimes(1))
    expect(api.streamChat.mock.calls[0][0]).toMatchObject({ agentId: 'agent-1', content: 'How am I doing?' })
    expect(sent).toHaveBeenCalledTimes(1)

    rerender(<GlobalChatPanel open onOpenChange={() => {}} initialMessage="How am I doing?" onInitialMessageSent={sent} />)
    expect(api.streamChat).toHaveBeenCalledTimes(1)

    // Taken (cleared by the parent), then a new question while the panel is still open.
    rerender(<GlobalChatPanel open onOpenChange={() => {}} initialMessage={null} onInitialMessageSent={sent} />)
    rerender(<GlobalChatPanel open onOpenChange={() => {}} initialMessage="And next month?" onInitialMessageSent={sent} />)
    await waitFor(() => expect(api.streamChat).toHaveBeenCalledTimes(2))
    expect(api.streamChat.mock.calls[1][0]).toMatchObject({ content: 'And next month?' })
  })
})

describe('GlobalChatPanel message waiting for the default agent', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
    api.conversations.mockResolvedValue([])
    api.messages.mockResolvedValue([])
    api.streamChat.mockResolvedValue(undefined)
  })

  it('goes to the default agent, not the first one listed, once the default is known', async () => {
    let answer: (value: unknown) => void = () => {}
    api.list.mockResolvedValue([{ id: 'first', name: 'First' }, { id: 'chosen', name: 'Chosen' }])
    api.getDefault.mockReturnValue(new Promise((done) => { answer = done }))
    renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} initialMessage="Hi" onInitialMessageSent={() => {}} />)

    await new Promise((done) => setTimeout(done, 50))
    expect(api.streamChat).not.toHaveBeenCalled()
    answer({ id: 'chosen', name: 'Chosen' })
    await waitFor(() => expect(api.streamChat).toHaveBeenCalledTimes(1))
    expect(api.streamChat.mock.calls[0][0]).toMatchObject({ agentId: 'chosen', content: 'Hi' })
  })

  it('looks up the default when the saved agent no longer exists', async () => {
    localStorage.setItem(STORAGE_KEY, JSON.stringify({ agentId: 'deleted' }))
    let answer: (value: unknown) => void = () => {}
    api.list.mockResolvedValue([{ id: 'first', name: 'First' }, { id: 'chosen', name: 'Chosen' }])
    api.getDefault.mockReturnValue(new Promise((done) => { answer = done }))
    renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} initialMessage="Hi" onInitialMessageSent={() => {}} />)

    await waitFor(() => expect(api.getDefault).toHaveBeenCalled())
    expect(api.streamChat).not.toHaveBeenCalled()
    answer({ id: 'chosen', name: 'Chosen' })
    await waitFor(() => expect(api.streamChat).toHaveBeenCalledTimes(1))
    expect(api.streamChat.mock.calls[0][0]).toMatchObject({ agentId: 'chosen' })
  })
})

describe('GlobalChatPanel on a hosted instance', () => {
  const assistant = { id: 'managed-1', name: 'Assistant', is_managed: true, is_default: false }

  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
    flags.managedInstance = true
    api.getDefault.mockResolvedValue(assistant)
    api.conversations.mockResolvedValue([])
    api.messages.mockResolvedValue([])
    api.streamChat.mockResolvedValue(undefined)
    api.knowledge.mockResolvedValue({ items: [] })
  })

  afterEach(() => {
    flags.managedInstance = false
  })

  it('talks to the workspace assistant, never lists agents or links to the builder', async () => {
    // A saved pick from another instance must not override the one assistant.
    localStorage.setItem(STORAGE_KEY, JSON.stringify({ agentId: 'other' }))
    renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} initialMessage="Hi" onInitialMessageSent={() => {}} />)

    await waitFor(() => expect(api.streamChat).toHaveBeenCalledTimes(1))
    expect(api.streamChat.mock.calls[0][0]).toMatchObject({ agentId: 'managed-1', content: 'Hi' })
    expect(api.list).not.toHaveBeenCalled()
    expect(screen.getAllByText(t('nav.assistant')).length).toBeGreaterThan(0)
    expect(screen.queryByRole('combobox', { name: t('agents.globalChat.selectAgent') })).not.toBeInTheDocument()
    expect(screen.queryByRole('link', { name: t('agents.globalChat.openSettings') })).not.toBeInTheDocument()
  })

  it('opens the assistant knowledge base inside the panel', async () => {
    const { user } = renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} />)

    await user.click(await screen.findByRole('button', { name: t('agents.globalChat.knowledge') }))

    expect(await screen.findByText(t('agents.knowledge.empty'))).toBeInTheDocument()
    expect(api.knowledge).toHaveBeenCalledWith('managed-1')
  })

  it('names no model or provider, even if the answer carried them', async () => {
    api.getDefault.mockResolvedValue({ ...assistant, provider: 'openai', model: 'vendor/some-model' })
    renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} />)

    expect(await screen.findAllByText(t('nav.assistant'))).not.toHaveLength(0)
    expect(screen.queryByText(/some-model/)).not.toBeInTheDocument()
    expect(screen.queryByText(/openai/)).not.toBeInTheDocument()
    expect(api.connections).not.toHaveBeenCalled()
  })

  it('says the assistant is unavailable, with no way to the builder, when it cannot be had', async () => {
    api.getDefault.mockRejectedValue(httpError(404))
    renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} />)

    expect(await screen.findByText(t('agents.globalChat.managedUnavailable'))).toBeInTheDocument()
    expect(screen.queryByText(t('agents.globalChat.openAgents'))).not.toBeInTheDocument()
  })

  it('names the assistant in the interface language and keeps the technical details out of sight', async () => {
    api.messages.mockResolvedValue([
      { id: 'm1', role: 'user', content: 'Goals?' },
      { id: 'm2', role: 'assistant', content: 'Here is one.', tool_calls: [
        { id: 'tc1', name: 'securo__list_goals', arguments: {} },
        { id: 'tc2', name: 'securo__propose_create_goal', arguments: {} },
      ] },
      { id: 'm3', role: 'tool', content: '[]', tool_result: { tool_call_id: 'tc1', ok: true, data: [] } },
      { id: 'm4', role: 'tool', content: '{}', tool_result: { tool_call_id: 'tc2', ok: true, data: {
        kind: 'create_goal', proposed: { name: 'Trip', target_amount: 5000, currency: 'BRL', deadline: null, initial_amount: 0 },
      } } },
    ])
    localStorage.setItem(STORAGE_KEY, JSON.stringify({ agentId: 'managed-1', conversationByAgent: { 'managed-1': 'conv-1' } }))
    api.getDefault.mockResolvedValue({ ...assistant, name: 'Operator helper v2' })
    renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} />)

    await screen.findByText('Here is one.')
    // Its stored name is the operator's; the person reads the app's word for it.
    expect(screen.getAllByText(t('nav.assistant')).length).toBeGreaterThan(0)
    expect(screen.queryByText('Operator helper v2')).not.toBeInTheDocument()
    // The proposal stays, without its raw payload; the tool lines go.
    expect(screen.getByRole('button', { name: /Apply/ })).toBeInTheDocument()
    expect(screen.queryByText(t('agents.proposal.showRaw'))).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: t('agents.chat.toolCalls', { n: 1 }) })).not.toBeInTheDocument()
  })
})

const WINDOW_KEY = 'securo.global-chat.window'

function setScreen(width: number, height: number, wide: boolean) {
  Object.defineProperty(window, 'innerWidth', { configurable: true, value: width })
  Object.defineProperty(window, 'innerHeight', { configurable: true, value: height })
  window.matchMedia = ((query: string) => ({
    matches: wide,
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  })) as unknown as typeof window.matchMedia
}

function chatWindow() {
  return screen.getByRole('dialog')
}

/** A phone-sized screen; the function returned widens it, as the media queries report it. */
function narrowScreen() {
  const listeners = new Set<() => void>()
  let wide = false
  window.matchMedia = ((query: string) => ({
    get matches() {
      return wide
    },
    media: query,
    addEventListener: (_: string, fn: () => void) => listeners.add(fn),
    removeEventListener: (_: string, fn: () => void) => listeners.delete(fn),
  })) as unknown as typeof window.matchMedia
  Object.defineProperty(window, 'innerWidth', { configurable: true, value: 390 })
  Object.defineProperty(window, 'innerHeight', { configurable: true, value: 844 })
  return (width: number, height: number) =>
    act(() => {
      Object.defineProperty(window, 'innerWidth', { configurable: true, value: width })
      Object.defineProperty(window, 'innerHeight', { configurable: true, value: height })
      wide = true
      listeners.forEach((fn) => fn())
    })
}

describe('GlobalChatPanel floating window', () => {
  const originalMatchMedia = window.matchMedia
  const originalSize = { width: window.innerWidth, height: window.innerHeight }

  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
    api.list.mockResolvedValue([agent])
    api.getDefault.mockResolvedValue(agent)
    api.conversations.mockResolvedValue([])
    api.messages.mockResolvedValue([])
    setScreen(1440, 900, true)
  })

  afterEach(() => {
    window.matchMedia = originalMatchMedia
    setScreen(originalSize.width, originalSize.height, false)
  })

  it('pops out into a floating window and docks back, remembering the choice', async () => {
    const { user } = renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} />)
    expect(chatWindow()).toHaveAttribute('data-chat-mode', 'panel')

    await user.click(screen.getByRole('button', { name: t('agents.globalChat.float') }))
    expect(chatWindow()).toHaveAttribute('data-chat-mode', 'floating')
    // Opens in the bottom-right corner, 16px from the edges.
    expect(chatWindow().style.left).toBe(`${1440 - 420 - 16}px`)
    expect(chatWindow().style.top).toBe(`${900 - 640 - 16}px`)
    expect(JSON.parse(localStorage.getItem(WINDOW_KEY)!)).toMatchObject({ mode: 'floating' })
    // The page behind stays usable: no veil over it.
    expect(document.querySelector('.backdrop-blur-\\[3px\\]')).toBeNull()

    await user.click(screen.getByRole('button', { name: t('agents.globalChat.dock') }))
    expect(chatWindow()).toHaveAttribute('data-chat-mode', 'panel')
    expect(JSON.parse(localStorage.getItem(WINDOW_KEY)!)).toMatchObject({ mode: 'panel' })
  })

  it('moves with the arrow keys on its grip and keeps the spot for next time', async () => {
    localStorage.setItem(WINDOW_KEY, JSON.stringify({ mode: 'floating', position: { x: 200, y: 100 } }))
    const { user, unmount } = renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} />)
    expect(chatWindow().style.left).toBe('200px')

    // The chat takes focus once it mounts; move it to the grip after that.
    await screen.findByRole('textbox')
    screen.getByRole('button', { name: t('agents.globalChat.move') }).focus()
    await user.keyboard('{ArrowRight}{ArrowDown}')
    expect(chatWindow().style.left).toBe('224px')
    expect(chatWindow().style.top).toBe('124px')
    unmount()

    renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} />)
    expect(chatWindow().style.left).toBe('224px')
    expect(chatWindow().style.top).toBe('124px')
  })

  it('never leaves the screen, also when the screen gets smaller', async () => {
    localStorage.setItem(WINDOW_KEY, JSON.stringify({ mode: 'floating', position: { x: 1000, y: 240 } }))
    const { user } = renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} />)
    expect(chatWindow().style.left).toBe('1000px')

    // Pushed against the top edge, it stops at the margin.
    await screen.findByRole('textbox')
    screen.getByRole('button', { name: t('agents.globalChat.move') }).focus()
    await user.keyboard('{ArrowUp>20/}')
    expect(chatWindow().style.top).toBe('16px')

    act(() => {
      setScreen(1024, 600, true)
      window.dispatchEvent(new Event('resize'))
    })
    expect(chatWindow().style.left).toBe(`${1024 - 420 - 16}px`)
    // Shorter than the window: it shrinks to fit between the margins.
    expect(chatWindow().style.height).toBe(`${600 - 32}px`)
    expect(chatWindow().style.top).toBe('16px')
  })

  it('measures the screen when it becomes wide enough to float, not only on the next resize', async () => {
    // Mounted on a narrow screen, where the saved floating choice is put aside.
    localStorage.setItem(WINDOW_KEY, JSON.stringify({ mode: 'floating' }))
    const widen = narrowScreen()
    renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} />)
    expect(chatWindow()).toHaveAttribute('data-chat-mode', 'panel')

    // The screen widens; only the media query reports it, before any resize.
    widen(1024, 600)
    expect(chatWindow()).toHaveAttribute('data-chat-mode', 'floating')
    expect(chatWindow().style.height).toBe(`${600 - 32}px`)
    expect(chatWindow().style.top).toBe('16px')
    expect(chatWindow().style.left).toBe(`${1024 - 420 - 16}px`)
  })

  it('keeps its spot while docked, and floats back to it', async () => {
    localStorage.setItem(WINDOW_KEY, JSON.stringify({ mode: 'panel', position: { x: 200, y: 100 } }))
    const { user } = renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} />)
    expect(chatWindow()).toHaveAttribute('data-chat-mode', 'panel')

    await user.click(screen.getByRole('button', { name: t('agents.globalChat.float') }))
    expect(chatWindow().style.left).toBe('200px')
    expect(chatWindow().style.top).toBe('100px')
  })

  it.each([
    ['is cancelled', (el: Element) => fireEvent.pointerCancel(el)],
    ['loses the pointer capture', (el: Element) => fireEvent.lostPointerCapture(el)],
  ])('goes back to its spot when a drag %s, and the arrow keys still move it', async (_, interrupt) => {
    localStorage.setItem(WINDOW_KEY, JSON.stringify({ mode: 'floating', position: { x: 200, y: 100 } }))
    const { user } = renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} />)
    await screen.findByRole('textbox')
    const grip = screen.getByRole('button', { name: t('agents.globalChat.move') })

    await user.pointer([
      { keys: '[MouseLeft>]', target: grip, coords: { clientX: 210, clientY: 110 } },
      { target: grip, coords: { clientX: 410, clientY: 310 } },
    ])
    expect(chatWindow().style.left).toBe('400px')

    act(() => {
      interrupt(grip)
    })
    expect(chatWindow().style.left).toBe('200px')
    expect(chatWindow().style.top).toBe('100px')

    grip.focus()
    await user.keyboard('{ArrowRight}')
    expect(chatWindow().style.left).toBe('224px')
  })

  it('resizes from any edge or corner and keeps the size for next time', async () => {
    localStorage.setItem(WINDOW_KEY, JSON.stringify({ mode: 'floating', position: { x: 200, y: 100 } }))
    const { user, unmount } = renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} />)
    await screen.findByRole('textbox')
    const handle = (edge: string) => document.querySelector(`[data-resize-edge="${edge}"]`) as HTMLElement

    // The bottom-right corner grows the window, the top-left corner stays.
    await user.pointer([
      { keys: '[MouseLeft>]', target: handle('se'), coords: { clientX: 620, clientY: 740 } },
      { target: handle('se'), coords: { clientX: 720, clientY: 790 } },
      { keys: '[/MouseLeft]', target: handle('se'), coords: { clientX: 720, clientY: 790 } },
    ])
    expect(chatWindow().style.width).toBe('520px')
    expect(chatWindow().style.height).toBe('690px')
    expect(chatWindow().style.left).toBe('200px')

    // The left edge moves the window's left side and keeps its right side.
    await user.pointer([
      { keys: '[MouseLeft>]', target: handle('w'), coords: { clientX: 200, clientY: 400 } },
      { target: handle('w'), coords: { clientX: 150, clientY: 400 } },
      { keys: '[/MouseLeft]', target: handle('w'), coords: { clientX: 150, clientY: 400 } },
    ])
    expect(chatWindow().style.left).toBe('150px')
    expect(chatWindow().style.width).toBe('570px')
    expect(JSON.parse(localStorage.getItem(WINDOW_KEY)!)).toMatchObject({
      size: { width: 570, height: 690 }, position: { x: 150, y: 100 },
    })
    unmount()

    renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} />)
    expect(chatWindow().style.width).toBe('570px')
    expect(chatWindow().style.height).toBe('690px')
  })

  it('does not shrink below its minimum, and a double-click restores the size', async () => {
    localStorage.setItem(WINDOW_KEY, JSON.stringify({ mode: 'floating', position: { x: 200, y: 100 }, size: { width: 600, height: 700 } }))
    const { user } = renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} />)
    await screen.findByRole('textbox')
    const corner = document.querySelector('[data-resize-edge="se"]') as HTMLElement

    await user.pointer([
      { keys: '[MouseLeft>]', target: corner, coords: { clientX: 800, clientY: 800 } },
      { target: corner, coords: { clientX: 0, clientY: 0 } },
      { keys: '[/MouseLeft]', target: corner, coords: { clientX: 0, clientY: 0 } },
    ])
    expect(chatWindow().style.width).toBe('400px')
    expect(chatWindow().style.height).toBe('420px')

    await user.dblClick(corner)
    expect(chatWindow().style.width).toBe('420px')
    expect(chatWindow().style.height).toBe('640px')
  })

  it('resizes with Shift and the arrow keys on its grip', async () => {
    localStorage.setItem(WINDOW_KEY, JSON.stringify({ mode: 'floating', position: { x: 200, y: 100 } }))
    const { user } = renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} />)
    await screen.findByRole('textbox')
    screen.getByRole('button', { name: t('agents.globalChat.move') }).focus()
    await user.keyboard('{Shift>}{ArrowRight}{ArrowDown}{/Shift}')
    expect(chatWindow().style.width).toBe('444px')
    expect(chatWindow().style.height).toBe('664px')
    expect(chatWindow().style.left).toBe('200px')
  })

  it('goes back to its size when a resize is cancelled', async () => {
    localStorage.setItem(WINDOW_KEY, JSON.stringify({ mode: 'floating', position: { x: 200, y: 100 } }))
    const { user } = renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} />)
    await screen.findByRole('textbox')
    const corner = document.querySelector('[data-resize-edge="se"]') as HTMLElement
    await user.pointer([
      { keys: '[MouseLeft>]', target: corner, coords: { clientX: 620, clientY: 740 } },
      { target: corner, coords: { clientX: 720, clientY: 790 } },
    ])
    expect(chatWindow().style.width).toBe('520px')
    act(() => {
      fireEvent.pointerCancel(corner)
    })
    expect(chatWindow().style.width).toBe('420px')
    expect(localStorage.getItem(WINDOW_KEY)).not.toContain('"size"')
  })

  it('drops a drag the chat closed in the middle of, and reopens at its spot', async () => {
    localStorage.setItem(WINDOW_KEY, JSON.stringify({ mode: 'floating', position: { x: 200, y: 100 } }))
    const { user, rerender } = renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} />)
    await screen.findByRole('textbox')
    const grip = screen.getByRole('button', { name: t('agents.globalChat.move') })

    await user.pointer([
      { keys: '[MouseLeft>]', target: grip, coords: { clientX: 210, clientY: 110 } },
      { target: grip, coords: { clientX: 410, clientY: 310 } },
    ])
    expect(chatWindow().style.left).toBe('400px')

    // Closed mid-drag (Esc): the header goes away before the release arrives.
    rerender(<GlobalChatPanel open={false} onOpenChange={() => {}} />)
    rerender(<GlobalChatPanel open onOpenChange={() => {}} />)
    await screen.findByRole('textbox')
    expect(chatWindow().style.left).toBe('200px')
    expect(chatWindow().style.top).toBe('100px')

    screen.getByRole('button', { name: t('agents.globalChat.move') }).focus()
    await user.keyboard('{ArrowRight}')
    expect(chatWindow().style.left).toBe('224px')
    expect(chatWindow().style.top).toBe('100px')
  })

  it('stays a panel on a phone, whatever was chosen on a wider screen', async () => {
    setScreen(390, 800, false)
    localStorage.setItem(WINDOW_KEY, JSON.stringify({ mode: 'floating', position: { x: 10, y: 10 } }))
    renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} />)

    expect(chatWindow()).toHaveAttribute('data-chat-mode', 'panel')
    expect(screen.queryByRole('button', { name: t('agents.globalChat.float') })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: t('agents.globalChat.move') })).not.toBeInTheDocument()
  })

  it('keeps the focus in the chat when widening the screen turns the panel into the window', async () => {
    localStorage.setItem(WINDOW_KEY, JSON.stringify({ mode: 'floating' }))
    const widen = narrowScreen()
    function Screen() {
      const back = useRef<HTMLButtonElement>(null)
      const [open, setOpen] = useState(true)
      return (
        <>
          <button ref={back}>Back here</button>
          <GlobalChatPanel open={open} onOpenChange={setOpen} returnFocusRef={back} />
        </>
      )
    }
    const { user } = renderWithProviders(<Screen />)
    await user.click(await screen.findByRole('textbox'))
    const back = screen.getByText('Back here')

    widen(1024, 600)
    expect(chatWindow()).toHaveAttribute('data-chat-mode', 'floating')
    // Radix hands the focus back one tick after the old content unmounts.
    await act(() => new Promise((done) => setTimeout(done, 10)))
    expect(back).not.toHaveFocus()

    // Closing for real still returns it.
    await user.click(screen.getByRole('textbox'))
    await user.keyboard('{Escape}')
    await waitFor(() => expect(back).toHaveFocus())
  })

  it('closes with its close button', async () => {
    localStorage.setItem(WINDOW_KEY, JSON.stringify({ mode: 'floating' }))
    const onOpenChange = vi.fn()
    const { user } = renderWithProviders(<GlobalChatPanel open onOpenChange={onOpenChange} />)

    await user.click(screen.getByRole('button', { name: t('common.close') }))
    expect(onOpenChange).toHaveBeenCalledWith(false)
  })

  it('switches agent from the list with the mouse, and pressing an option never drags the window', async () => {
    const other = { id: 'agent-2', name: 'Analyst' }
    api.list.mockResolvedValue([agent, other])
    localStorage.setItem(WINDOW_KEY, JSON.stringify({ mode: 'floating', position: { x: 200, y: 100 } }))
    const { user } = renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} />)

    await user.click(await screen.findByRole('combobox', { name: t('agents.globalChat.selectAgent') }))
    const option = await screen.findByRole('option', { name: 'Analyst' })
    // The list sits in a portal, but React still bubbles its pointer events
    // up to the header: press, move and release all on the option.
    await user.pointer([
      { keys: '[MouseLeft>]', target: option, coords: { clientX: 300, clientY: 300 } },
      { target: option, coords: { clientX: 500, clientY: 450 } },
      { keys: '[/MouseLeft]', target: option, coords: { clientX: 500, clientY: 450 } },
    ])

    expect(chatWindow().style.left).toBe('200px')
    expect(chatWindow().style.top).toBe('100px')
    await waitFor(() => expect(stored().agentId).toBe('agent-2'))
  })
})

describe('GlobalChatPanel agent activity', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
    localStorage.setItem(STORAGE_KEY, JSON.stringify({ agentId: 'agent-1', conversationByAgent: { 'agent-1': 'conv-1' } }))
    api.list.mockResolvedValue([agent])
    api.getDefault.mockResolvedValue(agent)
    api.conversations.mockResolvedValue([])
  })

  it('says what the agent is doing while it runs, with the tool calls folded away', async () => {
    api.messages.mockResolvedValue([])
    let emit: (ev: unknown) => void = () => {}
    let finish: () => void = () => {}
    api.streamChat.mockImplementation((opts: { onEvent: (ev: unknown) => void }) => {
      emit = opts.onEvent
      return new Promise<void>((done) => { finish = done })
    })
    const { user } = renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} />)

    await user.type(await screen.findByRole('textbox'), 'How much on food?{Enter}')
    expect(await screen.findByRole('status')).toHaveTextContent(t('agents.chat.thinking'))

    act(() => emit({ kind: 'tool_call', tool_name: 'securo__list_transactions', tool_args: { category: 'Food' } }))
    // A readable activity, never the tool's wire name.
    expect(screen.getByRole('status')).toHaveTextContent(t('agents.chat.activity.transactions'))
    expect(screen.getByRole('status')).not.toHaveTextContent(/securo__|list_transactions/)
    const toolLine = screen.getByRole('button', { name: t('agents.chat.toolCalls', { n: 1 }) })
    expect(toolLine).toHaveAttribute('aria-expanded', 'false')
    expect(screen.queryByText(/"category"/)).not.toBeInTheDocument()

    act(() => emit({ kind: 'tool_result', tool_name: 'securo__list_transactions', tool_result: { ok: true, data: { items: [1, 2] } } }))
    expect(screen.getByRole('status')).toHaveTextContent(t('agents.chat.thinking'))

    act(() => emit({ kind: 'text_delta', text: 'You spent 42 on food.' }))
    expect(screen.queryByRole('status')).not.toBeInTheDocument()
    expect(screen.getByText(/You spent 42 on food/)).toBeInTheDocument()

    await user.click(toolLine)
    await user.click(screen.getByRole('button', { name: /list_transactions/ }))
    expect(screen.getByText(t('agents.chat.toolArguments'))).toBeInTheDocument()
    expect(screen.getByText(/"category": "Food"/)).toBeInTheDocument()

    await act(async () => {
      emit({ kind: 'done' })
      finish()
    })
  })

  it('folds the tool calls of a reopened conversation the same way', async () => {
    api.messages.mockResolvedValue([
      { id: 'm1', role: 'user', content: 'Balance?' },
      { id: 'm2', role: 'assistant', content: null, tool_calls: [{ id: 'tc1', name: 'get_accounts', arguments: { kind: 'checking' } }] },
      { id: 'm3', role: 'tool', content: '{"items":[]}', tool_result: { tool_call_id: 'tc1', ok: true, data: { items: [] } } },
      { id: 'm4', role: 'assistant', content: 'Your balance is 10.' },
    ])
    const { user } = renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} />)

    const toolLine = await screen.findByRole('button', { name: t('agents.chat.toolCalls', { n: 1 }) })
    expect(screen.getByText('Your balance is 10.')).toBeInTheDocument()
    expect(screen.queryByText(/get_accounts/)).not.toBeInTheDocument()
    expect(screen.queryByRole('status')).not.toBeInTheDocument()

    await user.click(toolLine)
    await user.click(screen.getByRole('button', { name: /get_accounts/ }))
    expect(screen.getByText(t('agents.chat.toolResult'))).toBeInTheDocument()
    expect(screen.getByText(/"kind": "checking"/)).toBeInTheDocument()
  })

  it('shows when messages were sent, once per stretch of conversation', async () => {
    const today = new Date()
    const at = (h: number, m: number) => new Date(today.getFullYear(), today.getMonth(), today.getDate(), h, m).toISOString()
    api.messages.mockResolvedValue([
      { id: 'm1', role: 'user', content: 'Weekend spending?', created_at: at(9, 0) },
      { id: 'm2', role: 'assistant', content: 'Mostly food.', created_at: at(9, 1) },
      // Over an hour later: the time again.
      { id: 'm3', role: 'user', content: 'And now?', created_at: at(10, 30) },
      { id: 'm4', role: 'assistant', content: 'Still food.', created_at: at(10, 31) },
    ])
    renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} />)

    await screen.findByText('Still food.')
    const times = Array.from(document.querySelectorAll('time')).map((el) => el.textContent)
    expect(times).toHaveLength(2)
    const first = screen.getByText('Weekend spending?')
    const firstTime = document.querySelectorAll('time')[0]
    // Above the message it dates.
    expect(firstTime.compareDocumentPosition(first) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  })

  it('shows the time again inside a reply that runs past midnight', async () => {
    const day = new Date()
    const at = (offsetDays: number, h: number, m: number) =>
      new Date(day.getFullYear(), day.getMonth(), day.getDate() + offsetDays, h, m).toISOString()
    api.messages.mockResolvedValue([
      { id: 'm1', role: 'user', content: 'Long question', created_at: at(-1, 23, 58) },
      { id: 'm2', role: 'assistant', content: 'Looking.', tool_calls: [{ id: 'tc1', name: 'securo__aggregate', arguments: {} }], created_at: at(-1, 23, 59) },
      { id: 'm3', role: 'tool', content: '[]', tool_result: { tool_call_id: 'tc1', ok: true, data: [] }, created_at: at(0, 0, 0) },
      { id: 'm4', role: 'assistant', content: 'Here it is.', created_at: at(0, 0, 1) },
    ])
    renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} />)

    const answer = await screen.findByText('Here it is.')
    const times = document.querySelectorAll('time')
    // Yesterday's above the question, today's above the part after midnight.
    expect(times).toHaveLength(2)
    expect(times[1].compareDocumentPosition(answer) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    expect(screen.getByText('Looking.').compareDocumentPosition(times[1]) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  })

  it('compares across a tool-only round folded into the message before it', async () => {
    const day = new Date()
    const at = (offsetDays: number, h: number, m: number) =>
      new Date(day.getFullYear(), day.getMonth(), day.getDate() + offsetDays, h, m).toISOString()
    api.messages.mockResolvedValue([
      { id: 'm1', role: 'user', content: 'Long question', created_at: at(-1, 23, 58) },
      { id: 'm2', role: 'assistant', content: 'Looking.', created_at: at(-1, 23, 59) },
      // Tools only, after midnight: folded into "Looking.", never shown alone.
      { id: 'm3', role: 'assistant', content: null, tool_calls: [{ id: 'tc1', name: 'securo__aggregate', arguments: {} }], created_at: at(0, 0, 1) },
      { id: 'm4', role: 'tool', content: '[]', tool_result: { tool_call_id: 'tc1', ok: true, data: [] }, created_at: at(0, 0, 1) },
      { id: 'm5', role: 'assistant', content: 'Here it is.', created_at: at(0, 0, 2) },
    ])
    renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} />)

    const answer = await screen.findByText('Here it is.')
    const times = document.querySelectorAll('time')
    expect(times).toHaveLength(2)
    expect(times[1].compareDocumentPosition(answer) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  })

  it('shows each round of a reply as its own message, in order, with the tools it called', async () => {
    // The backend saves one assistant message per model round.
    api.messages.mockResolvedValue([
      { id: 'm1', role: 'user', content: 'Weekend spending?' },
      { id: 'm2', role: 'assistant', content: 'Looking at the last 3 months.', tool_calls: [{ id: 'tc1', name: 'securo__list_transactions', arguments: {} }] },
      { id: 'm3', role: 'tool', content: '[]', tool_result: { tool_call_id: 'tc1', ok: true, data: [] } },
      { id: 'm4', role: 'assistant', content: 'Now by day.', tool_calls: [{ id: 'tc2', name: 'securo__aggregate', arguments: {} }] },
      { id: 'm5', role: 'tool', content: '[]', tool_result: { tool_call_id: 'tc2', ok: true, data: [] } },
      { id: 'm6', role: 'assistant', content: 'You spend most on food.' },
      { id: 'm7', role: 'user', content: 'And goals?' },
      { id: 'm8', role: 'assistant', content: null, tool_calls: [{ id: 'tc3', name: 'securo__list_goals', arguments: {} }] },
      { id: 'm9', role: 'tool', content: '[]', tool_result: { tool_call_id: 'tc3', ok: true, data: [] } },
      { id: 'm10', role: 'assistant', content: 'No goals yet.' },
    ])
    renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} />)

    const first = await screen.findByText('Looking at the last 3 months.')
    const second = screen.getByText('Now by day.')
    const answer = screen.getByText('You spend most on food.')
    // Three messages, not one that grew: each round's text stands on its own.
    expect(first).not.toBe(second)
    expect(first.compareDocumentPosition(second) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    expect(second.compareDocumentPosition(answer) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    // Each round keeps its own tool calls, between its text and the next one.
    const calls = screen.getAllByRole('button', { name: t('agents.chat.toolCalls', { n: 1 }) })
    expect(calls).toHaveLength(3)
    expect(screen.queryByRole('button', { name: t('agents.chat.toolCalls', { n: 2 }) })).not.toBeInTheDocument()
    const goals = screen.getByText('No goals yet.')
    const follows = (a: Node, b: Node) => Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING)
    const order: Node[] = [first, calls[0], second, calls[1], answer, calls[2], goals]
    order.slice(1).forEach((node, i) => expect(follows(order[i], node)).toBe(true))
    // And each group holds its own round's call, not another round's.
    for (const [i, name] of ['securo__list_transactions', 'securo__aggregate', 'securo__list_goals'].entries()) {
      fireEvent.click(calls[i])
      const group = calls[i].parentElement as HTMLElement
      expect(group).toHaveTextContent(name)
      fireEvent.click(calls[i])
    }
  })
})

describe('GlobalChatPanel attachments', () => {
  beforeEach(() => {
    // jsdom has no blob URLs; the previews only need a string.
    URL.createObjectURL = vi.fn(() => 'blob:preview')
    URL.revokeObjectURL = vi.fn()
    vi.clearAllMocks()
    localStorage.clear()
    api.list.mockResolvedValue([agent])
    api.getDefault.mockResolvedValue(agent)
    api.conversations.mockResolvedValue([])
    api.messages.mockResolvedValue([])
    api.streamChat.mockResolvedValue(undefined)
  })

  it('sends a photo with the message, base64 encoded, and clears it after', async () => {
    const { user } = renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} />)
    // Once the agent is in, so the composer is the one that stays.
    await screen.findByPlaceholderText(t('agents.chat.placeholder', { name: 'Helper' }))
    await act(async () => { await new Promise((r) => setTimeout(r, 50)) })
    const picker = screen.getByTestId('chat-attachment-input')
    const photo = new File([new Uint8Array([0xff, 0xd8, 0xff, 0xe0])], 'receipt.jpg', { type: 'image/jpeg' })
    fireEvent.change(picker, { target: { files: [photo] } })
    // A photo shows as its thumbnail, made in the browser from the file.
    const thumb = await screen.findByRole('button', { name: t('agents.attachments.preview', { name: 'receipt.jpg' }) })
    expect(thumb.querySelector('img')).toHaveAttribute('src', 'blob:preview')
    // Opening it shows the photo larger.
    await user.click(thumb)
    expect(await screen.findByRole('img', { name: 'receipt.jpg' })).toHaveAttribute('src', 'blob:preview')
    await user.keyboard('{Escape}')

    // A file alone is a message: Send works with nothing typed.
    await user.click(screen.getByRole('button', { name: t('agents.chat.send') }))
    await waitFor(() => expect(api.streamChat).toHaveBeenCalledTimes(1))
    const sent = api.streamChat.mock.calls[0][0]
    expect(sent.content).toBe('')
    expect(sent.attachments).toEqual([
      { id: expect.any(String), name: 'receipt.jpg', media_type: 'image/jpeg', data: '/9j/4A==' },
    ])
    // The composer is empty again.
    expect(screen.queryByRole('button', { name: t('agents.attachments.remove', { name: 'receipt.jpg' }) })).not.toBeInTheDocument()
  })

  it('shows a file-only message right away, even after an earlier one', async () => {
    localStorage.setItem(STORAGE_KEY, JSON.stringify({ agentId: 'agent-1', conversationByAgent: { 'agent-1': 'conv-1' } }))
    // An earlier message with no text, only a file: its empty text must not
    // be taken for the new one.
    api.messages.mockResolvedValue([
      { id: 'u1', role: 'user', content: '', attachments: [{ name: 'old.png', kind: 'image', size: 10 }] },
      { id: 'a1', role: 'assistant', content: 'Got it.' },
    ])
    api.streamChat.mockImplementation(() => new Promise(() => {}))
    const { user } = renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} />)
    await screen.findByText('Got it.')
    const picker = screen.getByTestId('chat-attachment-input')
    fireEvent.change(picker, { target: { files: [new File([new Uint8Array([0xff, 0xd8, 0xff])], 'new.jpg', { type: 'image/jpeg' })] } })
    await screen.findByRole('button', { name: t('agents.attachments.preview', { name: 'new.jpg' }) })
    await user.click(screen.getByRole('button', { name: t('agents.chat.send') }))

    // The composer is clear, and the new message's photo is on screen.
    await waitFor(() => expect(api.streamChat).toHaveBeenCalledTimes(1))
    expect(screen.getAllByRole('button', { name: t('agents.attachments.preview', { name: 'new.jpg' }) })).toHaveLength(1)
  })

  it('refuses a file of another kind and says why', async () => {
    renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} />)
    const picker = await screen.findByTestId('chat-attachment-input')
    fireEvent.change(picker, { target: { files: [new File(['x'], 'notes.txt', { type: 'text/plain' })] } })
    expect(await screen.findByText(t('agents.attachments.errors.type'))).toBeInTheDocument()
    expect(screen.queryByText('notes.txt')).not.toBeInTheDocument()
  })
})

describe('GlobalChatPanel runs that outlive the panel (ADR 0068)', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
    localStorage.setItem(STORAGE_KEY, JSON.stringify({ agentId: 'agent-1', conversationByAgent: { 'agent-1': 'conv-1' } }))
    api.list.mockResolvedValue([agent])
    api.getDefault.mockResolvedValue(agent)
    api.conversations.mockResolvedValue([])
    api.messages.mockResolvedValue([{ id: 'u1', role: 'user', content: 'Weekend spending?' }])
    api.cancelRun.mockResolvedValue(undefined)
  })

  it('follows an answer still being written when the chat opens, and Stop cancels it', async () => {
    api.activeRun.mockResolvedValue({ run_id: 'run-1', status: 'running' })
    // The run already saved its first round; the replay sends it again.
    api.messages.mockResolvedValue([
      { id: 'u1', role: 'user', content: 'Weekend spending?' },
      { id: 'a1', role: 'assistant', content: 'Looking at your weekends' },
    ])
    let finish: () => void = () => {}
    api.followRun.mockImplementation(({ onEvent }) => {
      onEvent({ kind: 'text_delta', text: 'Looking at your weekends' })
      return new Promise<void>((resolve) => {
        finish = () => {
          onEvent({ kind: 'done', finish_reason: 'stop' })
          resolve()
        }
      })
    })
    const { user } = renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} />)

    expect(await screen.findByText(/Looking at your weekends/)).toBeInTheDocument()
    expect(api.followRun.mock.calls[0][0]).toMatchObject({ runId: 'run-1' })
    // Once, not from both the saved history and the replay.
    expect(screen.getAllByText(/Looking at your weekends/)).toHaveLength(1)

    await user.click(screen.getByRole('button', { name: t('agents.chat.stop') }))
    expect(api.cancelRun).toHaveBeenCalledWith('run-1')

    await act(async () => finish())
    await waitFor(() => expect(screen.queryByRole('button', { name: t('agents.chat.stop') })).not.toBeInTheDocument())
  })

  it('follows again from the last event when the stream drops before the end', async () => {
    api.activeRun.mockResolvedValue({ run_id: 'run-3', status: 'running' })
    api.followRun
      .mockImplementationOnce(async ({ onEvent }) => {
        onEvent({ kind: 'text_delta', text: 'First part' }, '7-0')
        // Dropped here: no `done`.
      })
      .mockImplementationOnce(({ onEvent }) => {
        onEvent({ kind: 'text_delta', text: ' and the rest' }, '8-0')
        return new Promise<void>((resolve) => {
          finish = () => {
            onEvent({ kind: 'done', finish_reason: 'stop' }, '9-0')
            resolve()
          }
        })
      })
    let finish: () => void = () => {}
    renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} />)

    await waitFor(() => expect(api.followRun).toHaveBeenCalledTimes(2), { timeout: 4000 })
    expect(api.followRun.mock.calls[1][0]).toMatchObject({ runId: 'run-3', after: '7-0' })
    // The rest of the answer joins what was there, on screen.
    expect(await screen.findByText(/First part and the rest/)).toBeInTheDocument()
    await act(async () => finish())
    await waitFor(() => expect(screen.queryByRole('button', { name: t('agents.chat.stop') })).not.toBeInTheDocument())
  })

  it('follows the run again when the send stream breaks after it started', async () => {
    api.activeRun.mockResolvedValue({ run_id: null, status: null })
    api.streamChat.mockImplementationOnce(async ({ onEvent }) => {
      onEvent({ kind: 'conversation', conversation_id: 'conv-1' }, '1-0')
      onEvent({ kind: 'run', run_id: 'run-9' }, '2-0')
      onEvent({ kind: 'text_delta', text: 'Half' }, '3-0')
      throw new TypeError('network error')
    })
    let finish: () => void = () => {}
    api.followRun.mockImplementationOnce(({ onEvent }) => {
      onEvent({ kind: 'text_delta', text: ' and done' }, '4-0')
      return new Promise<void>((resolve) => {
        finish = () => {
          onEvent({ kind: 'done', finish_reason: 'stop' }, '5-0')
          resolve()
        }
      })
    })
    const { user } = renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} />)
    await user.type(await screen.findByRole('textbox'), 'Go{Enter}')

    await waitFor(() => expect(api.followRun).toHaveBeenCalled(), { timeout: 4000 })
    expect(api.followRun.mock.calls[0][0]).toMatchObject({ runId: 'run-9', after: '3-0' })
    expect(await screen.findByText(/Half and done/)).toBeInTheDocument()
    await act(async () => finish())
    // No error for a drop the panel recovered from.
    expect(screen.queryByText(/network error/)).not.toBeInTheDocument()
  })

  it('lets go of a followed answer when another conversation opens', async () => {
    api.activeRun.mockResolvedValue({ run_id: 'run-4', status: 'running' })
    api.followRun.mockImplementation(({ onEvent }) => {
      onEvent({ kind: 'text_delta', text: 'Busy elsewhere' })
      return new Promise<void>(() => {})
    })
    const { user } = renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} />)
    await screen.findByText(/Busy elsewhere/)
    api.activeRun.mockResolvedValue({ run_id: null, status: null })

    await user.click(screen.getByRole('button', { name: t('agents.newConversation') }))
    await waitFor(() => expect(screen.queryByRole('button', { name: t('agents.chat.stop') })).not.toBeInTheDocument())
    expect(screen.queryByText(/Busy elsewhere/)).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: t('agents.chat.send') })).toBeInTheDocument()
  })

  it('keeps the next answer on screen when the last one finishes slowly', async () => {
    api.activeRun.mockResolvedValue({ run_id: null, status: null })
    api.messages.mockResolvedValue([])
    api.streamChat.mockImplementationOnce(async ({ onEvent }) => {
      onEvent({ kind: 'conversation', conversation_id: 'conv-1' }, '1-0')
      onEvent({ kind: 'text_delta', text: 'First answer' }, '2-0')
      onEvent({ kind: 'done', finish_reason: 'stop' }, '3-0')
    })
    const { user } = renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} />)
    // The history after the first answer takes its time.
    let release: () => void = () => {}
    let requested = false
    api.messages.mockImplementationOnce(() => new Promise((resolve) => {
      requested = true
      release = () => resolve([])
    }))
    await user.type(await screen.findByRole('textbox'), 'One{Enter}')
    // The first answer is done and its history is on its way, not back yet.
    await waitFor(() => expect(requested).toBe(true))
    expect(screen.getByText(/First answer/)).toBeInTheDocument()

    // A second question goes out meanwhile, and its answer is arriving.
    api.streamChat.mockImplementationOnce(({ onEvent }) => {
      onEvent({ kind: 'conversation', conversation_id: 'conv-1' }, '1-0')
      onEvent({ kind: 'run', run_id: 'run-2' }, '2-0')
      onEvent({ kind: 'text_delta', text: 'Second answer' }, '3-0')
      return new Promise<void>(() => {})
    })
    await user.type(screen.getByRole('textbox'), 'Two{Enter}')
    expect(await screen.findByText(/Second answer/)).toBeInTheDocument()

    await act(async () => release())
    expect(screen.getByText(/Second answer/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: t('agents.chat.stop') })).toBeInTheDocument()
  })

  it('an older answer finishing late does not clear a newer one, across conversations', async () => {
    api.activeRun.mockResolvedValue({ run_id: null, status: null })
    api.messages.mockResolvedValue([])
    const deferred = () => {
      let resolve: (v: unknown[]) => void = () => {}
      let started = false
      const fn = () => new Promise<unknown[]>((r) => {
        started = true
        resolve = r
      })
      return { fn, release: () => resolve([]), started: () => started }
    }
    const first = deferred()
    const second = deferred()
    api.streamChat.mockImplementationOnce(async ({ onEvent }) => {
      onEvent({ kind: 'conversation', conversation_id: 'conv-1' }, '1-0')
      onEvent({ kind: 'text_delta', text: 'Old answer' }, '2-0')
      onEvent({ kind: 'done', finish_reason: 'stop' }, '3-0')
    })
    const { user } = renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} />)
    api.messages.mockImplementationOnce(first.fn)
    await user.type(await screen.findByRole('textbox'), 'One{Enter}')
    await waitFor(() => expect(first.started()).toBe(true))

    // Another conversation, whose answer finishes while its own history is
    // still on the way too.
    await user.click(screen.getByRole('button', { name: t('agents.newConversation') }))
    api.streamChat.mockImplementationOnce(async ({ onEvent }) => {
      onEvent({ kind: 'conversation', conversation_id: 'conv-2' }, '1-0')
      onEvent({ kind: 'text_delta', text: 'New answer' }, '2-0')
      onEvent({ kind: 'done', finish_reason: 'stop' }, '3-0')
    })
    api.messages.mockImplementation(second.fn)
    await user.type(screen.getByRole('textbox'), 'Two{Enter}')
    expect(await screen.findByText(/New answer/)).toBeInTheDocument()
    await waitFor(() => expect(second.started()).toBe(true))

    await act(async () => first.release())
    expect(screen.getByText(/New answer/)).toBeInTheDocument()
  })

  it('tries the read receipt again after it failed', async () => {
    api.activeRun.mockResolvedValue({ run_id: null, status: null })
    api.messages.mockResolvedValue([
      { id: 'u1', role: 'user', content: 'Weekend spending?' },
      { id: 'a1', role: 'assistant', content: 'Mostly food.' },
    ])
    api.markRead.mockRejectedValueOnce(new Error('offline')).mockResolvedValue(undefined)
    renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} />)
    await waitFor(() => expect(api.markRead).toHaveBeenCalledTimes(1))
    // The tab comes back into view: the receipt goes again.
    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'))
    })
    await waitFor(() => expect(api.markRead).toHaveBeenCalledTimes(2))
    // Recorded now: the tab coming back again sends nothing more.
    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'))
    })
    expect(api.markRead).toHaveBeenCalledTimes(2)
  })

  it('says right away when Stop is refused, while the answer keeps coming', async () => {
    api.activeRun.mockResolvedValue({ run_id: 'run-5', status: 'running' })
    api.followRun.mockImplementation(({ onEvent }) => {
      onEvent({ kind: 'text_delta', text: 'Still going' })
      return new Promise<void>(() => {})
    })
    api.cancelRun.mockRejectedValueOnce(new Error('nope'))
    const { user } = renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} />)
    await screen.findByText(/Still going/)
    await user.click(screen.getByRole('button', { name: t('agents.chat.stop') }))
    expect(await screen.findByText(t('agents.chat.stopFailed'))).toBeInTheDocument()
    expect(screen.getByText(/Still going/)).toBeInTheDocument()
  })

  it('reads the answer on screen, up to that message, and the unread count clears', async () => {
    api.activeRun.mockResolvedValue({ run_id: null, status: null })
    api.messages.mockResolvedValue([
      { id: 'u1', role: 'user', content: 'Weekend spending?' },
      { id: 'a1', role: 'assistant', content: 'Mostly food.' },
    ])
    // The server's view: unread until the receipt for a1 arrives.
    let read = false
    api.unread.mockImplementation(async () =>
      read
        ? { count: 0, items: [] }
        : { count: 1, items: [{ conversation_id: 'conv-1', agent_id: 'agent-1', title: 'x', answered_at: new Date().toISOString() }] },
    )
    api.markRead.mockImplementation(async () => {
      read = true
    })
    renderWithProviders(
      <>
        <UnreadCount />
        <GlobalChatPanel open onOpenChange={() => {}} />
      </>,
    )
    expect(await screen.findByText('Mostly food.')).toBeInTheDocument()
    await waitFor(() => expect(api.markRead).toHaveBeenCalledWith('conv-1', 'a1'))
    await waitFor(() => expect(screen.getByTestId('unread')).toHaveTextContent('0'))
    expect(api.markRead).toHaveBeenCalledTimes(1)
  })

  it('stops listening when the panel closes, without stopping the agent', async () => {
    api.activeRun.mockResolvedValue({ run_id: 'run-2', status: 'running' })
    let signal: AbortSignal | undefined
    api.followRun.mockImplementation((opts) => {
      signal = opts.signal
      return new Promise<void>(() => {})
    })
    const { unmount } = renderWithProviders(<GlobalChatPanel open onOpenChange={() => {}} />)
    await waitFor(() => expect(api.followRun).toHaveBeenCalled())
    unmount()
    expect(signal?.aborted).toBe(true)
    expect(api.cancelRun).not.toHaveBeenCalled()
  })
})

describe('GlobalChatPanel pages the assistant opens (ADR 0073)', () => {
  const page = {
    kind: 'navigate', page: 'transactions', title: 'Transactions', url: '/transactions?uncategorized=1',
    filters: { uncategorized: '1' }, label: 'Uncategorized', open: true,
  }

  function Where() {
    const location = useLocation()
    return <p data-testid="where">{location.pathname + location.search}</p>
  }

  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
    localStorage.setItem(STORAGE_KEY, JSON.stringify({ agentId: 'agent-1', conversationByAgent: { 'agent-1': 'conv-1' } }))
    api.list.mockResolvedValue([agent])
    api.getDefault.mockResolvedValue(agent)
    api.conversations.mockResolvedValue([])
    api.messages.mockResolvedValue([])
    api.activeRun.mockResolvedValue({ run_id: null, status: null })
    api.followRun.mockResolvedValue(undefined)
    api.markRead.mockResolvedValue(undefined)
    api.unread.mockResolvedValue({ count: 0, items: [] })
  })

  function Host() {
    const [open, setOpen] = useState(true)
    return <><GlobalChatPanel open={open} onOpenChange={setOpen} /><Where /></>
  }

  it('opens the page asked for as the reply arrives, and the side panel steps aside', async () => {
    let emit: (ev: unknown) => void = () => {}
    api.streamChat.mockImplementation((opts: { onEvent: (ev: unknown) => void }) => {
      emit = opts.onEvent
      return new Promise<void>(() => {})
    })
    const { user } = renderWithProviders(<Host />, { route: '/' })
    await user.type(await screen.findByRole('textbox'), 'Take me to my uncategorized transactions{Enter}')
    act(() => emit({ kind: 'tool_call', tool_name: 'show_page', tool_args: {} }))
    act(() => emit({ kind: 'tool_result', tool_name: 'show_page', tool_result: { ok: true, data: page } }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(screen.getByTestId('where')).toHaveTextContent('/transactions?uncategorized=1')
  })

  it('shows, but does not open again, a page the reply opened before the chat was reopened', async () => {
    api.activeRun.mockResolvedValue({ run_id: 'run-1', status: 'running' })
    // Saved by then: the reply already opened it.
    api.messages.mockResolvedValue([
      { id: 'u1', role: 'user', content: 'Take me to my uncategorized transactions' },
      { id: 'a1', role: 'assistant', content: null, tool_calls: [{ id: 'c1', name: 'show_page', arguments: {} }] },
      { id: 't1', role: 'tool', content: '{}', tool_result: { tool_call_id: 'c1', name: 'show_page', data: page, ok: true } },
    ])
    let replayed = false
    api.followRun.mockImplementation(({ onEvent }) => {
      onEvent({ kind: 'tool_call', tool_name: 'show_page', tool_args: {} })
      onEvent({ kind: 'tool_result', tool_name: 'show_page', tool_result: { ok: true, data: page } })
      replayed = true
      return new Promise<void>(() => {})
    })
    renderWithProviders(<><GlobalChatPanel open onOpenChange={() => {}} /><Where /></>, { route: '/budgets' })
    // The replay ran (not only the saved history's card), and moved no one.
    await waitFor(() => expect(replayed).toBe(true))
    await act(async () => {})
    expect((await screen.findAllByTestId('navigate-card'))[0]).toHaveTextContent('Uncategorized')
    expect(screen.getByTestId('where')).toHaveTextContent('/budgets')
  })

  it('still opens a page a reply asks for after the chat was reopened', async () => {
    api.activeRun.mockResolvedValue({ run_id: 'run-1', status: 'running' })
    api.messages.mockResolvedValue([{ id: 'u1', role: 'user', content: 'Take me to my uncategorized transactions' }])
    let emit: (ev: unknown) => void = () => {}
    api.followRun.mockImplementation(({ onEvent }) => {
      emit = onEvent
      return new Promise<void>(() => {})
    })
    renderWithProviders(<><GlobalChatPanel open onOpenChange={() => {}} /><Where /></>, { route: '/budgets' })
    await waitFor(() => expect(api.followRun).toHaveBeenCalled())
    act(() => emit({ kind: 'tool_call', tool_name: 'show_page', tool_args: {} }))
    act(() => emit({ kind: 'tool_result', tool_name: 'show_page', tool_result: { ok: true, data: page } }))
    await waitFor(() => expect(screen.getByTestId('where')).toHaveTextContent('/transactions?uncategorized=1'))
  })
})

it('gives the focus to the given element when it closes, having no trigger of its own', async () => {
  api.list.mockResolvedValue([agent])
  api.getDefault.mockResolvedValue(agent)
  api.conversations.mockResolvedValue([])
  function Screen() {
    const back = useRef<HTMLButtonElement>(null)
    const [open, setOpen] = useState(true)
    return (
      <>
        <button ref={back}>Back here</button>
        <button onClick={() => setOpen(true)}>Another way in</button>
        <GlobalChatPanel open={open} onOpenChange={setOpen} returnFocusRef={back} />
      </>
    )
  }
  const { user } = renderWithProviders(<Screen />)
  await screen.findByRole('dialog')

  await user.keyboard('{Escape}')

  await waitFor(() => expect(screen.getByRole('button', { name: 'Back here' })).toHaveFocus())

  // Reopened some other way, the old button is not where the focus goes.
  await user.click(screen.getByRole('button', { name: 'Another way in' }))
  await screen.findByRole('dialog')
  await user.keyboard('{Escape}')
  await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
  await act(() => new Promise((done) => setTimeout(done, 10)))
  expect(screen.getByRole('button', { name: 'Back here' })).not.toHaveFocus()
})
