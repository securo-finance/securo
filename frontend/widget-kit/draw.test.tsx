import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterAll, afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { Drawing, fitSuffixes, script } from './draw'

/** jsdom has no fonts that load. */
const fonts = vi.hoisted(() => {
  const target = new EventTarget()
  Object.defineProperty(document, 'fonts', { value: target })
  return target
})

let next = 0
const node = (c: unknown, p: unknown = {}, ...k: unknown[]) => ({ i: ++next, c, p, k })
const URL_ = 'https://leak.example/x'
const told = vi.fn()

beforeEach(() => {
  vi.spyOn(console, 'warn').mockImplementation(() => {})
  script.tell = told.mockReset()
  script.heard = 0
})
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals() })
// A tenth of a second after a press or a key, `reader.ts` asks where the reader is, and by then the page must still be there.
afterAll(() => new Promise((done) => { setTimeout(done, 150) }))

describe('what a script may draw', () => {
  // These two first, since only so many things are named.
  it("names what it left out for the plugin's author", () => {
    render(<Drawing tree={[node('table'), node('p', { onClick: { fn: 1 } })]} />)
    expect(vi.mocked(console.warn).mock.calls.flat()).toEqual(['Widget: Securo has no <table>, so it is left out', 'Widget: Securo has no "onClick" on <p>, so it is left out'])
  })

  it("leaves out Securo's own effects, which are for one place on a page", () => {
    render(<Drawing tree={[node('div', { className: 'securo-aurora p-2 securo-aurora-1', 'aria-label': 'box' }, 'x')]} />)
    expect(screen.getByLabelText('box').className.trim().split(/\s+/)).toEqual(['p-2'])
    expect(vi.mocked(console.warn).mock.calls.flat()).toContain('Widget: Securo has no class "securo-aurora", so it is left out')
  })

  it('draws an English text in order for someone who reads from right to left', () => {
    document.documentElement.dir = 'rtl'
    const { container } = render(<Drawing tree={[
      node('p', {}, '1 year', ' and 7 months'), node('p', {}, 'All ', node('strong', {}, '7'), ' months'), node('p'),
      node('Select', { value: 'a', options: [{ value: 'a', label: '7 months (all)' }] }), node('Select', { value: '', placeholder: '1 or more', options: [] }),
      // Left as they are: a text in the reader's own writing, whatever it starts with, one without letters, and one whose author chose.
      node('p', {}, 'Netflix חיוב חודשי'), node('p', {}, 'USD ', 'نتفليكس'), node('p', {}, '1,234.50'), node('p', { dir: 'rtl' }, '1 year'),
    ]} />)
    document.documentElement.dir = ''
    // A text beside other parts is one line with them, and stays so.
    expect([...container.querySelectorAll('bdi')].map((el) => el.textContent)).toEqual(['1 year and 7 months', '7 months (all)', '1 or more'])
  })

  it('leaves out every element, attribute and style that is not on the list', () => {
    const { container } = render(<Drawing tree={[
      ...['script', 'link', 'img', 'iframe', 'a', 'style', 'object', 'video', 'svg', 'form', 'constructor', '__proto__', 'Dialog'].map((c) => node(c, { src: URL_, href: URL_ }, 'no')),
      node('div', { dangerouslySetInnerHTML: { __html: `<img src="${URL_}">` }, onMouseEnter: { fn: 1 }, onclick: 'x()', src: URL_, href: URL_, key: 'x', ref: 'x', children: 'no', tabIndex: 0 }, 'yes'),
      node('Button', { asChild: true, formAction: URL_, type: 'submit', onClick: 'x()' }, 'b'),
      node('Input', { type: 'password', name: 'password', autoComplete: 'current-password', autoFocus: true, value: 'v' }),
    ]} />)
    expect(container.textContent).toBe('yesb')
    expect(container.innerHTML).not.toContain('leak.example')
    expect([...container.querySelectorAll('*')].map((el) => el.localName)).toEqual(['div', 'button', 'input'])
    expect(container.querySelector('div')!.getAttributeNames()).toEqual([])
    expect(screen.getByRole('button')).toHaveAttribute('type', 'button')
    const input = container.querySelector('input')!
    expect([input.type, input.name, input.autocomplete, document.activeElement === input]).toEqual(['text', '', 'off', false])
  })

  it.each([
    `url(${URL_})`, `URL(${URL_})`, 'u\\72l(x)', 'url/**/(x)', `image-set("${URL_}" 1x)`, `linear-gradient(red, url(x))`, 'cross-fade(url(x), red)',
    'red; background: url(x)', 'env(x)', 'attr(x)', 'url (x)', 'a-'.repeat(200), { toString: 'x' }, ['url(x)'],
  ])('refuses the style %s', (value) => {
    const { container } = render(<Drawing tree={[node('div', { style: { background: value, position: 'fixed', '--x': 'url(x)' } })]} />)
    expect(container.querySelector('div')!.getAttribute('style') ?? '').toBe('')
  })

  it('takes the styles and colors on the list', () => {
    const { container } = render(<Drawing tree={[node('div', { style: { width: '40%', background: 'linear-gradient(to right, var(--primary), #fff)' } })]} />)
    expect(container.querySelector('div')!.style.width).toBe('40%')
  })

  it('survives values no part expects', () => {
    const odd = { toString: 'x', valueOf: 1 }
    render(<Drawing tree={[
      node('Input', { value: odd, className: 5, maxLength: odd, id: odd }), node('AmountField', { value: 5, suffix: odd }), node('Slider', { value: odd, min: odd, style: { accentColor: odd } }),
      node('Select', { value: odd, options: [{ value: odd, label: 'X' }, null, { value: '', label: 'E' }, { value: 'a', label: 'A' }] }), node('Select', { options: odd }),
      node('Button', { variant: odd, size: 'none', onClick: odd }, 'b'), node('div', { style: 'color: red', className: odd, role: odd }, 'd'), node('Label', { htmlFor: odd }),
      { i: 1, c: 'Input' }, { i: 2, c: 'p', p: 7 }, { i: 3, c: odd, p: {} }, { i: odd, c: 'p', p: {} }, odd, null, node('p', {}, 'after'),
    ]} />)
    expect(screen.getByText('after')).toBeInTheDocument()
  })

  describe('how much', () => {
    const inside = (depth: number, p: object, ...k: unknown[]): unknown[] => (depth ? [node('div', p, ...inside(depth - 1, p, ...k))] : k)
    const many = (n: number, make: (at: number) => unknown) => Array.from({ length: n }, (_, at) => make(at))
    const box = (className: string, ...k: unknown[]) => node('div', { className }, ...k)
    const list = (options: number) => node('Select', { options: many(options, (v) => ({ value: `${v}`, label: 'A' })) })
    const option = (value: string) => ({ value, label: 'x'.repeat(5000) })
    const amount = () => node('AmountField', { value: '1', suffix: 'USD' })
    const grid = { className: 'grid grid-cols-2' }
    const byTurns = (depth: number, ...k: unknown[]): unknown[] => (depth ? [box('flex flex-col', box('grid grid-cols-2 h-full', ...byTurns(depth - 1, ...k)))] : k)

    it.each<[string, unknown[]]>([
      ['texts', many(5001, () => 'x')], ['lists', many(385, () => list(1))], ['options, which a closed list has ready too', many(10, () => list(500))],
      ['amount fields', many(1667, amount)], ['levels', inside(21, {})],
    ])('refuses too many %s', (_, tree) => {
      vi.spyOn(console, 'error').mockImplementation(() => {})
      expect(() => render(<Drawing tree={tree} />)).toThrow('The widget draws too much')
    })

    // What Safari's engine lays out again and again: with twelve grids, the page around the widget never came back.
    it.each<[string, unknown[]]>([
      ['grids', inside(12, grid, 'x')], ['grids from a width on', inside(12, { className: 'gap-2 sm:grid sm:grid-cols-2' }, 'x')],
      ['grids that only the cut of a long class makes', inside(12, { className: `grid-cols-2 ${'x'.repeat(983)} gridx` }, 'x')],
      ['grids without columns', inside(16, { className: 'grid gap-2' }, 'x')], ['grids with texts on one line', inside(9, { className: 'grid items-baseline' }, 'x')],
      ['columns and tall grids by turns', byTurns(3, ...many(400, () => 'x'))],
      ['full heights', inside(16, { className: 'flex flex-col h-full' }, 'x')], ['least heights', inside(16, { className: 'min-h-full' }, 'x')],
      ['heights as a style', inside(16, { style: { height: 'calc(100% - 4px)' } }, 'x')], ['heights behind a variable', inside(16, { style: { height: 'var(--h)' } }, 'x')],
      ['texts in grids', inside(3, grid, ...many(2, () => 'x'.repeat(5000)))], ['amount fields in grids', inside(4, grid, ...many(10, amount))], ['texts by themselves', many(21, () => 'x'.repeat(5000))],
      ['labels that closed lists show', many(21, () => node('Select', { value: 'a', options: [option('a')] }))],
      ['labels of a number', many(21, () => node('Select', { value: 1, options: [option('1')] }))],
      ['labels after one that is left out', many(21, () => node('Select', { value: 'a', options: [{ value: 'a', label: 5 }, option('a')] }))],
      ['labels for one value', [node('Select', { value: 'a', options: many(21, () => option('a')) })]],
      ['values beside options that mean nothing', many(101, () => node('Input', { value: 'x'.repeat(1000), options: [] }))],
      ['values and placeholders', many(60, () => node('Input', { value: 'x'.repeat(1000), placeholder: 'x'.repeat(1000) }))],
      ['amount fields that are grids themselves', inside(3, grid, ...many(20, () => node('AmountField', { ...grid, value: '1', suffix: 'USD' })))],
    ])('refuses too many %s inside one another', (_, tree) => {
      vi.spyOn(console, 'error').mockImplementation(() => {})
      expect(() => render(<Drawing tree={tree} />)).toThrow('inside one another')
    })

    const tile = () => box('grid gap-1 h-full rounded-lg border p-3', node('p', { className: 'text-xs' }, 'Groceries'), node('p', {}, '$1,234.50'))
    it.each<[string, () => unknown]>([
      ['nine cards of sixteen tiles, all as tall as their row', () =>
        box('flex flex-col gap-4', box('grid gap-4 sm:grid-cols-3', ...many(9, () => box('flex flex-col h-full p-4', node('h3', {}, 'Food'), box('grid grid-cols-4 gap-2', ...many(16, tile))))))],
      ['a form of sixty amounts in four grids', () =>
        box('grid gap-6', ...many(6, () => box('grid gap-4', box('grid gap-4 md:grid-cols-2', ...many(10, () => box('grid gap-1.5', node('Label', {}, 'Rent'), amount()))))))],
      ['a budget of thirty rows with twelve amounts each', () =>
        box('flex flex-col h-full p-4', ...many(30, () => box('grid grid-cols-6 gap-1', node('span', {}, 'Rent'), ...many(12, amount))))],
      ['three hundred rows of six figures', () => box('divide-y', ...many(300, () => box('grid grid-cols-6 gap-2', ...many(6, () => node('span', {}, '$1,234.50')))))],
      ['a chart of 365 bars', () => box('flex items-end h-40', ...many(365, (n) => box('flex flex-1 flex-col justify-end h-full', node('div', { style: { height: `${n % 100}%` } }))))],
      ['a text that is cut, by what is left of it', () => 'x'.repeat(120_000)],
      ['a list that is cut, by what is left of it', () => [list(2000), ...many(4400, () => 'x')]],
      ['any number of rows and boxes inside one another', () => many(200, () => inside(18, { className: 'flex items-center w-full' }, 'x')).flat()],
    ])('has room for %s', (_, tree) => {
      expect(() => render(<Drawing tree={[tree()].flat()} />)).not.toThrow()
    })
  })
})

