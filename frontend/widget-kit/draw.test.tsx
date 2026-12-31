import { fireEvent, render, screen } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { Drawing, script } from './draw'

let next = 0
const node = (c: unknown, p: unknown = {}, ...k: unknown[]) => ({ i: ++next, c, p, k })
const URL_ = 'https://leak.example/x'
const told = vi.fn()

beforeEach(() => {
  vi.spyOn(console, 'warn').mockImplementation(() => {})
  script.tell = told.mockReset()
  script.heard = 0
})

describe('what a script may draw', () => {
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

  it('stops at too many parts and too deep a list', () => {
    vi.spyOn(console, 'error').mockImplementation(() => {})
    expect(() => render(<Drawing tree={Array.from({ length: 5001 }, () => 'x')} />)).toThrow('draws too much')
    let deep = node('div')
    for (let i = 0; i < 50; i++) deep = node('div', {}, deep)
    expect(() => render(<Drawing tree={[deep]} />)).toThrow('draws too much')
  })

  it("names what it left out for the plugin's author", () => {
    render(<Drawing tree={[node('table'), node('p', { onClick: { fn: 1 } })]} />)
    expect(vi.mocked(console.warn).mock.calls.flat()).toEqual(['Widget: Securo has no <table>, so it is left out', 'Widget: Securo has no "onClick" on <p>, so it is left out'])
  })
})

describe('fields', () => {
  const field = (value: string, more = {}) => ({ i: 900, c: 'AmountField', p: { value, onChange: { fn: 1 }, 'aria-label': 'Goal', ...more }, k: [] })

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

  it('keeps no room for a suffix that is gone', () => {
    const { rerender } = render(<Drawing tree={[field('5', { suffix: 'USD' })]} />)
    const input = screen.getByRole('textbox')
    expect(input.style.paddingInlineEnd).toBe('18px')
    rerender(<Drawing tree={[field('5')]} />)
    expect(screen.getByRole('textbox')).toBe(input)
    expect(input.style.paddingInlineEnd).toBe('')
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
