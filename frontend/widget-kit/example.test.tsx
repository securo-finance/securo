/** The example plugin's script, `examples/plugins/savings-time/widget.js`, drawn as Securo draws it. */
import { readFileSync } from 'node:fs'
import path from 'node:path'
import { fireEvent, screen } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { widget } from './testing'

const CODE = readFileSync(path.join(import.meta.dirname, '../../examples/plugins/savings-time/widget.js'), 'utf8')
// What savings_time.py hands it: backend/tests/test_custom_widgets.py checks that side.
const DATA = { goal: 10_000, monthly: 500, growth: 4, today: '2026-01-15' }

beforeEach(() => { vi.spyOn(console, 'warn') })

describe('the example widget', () => {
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
})
