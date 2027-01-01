/** React in the worker: what a script does with it, and what Securo gets to draw. */
import { act, screen } from '@testing-library/react'
import { beforeEach, expect, it, vi } from 'vitest'
import { widget } from './testing'

const PRE = 'const { React, start, ui } = Securo, h = React.createElement;'
beforeEach(() => { vi.spyOn(console, 'error').mockImplementation(() => {}) })

it("leaves an error to the script's own boundary", async () => {
  const { sent } = await widget(`${PRE}
    class Boundary extends React.Component { state = {}; static getDerivedStateFromError() { return { bad: true } } render() { return this.state.bad ? h('p', null, 'recovered') : this.props.children } }
    const Bad = () => { throw new Error('on purpose') }
    start(() => h(Boundary, null, h(Bad)))`, null)
  expect(screen.getByText('recovered')).toBeInTheDocument()
  expect(sent.some((m) => m.failed)).toBe(false)
})

it('says that it failed, also for an error without words', async () => {
  const { sent } = await widget(`${PRE} start(() => { throw new Error() })`, null)
  expect(sent.map((m) => m.failed).filter(Boolean)).toEqual(['Error'])
})

it("fails, not freezes, on something that can't be sent", async () => {
  const { sent } = await widget(`${PRE} const round = {}; round.round = round; start(() => h(ui.Select, { value: 'a', options: [round] }))`, null)
  expect(sent.at(-1)?.failed).toMatch(/circular/i)
})

it('leaves out what React hides', async () => {
  await widget(`${PRE} start(() => h('div', null, h(React.Activity, { mode: 'hidden' }, h('p', null, 'not now')), h('p', null, 'now')))`, null)
  await act(async () => { await new Promise((done) => { setTimeout(done, 50) }) })
  expect(screen.getByText('now')).toBeInTheDocument()
  expect(screen.queryByText('not now')).not.toBeInTheDocument()
})