describe('fields', () => {
  const field = (value: string, more = {}) => ({ i: 900, c: 'AmountField', p: { value, onChange: { fn: 1 }, 'aria-label': 'Goal', ...more }, k: [] })
  // Nor does it lay anything out.
  beforeEach(() => { vi.spyOn(HTMLElement.prototype, 'offsetWidth', 'get').mockReturnValue(30) })

  it("shows each key at once, and the script's value only once it has answered that key", () => {
    const { rerender } = render(<Drawing tree={[field('1')]} />)
    const input = screen.getByRole<HTMLInputElement>('textbox')
    fireEvent.change(input, { target: { value: '12' } })
    const { seq } = told.mock.lastCall![0]
    expect(told).toHaveBeenLastCalledWith({ i: 900, on: 'onChange', v: '12', seq })
    rerender(<Drawing tree={[field('1')]} />)
    expect(input).toHaveValue('12')
    script.heard = seq
    rerender(<Drawing tree={[field('1,2')]} />)
    expect(input).toHaveValue('1,2')
  })

  it('leaves a field alone while an input method is composing', () => {
    const { rerender } = render(<Drawing tree={[field('')]} />)
    const input = screen.getByRole('textbox')
    fireEvent.compositionStart(input)
    fireEvent.change(input, { target: { value: 'に' } })
    script.heard = told.mock.lastCall![0].seq
    rerender(<Drawing tree={[field('')]} />)
    expect(input).toHaveValue('に')
    fireEvent.compositionEnd(input)
    expect(input).toHaveValue('')
  })

  it("marks an amount that can't be read in the reader's format, unless the script decides", () => {
    script.locale = 'pt-BR'
    const { rerender } = render(<Drawing tree={[field('1.234,5')]} />)
    expect(screen.getByRole('textbox')).not.toHaveAttribute('aria-invalid')
    rerender(<Drawing tree={[field('1,2,3')]} />)
    expect(screen.getByRole('textbox')).toHaveAttribute('aria-invalid', 'true')
    rerender(<Drawing tree={[field('1,2,3', { 'aria-invalid': false })]} />)
    expect(screen.getByRole('textbox')).toHaveAttribute('aria-invalid', 'false')
    script.locale = 'en-US'
  })

  it('fits all suffixes in one go, or a browser would lay out everything again for each of them', async () => {
    const inputs = () => [...document.querySelectorAll('input')]
    /** Each time one is measured: how many have room for their suffix. Every number here needs its whole field. */
    const ready: number[] = []
    vi.spyOn(Element.prototype, 'scrollWidth', 'get').mockImplementation(() => ready.push(inputs().filter((input) => input.style.paddingInlineEnd).length))
    render(<Drawing tree={[901, 902, 903].map((i) => ({ ...field('5', { suffix: 'USD' }), i }))} />)
    await waitFor(() => expect(ready).toEqual([3, 3, 3]))
    expect(inputs().map((input) => input.style.paddingInlineEnd)).toEqual(['', '', ''])
    // The page gives the frame another height with almost every drawing. Only another width changes a field.
    ready.length = 0
    fireEvent(window, new Event('resize'))
    expect(ready).toEqual([])
    vi.stubGlobal('innerWidth', 500)
    fireEvent(window, new Event('resize'))
    expect(ready).toEqual([3, 3, 3])
  })

  it('fits a suffix again once its font has come, and one that was hidden once it is seen', async () => {
    const wide = vi.spyOn(HTMLElement.prototype, 'offsetWidth', 'get').mockReturnValue(30)
    const { rerender } = render(<Drawing tree={[field('5', { suffix: 'USD' })]} />)
    const input = screen.getByRole('textbox')
    await waitFor(() => expect(input.style.paddingInlineEnd).toBe('48px'))
    wide.mockReturnValue(34)
    fonts.dispatchEvent(new Event('loadingdone'))
    expect(input.style.paddingInlineEnd).toBe('52px')
    // While the page hides the widget, nothing in it has a width.
    wide.mockReturnValue(0)
    rerender(<Drawing tree={[field('5', { suffix: 'per month' })]} />)
    await act(async () => {})
    expect(input.style.paddingInlineEnd).toBe('52px')
    wide.mockReturnValue(70)
    fitSuffixes()
    expect(input.style.paddingInlineEnd).toBe('88px')
  })

  it('keeps no room for a suffix that is gone', async () => {
    const { rerender } = render(<Drawing tree={[field('5', { suffix: 'USD' })]} />)
    const input = screen.getByRole('textbox')
    await waitFor(() => expect(input.style.paddingInlineEnd).toBe('48px'))
    rerender(<Drawing tree={[field('5')]} />)
    expect(screen.getByRole('textbox')).toBe(input)
    await waitFor(() => expect(input.style.paddingInlineEnd).toBe(''))
  })

  it.each(['while it is open', 'while it still waits for room'])('closes a list that is switched off %s, for good', async (when) => {
    const list = (disabled: boolean) => ({ i: 903, c: 'Select', p: { value: 'a', disabled, options: [{ value: 'a', label: 'One' }, { value: 'b', label: 'Two' }] }, k: [] })
    const shown = () => document.querySelector('[role=listbox]')
    const waits = when !== 'while it is open'
    // A frame too low for the list: the page is asked for room first.
    if (waits) vi.stubGlobal('innerHeight', 50)
    const { rerender } = render(<Drawing tree={[list(false)]} />)
    fireEvent.keyDown(screen.getByRole('combobox'), { key: 'Enter' })
    if (waits) expect(shown()).toBeNull()
    else expect(shown()).not.toBeNull()
    rerender(<Drawing tree={[list(true)]} />)
    // The page has made room.
    if (waits) vi.stubGlobal('innerHeight', 900)
    await act(() => new Promise((done) => { setTimeout(done, 300) }))
    expect(shown()).toBeNull()
    rerender(<Drawing tree={[list(false)]} />)
    expect(shown()).toBeNull()
    // It still works.
    vi.unstubAllGlobals()
    fireEvent.keyDown(screen.getByRole('combobox'), { key: 'Enter' })
    expect(shown()).not.toBeNull()
  })

  it('opens only the list that was asked for last, when two wait for room', async () => {
    vi.stubGlobal('innerHeight', 50)
    render(<Drawing tree={['One', 'Two'].map((label, n) => ({ i: 904 + n, c: 'Select', p: { value: 'a', options: [{ value: 'a', label }] }, k: [] }))} />)
    for (const field of screen.getAllByRole('combobox')) fireEvent.keyDown(field, { key: 'Enter' })
    vi.stubGlobal('innerHeight', 900)
    await screen.findAllByRole('option', undefined, { timeout: 3000 })
    // The other one was asked for first, so it would be there soon after at the latest.
    await act(() => new Promise((done) => { setTimeout(done, 100) }))
    expect(screen.getAllByRole('option').map((option) => option.textContent)).toEqual(['Two'])
  })

  it('puts a slider back when the touch turns out to scroll the page', () => {
    render(<Drawing tree={[{ i: 901, c: 'Slider', p: { value: 5, onChange: { fn: 1 } }, k: [] }]} />)
    const slider = screen.getByRole('slider')
    fireEvent.pointerDown(slider)
    fireEvent.change(slider, { target: { value: '70' } })
    fireEvent.pointerCancel(slider)
    expect(slider).toHaveValue('5')
    expect(told.mock.lastCall![0]).toMatchObject({ on: 'onChange', v: '5' })
  })

  it('keeps the focus on a button that turns off, and lets it do nothing', () => {
    const button = (disabled: boolean) => ({ i: 902, c: 'Button', p: { disabled, onClick: { fn: 1 } }, k: ['Go'] })
    const { rerender } = render(<Drawing tree={[button(false)]} />)
    const it_ = screen.getByRole('button')
    fireEvent.focus(it_)
    fireEvent.click(it_)
    expect(told).toHaveBeenCalledExactlyOnceWith({ i: 902, on: 'onClick' })
    rerender(<Drawing tree={[button(true)]} />)
    expect(it_).toBeEnabled()
    expect(it_).toHaveAttribute('aria-disabled', 'true')
    fireEvent.click(it_)
    expect(told).toHaveBeenCalledOnce()
    fireEvent.blur(it_)
    expect(it_).toBeDisabled()
  })

  it('says of a list that it is one, and gives back the room it took', () => {
    const { unmount } = render(<Drawing tree={[{ i: 903, c: 'Select', p: { value: 'a', role: 'button', 'aria-label': 'Pick', options: [{ value: 'a', label: 'A' }] }, k: [] }]} />)
    expect(screen.getByRole('combobox', { name: 'Pick' })).toHaveTextContent('A')
    expect(unmount).not.toThrow()
  })
})
