/** The scripts of the example plugins in `examples/plugins/`, drawn as Securo draws them. */
import { readFileSync } from 'node:fs'
import path from 'node:path'
import { act, fireEvent, screen } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { widget } from './testing'

const script = (plugin: string) => readFileSync(path.join(import.meta.dirname, `../../examples/plugins/${plugin}/widget.js`), 'utf8')
const CODE = script('savings-time')
// What savings_time.py hands it: backend/tests/test_custom_widgets.py checks that side.
const DATA = { goal: 10_000, have: 0, monthly: 500, growth: 4, version: null, today: '2026-01-15' }

beforeEach(() => { vi.spyOn(console, 'warn') })

describe('savings-time', () => {
  it('says the same as its plain version, and changes as someone types and slides', async () => {
    const { redraw, sent } = await widget(CODE, DATA)
    const answer = () => screen.getByRole('status').textContent
    expect(answer()).toContain('1 year and 8 months')
    expect(answer()).toContain('In September 2027: $10,000.00 saved')

    fireEvent.change(screen.getByLabelText('I want to have'), { target: { value: '20,000' } })
    await redraw()
    expect(answer()).toContain('3 years and 2 months')
    fireEvent.change(screen.getByRole('slider', { name: 'I save each month' }), { target: { value: '20' } })
    await redraw()
    expect(answer()).toContain('1 year and 8 months')
    expect(screen.getByRole('slider')).toHaveAttribute('aria-valuetext', '$1,000.00')

    fireEvent.click(screen.getByRole('button', { name: 'Start again' }))
    await redraw()
    expect(screen.getByLabelText('I want to have')).toHaveValue('10000')
    expect(screen.getByRole('button', { name: 'Start again' })).toBeDisabled()
    expect(sent.some((m) => m.failed)).toBe(false)
    expect(console.warn).not.toHaveBeenCalled()
  })

  it("reads and writes numbers the reader's way", async () => {
    const { redraw } = await widget(CODE, DATA, { lang: 'pt-BR', locale: 'pt-BR', dateLocale: 'pt-BR', currency: 'BRL' })
    const goal = screen.getByLabelText('Quero ter')
    fireEvent.change(goal, { target: { value: '1.234,56' } })
    await redraw()
    expect(goal).not.toHaveAttribute('aria-invalid', 'true')
    expect(screen.getByRole('status').textContent).toMatch(/R\$\s1\.\d{3},\d\d/)
    fireEvent.change(goal, { target: { value: '' } })
    await redraw()
    expect(screen.getByRole('status')).toHaveTextContent('Digite quanto você quer ter.')
  })

  it('keeps what was typed when Securo hands it new data', async () => {
    const { redraw, tell } = await widget(CODE, DATA)
    fireEvent.change(screen.getByLabelText('I already have'), { target: { value: '10000' } })
    await redraw()
    tell({ data: { value: { ...DATA, goal: 9_000 } } })
    await redraw()
    expect(screen.getByLabelText('I already have')).toHaveValue('10000')
    expect(screen.getByLabelText('I want to have')).toHaveValue('9000')
    expect(screen.getByRole('status')).toHaveTextContent('You are already there.')
  })

  describe('saving', () => {
    const save = () => screen.getByRole('button', { name: /^(Save for everyone|Saving…)$/ })

    it('saves the plan once, from the version it was drawn with, and then starts from it', async () => {
      const { redraw, runs, tell } = await widget(CODE, { ...DATA, version: 'v1' })
      expect(save()).toBeDisabled()
      fireEvent.change(screen.getByLabelText('I want to have'), { target: { value: '20,000' } })
      await redraw()
      // A double click: the button is off before the second one arrives.
      fireEvent.click(save())
      fireEvent.click(save())
      await redraw()
      expect(runs()).toEqual([{ run: 1, action: 'save', args: { version: 'v1', plan: { goal: 20_000, have: 0, monthly: 500, growth: 4 } } }])
      expect(save()).toHaveTextContent('Saving…')
      expect(save()).toBeDisabled()
      // Securo hands it the saved plan before the answer: its own save, which nobody else made.
      tell({ data: { value: { ...DATA, goal: 20_000, version: 'v2' } } })
      await redraw()
      expect(screen.queryByText(/Someone saved a new plan/)).not.toBeInTheDocument()
      tell({ answer: 1, result: { saved: true } })
      await redraw()
      expect(screen.getByText('Saved. Everyone in this workspace now starts from this plan.')).toBeInTheDocument()
      expect(screen.getByLabelText('I want to have')).toHaveValue('20000')
      expect(save()).toBeDisabled()
      expect(screen.getByRole('button', { name: 'Start again' })).toBeDisabled()
    })

    it('keeps what was typed, and says why, when nothing was saved', async () => {
      const { redraw, runs, tell } = await widget(CODE, DATA)
      fireEvent.change(screen.getByLabelText('I already have'), { target: { value: '2,500' } })
      await redraw()
      fireEvent.click(save())
      await redraw()
      tell({ data: { value: { ...DATA, goal: 12_000, version: 'v9' } } })
      tell({ answer: 1, error: 'Someone saved this in the meantime, so nothing was saved.' })
      await redraw()
      expect(screen.getByText('Someone saved this in the meantime, so nothing was saved.')).toHaveClass('text-destructive')
      expect(screen.getByLabelText('I already have')).toHaveValue('2,500')
      expect(screen.getByLabelText('I want to have')).toHaveValue('12000')
      // Never over a plan the person hasn't seen: starting again shows it, and a change saves from it.
      expect(save()).toBeDisabled()
      fireEvent.click(screen.getByRole('button', { name: 'Start again' }))
      await redraw()
      expect(screen.getByLabelText('I already have')).toHaveValue('')
      fireEvent.change(screen.getByLabelText('I already have'), { target: { value: '2,500' } })
      await redraw()
      fireEvent.click(save())
      await redraw()
      expect(runs().at(-1)).toMatchObject({ run: 2, args: { version: 'v9', plan: { goal: 12_000, have: 2_500 } } })
    })

    it('never saves what was typed over a plan someone saved meanwhile', async () => {
      const { redraw, runs, tell } = await widget(CODE, { ...DATA, version: 'v1' })
      fireEvent.change(screen.getByLabelText('I want to have'), { target: { value: '20,000' } })
      await redraw()
      // Saved in another tab, or by someone else: Securo hands the widget that plan while the person types.
      tell({ data: { value: { ...DATA, goal: 30_000, version: 'v2' } } })
      await redraw()
      expect(screen.getByLabelText('I want to have')).toHaveValue('20,000')
      expect(save()).toBeDisabled()
      expect(screen.getByText('Someone saved a new plan while you were changing this one. Start again to see it.')).toHaveClass('text-destructive')
      fireEvent.click(screen.getByRole('button', { name: 'Start again' }))
      await redraw()
      expect(screen.getByLabelText('I want to have')).toHaveValue('30000')
      fireEvent.change(screen.getByLabelText('I want to have'), { target: { value: '25,000' } })
      await redraw()
      fireEvent.click(save())
      await redraw()
      expect(runs()).toEqual([{ run: 1, action: 'save', args: { version: 'v2', plan: expect.objectContaining({ goal: 25_000 }) } }])
    })

    it('turns the fields off while a save is under way, so nothing typed goes unsaved', async () => {
      const { redraw, tell } = await widget(CODE, { ...DATA, version: 'v1' })
      fireEvent.change(screen.getByLabelText('I want to have'), { target: { value: '20,000' } })
      await redraw()
      fireEvent.click(save())
      await redraw()
      for (const field of [screen.getByLabelText('I want to have'), screen.getByLabelText('I already have'), screen.getByRole('slider')]) {
        expect(field).toBeDisabled()
      }
      tell({ data: { value: { ...DATA, goal: 20_000, version: 'v2' } } })
      tell({ answer: 1, result: { saved: true } })
      await redraw()
      expect(screen.getByLabelText('I want to have')).toBeEnabled()
      expect(screen.getByLabelText('I want to have')).toHaveValue('20000')
    })

    it.each([[null, 'v1'], ['v1', 'v2']])('keeps what was saved on the screen until the plan just saved comes (from %s)', async (before, after) => {
      const { redraw, runs, tell } = await widget(CODE, { ...DATA, version: before })
      fireEvent.change(screen.getByLabelText('I want to have'), { target: { value: '20,000' } })
      await redraw()
      fireEvent.click(save())
      await redraw()
      expect(runs()).toEqual([expect.objectContaining({ args: expect.objectContaining({ version: before }) })])
      // The views were slow: the answer comes first, and "Saved" sits beside what was saved, not the plan before it.
      tell({ answer: 1, result: { saved: true } })
      await redraw()
      expect(screen.getByText('Saved. Everyone in this workspace now starts from this plan.')).toBeInTheDocument()
      expect(screen.getByLabelText('I want to have')).toHaveValue('20,000')
      expect(screen.getByLabelText('I want to have')).toBeDisabled()
      // A second save waits too: it would go from the version before this one.
      expect(save()).toBeDisabled()
      tell({ data: { value: { ...DATA, goal: 20_000, version: after } } })
      await redraw()
      expect(screen.getByLabelText('I want to have')).toBeEnabled()
      expect(screen.getByLabelText('I want to have')).toHaveValue('20000')
      expect(screen.getByRole('button', { name: 'Start again' })).toBeDisabled()
    })

    it('lets the person start again while the plan just saved is on its way, and keeps what they type next', async () => {
      const { redraw, tell } = await widget(CODE, { ...DATA, version: 'v1' })
      fireEvent.change(screen.getByLabelText('I want to have'), { target: { value: '20,000' } })
      await redraw()
      fireEvent.click(save())
      await redraw()
      tell({ answer: 1, result: { saved: true } })
      await redraw()
      fireEvent.click(screen.getByRole('button', { name: 'Start again' }))
      await redraw()
      expect(screen.getByLabelText('I already have')).toBeEnabled()
      fireEvent.change(screen.getByLabelText('I already have'), { target: { value: '5,000' } })
      await redraw()
      tell({ data: { value: { ...DATA, goal: 20_000, version: 'v2' } } })
      await redraw()
      expect(screen.getByLabelText('I already have')).toHaveValue('5,000')
    })

    it('says who may save to those who may not', async () => {
      const { redraw, runs } = await widget(CODE, DATA, { canSave: false })
      expect(screen.getByText('Only people who can edit this workspace can save a plan.')).toBeInTheDocument()
      fireEvent.change(screen.getByLabelText('I want to have'), { target: { value: '20,000' } })
      await redraw()
      expect(save()).toBeDisabled()
      // A turned off button isn't heard of at all.
      fireEvent.click(save())
      await act(async () => {})
      expect(runs()).toEqual([])
    })
  })
})

