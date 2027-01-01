/** Runs a widget's script against the real library and draws it with the real drawing code, without the walls between them. */
import { act, render } from '@testing-library/react'
import { vi } from 'vitest'
import { Drawing, script } from './draw'

export const READER = {
  lang: 'en', dir: 'ltr', locale: 'en-US', dateLocale: 'en-US', guessed: false, currency: 'USD', dark: false, colors: { primary: '#6366F1' },
  canSave: true,
}

/** The library as the worker has it, with the messages between the two sides taken by hand. They go out as text. */
export async function library() {
  type Listener = (e: { data: unknown }) => void
  const heard: Listener[] = []
  const sent: { tree?: unknown[]; ack?: number; failed?: string; run?: number; action?: string; args?: string }[] = []
  const takeListeners = () => vi.stubGlobal('addEventListener', (on: string, f: Listener) => { if (on === 'message') heard.push(f) })
  vi.stubGlobal('postMessage', (m: unknown) => { sent.push(JSON.parse(JSON.stringify(m))) })
  takeListeners()
  vi.resetModules()
  await import('./securo-ui')
  vi.unstubAllGlobals()
  return {
    Securo: (globalThis as unknown as { Securo: Record<string, unknown> }).Securo,
    sent,
    tell: (data: unknown) => heard.forEach((f) => f({ data })),
    /** Runs what calls `start`, which listens for the data. */
    listen: (run: () => void) => {
      takeListeners()
      run()
      vi.unstubAllGlobals()
    },
  }
}

export async function widget(code: string, data: unknown, reader: Partial<typeof READER> = {}) {
  const { Securo, sent, tell, listen } = await library()
  listen(() => { new Function('Securo', code)(Securo) })
  const tree = () => sent.filter((m) => m.tree).at(-1)?.tree ?? []
  script.locale = reader.locale ?? READER.locale
  let drawn = 0
  /** Until the script has answered with something newer than what is drawn. */
  const settle = async () => {
    await vi.waitFor(() => { if (sent.length === drawn) throw new Error('The script said nothing') })
    drawn = sent.length
  }
  tell({ data: { value: data }, reader: { ...READER, ...reader } })
  await settle()
  const screen = render(<Drawing tree={tree()} />)
  const redraw = async () => {
    // Not inside `act`: the script draws with the same React, whose work `act` would hold back.
    await settle()
    script.heard = sent.filter((m) => m.ack !== undefined).at(-1)?.ack ?? 0
    act(() => screen.rerender(<Drawing tree={[...tree()]} />))
  }
  script.tell = (event) => tell(event)
  /** The actions the script has asked for. */
  const runs = () => sent.filter((m) => m.run !== undefined).map(({ run, action, args }) => ({ run, action, args: args && JSON.parse(args) }))
  return { ...screen, sent, tell, redraw, runs }
}
