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

it('asks for an action with what it was given, and brings each its own answer', async () => {
  const { runs, tell, redraw } = await widget(`${PRE} const { run } = Securo
    function Ask() {
      const [said, set] = React.useState([])
      const add = (what) => set((before) => [...before, what])
      React.useEffect(() => {
        run('split', { amount: 5 }).then((answer) => add('first ' + answer.left))
        run('split').catch((error) => add('second ' + error.message))
        run('split', 'x'.repeat(70_000)).catch(() => {})
        run('split', 1n).catch((error) => add('never sent'))
      }, [])
      return h('p', null, said.join(', '))
    }
    start(() => h(Ask))`, null)
  await vi.waitFor(() => expect(runs()).toHaveLength(3))
  expect(runs()).toEqual([
    { run: 1, action: 'split', args: { amount: 5 } }, { run: 2, action: 'split', args: null },
    // Too long: as a whole it would end the widget. Securo's page says so instead.
    { run: 3, action: 'split', args: undefined },
  ])
  tell({ answer: 2, error: 'Not now.' })
  await redraw()
  tell({ answer: 1, result: { left: 3 } })
  // Twice, and one nobody asked for.
  tell({ answer: 1, result: { left: 4 } })
  tell({ answer: 9, result: null })
  await redraw()
  expect(screen.getByText('never sent, second Not now., first 3')).toBeInTheDocument()
})

it('leaves out what React hides', async () => {
  await widget(`${PRE} start(() => h('div', null, h(React.Activity, { mode: 'hidden' }, h('p', null, 'not now')), h('p', null, 'now')))`, null)
  await act(async () => { await new Promise((done) => { setTimeout(done, 50) }) })
  expect(screen.getByText('now')).toBeInTheDocument()
  expect(screen.queryByText('not now')).not.toBeInTheDocument()
})