describe('price-check', () => {
  // What price_check.py hands it and answers: backend/tests/test_plugin_actions.py checks that side.
  const DATA = { accounts: [{ id: 'a', name: 'Everyday', currency: 'EUR' }, { id: 'b', name: 'Savings', currency: 'USD' }] }
  const status = () => screen.getByRole('status').textContent
  const button = () => screen.getByRole('button')
  /** Hands the script an answer it should let go: it draws nothing new for it. */
  async function ignored(sent: unknown[], tell: (data: unknown) => void, answer: object) {
    const before = sent.length
    tell(answer)
    await act(async () => { await new Promise((done) => { setTimeout(done, 100) }) })
    expect(sent).toHaveLength(before)
  }

  it('asks the server at a click or Enter, once, and says what comes back', async () => {
    const { redraw, runs, tell } = await widget(script('price-check'), DATA)
    fireEvent.click(button())
    await redraw()
    expect(status()).toBe('Type a price first.')
    expect(runs()).toEqual([])

    fireEvent.change(screen.getByLabelText('It costs'), { target: { value: '1,250.50' } })
    await redraw()
    // A double click: the script has turned its button off before it hears of the second one, which this drawing hasn't.
    fireEvent.click(button())
    fireEvent.click(button())
    await redraw()
    expect(runs()).toEqual([{ run: 1, action: 'check', args: { account: 'a', price: 1250.5 } }])
    expect(button()).toHaveAttribute('disabled')
    tell({ answer: 1, result: { account: 'Everyday', currency: 'EUR', price: '1250.50', left: '-50.50' } })
    await redraw()
    expect(status()).toBe('For €1,250.50 you are €50.50 short in Everyday.')
    expect(button()).toBeEnabled()

    fireEvent.keyDown(screen.getByLabelText('It costs'), { key: 'Enter' })
    await redraw()
    expect(runs()).toHaveLength(2)
  })

  it('keeps what was typed when it fails', async () => {
    const { redraw, tell } = await widget(script('price-check'), DATA, { lang: 'pt-BR', locale: 'pt-BR' })
    fireEvent.change(screen.getByLabelText('Custa'), { target: { value: '9,90' } })
    await redraw()
    fireEvent.click(button())
    await redraw()
    tell({ answer: 1, error: 'Essa conta não existe mais. Escolha outra.' })
    await redraw()
    expect(status()).toBe('Essa conta não existe mais. Escolha outra.')
    expect(screen.getByLabelText('Custa')).toHaveValue('9,90')
  })

  it('asks again when another account is picked, and shows only that answer', async () => {
    const { redraw, runs, tell, sent } = await widget(script('price-check'), DATA)
    fireEvent.change(screen.getByLabelText('It costs'), { target: { value: '10' } })
    await redraw()
    fireEvent.click(button())
    await redraw()
    const list = screen.getByRole('combobox')
    act(() => list.focus())
    fireEvent.keyDown(list, { key: 'Enter' })
    fireEvent.keyDown(await screen.findByRole('option', { name: 'Savings' }), { key: 'Enter' })
    await redraw()
    expect(runs().map(({ args }) => args.account)).toEqual(['a', 'b'])
    // The later answer first: the earlier one, when it comes, must not replace it.
    tell({ answer: 2, result: { account: 'Savings', currency: 'USD', price: '10', left: '90' } })
    await redraw()
    await ignored(sent, tell, { answer: 1, result: { account: 'Everyday', currency: 'EUR', price: '10', left: '5' } })
    expect(status()).toBe('After $10.00 you have $90.00 left in Savings.')
  })

  it('lets an answer still on its way replace no later complaint', async () => {
    const { redraw, tell, sent } = await widget(script('price-check'), DATA)
    fireEvent.change(screen.getByLabelText('It costs'), { target: { value: '10' } })
    await redraw()
    fireEvent.click(button())
    await redraw()
    // While that one is on its way: no price that can be read, and another account.
    fireEvent.change(screen.getByLabelText('It costs'), { target: { value: '-' } })
    await redraw()
    const list = screen.getByRole('combobox')
    act(() => list.focus())
    fireEvent.keyDown(list, { key: 'Enter' })
    fireEvent.keyDown(await screen.findByRole('option', { name: 'Savings' }), { key: 'Enter' })
    await redraw()
    expect(status()).toBe('Type a price first.')
    await ignored(sent, tell, { answer: 1, result: { account: 'Everyday', currency: 'EUR', price: '10', left: '5' } })
    expect(status()).toBe('Type a price first.')
    expect(button()).toBeEnabled()
  })
})
