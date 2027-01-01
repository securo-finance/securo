/**
 * Draws the list a widget's script sends, with Securo's own components.
 *
 * Nothing in the list is trusted: a part, prop, style or value that isn't in
 * `contract.ts` is left out.
 */
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { unreadableAmount } from '@/lib/amount-bounds'
import { cn } from '@/lib/utils'
import { COMMON, PARTS, PLAIN, STYLES, STYLE_FUNCTIONS, isPart, type Sent } from './contract'
import { MAX_OPTIONS, MAX_PROP_TEXT, MAX_TEXT, NOTHING, counter, type Around } from './limits'
import { giveBack, makeRoom, useEdges } from './reader'

/* eslint-disable @typescript-eslint/no-explicit-any -- what a script sends has no type until it is checked */

const MAX_PROPS = 60
const MAX_STYLE = 200

/** What the drawing and the script tell each other. */
export const script = {
  /** Sends the script an event. */
  tell: (() => {}) as (event: { i: number; on: string; v?: unknown; seq?: number }) => void,
  /** The last key whose answer is on the screen. */
  heard: 0,
  /** The reader's number format. */
  locale: 'en-US',
}
/** Numbers the keys, over all fields. */
let keys = 0

const listens = (node: Sent, on: string) => (node.p[on] as { fn?: unknown } | null | undefined)?.fn === 1
/** Sends the script an event, if it listens for that one. */
function emit(node: Sent, on: string, v?: unknown) {
  if (listens(node, on)) script.tell({ i: node.i, on, v })
}

// What a script may name -------------------------------------------------------

const warned = new Set<string>()
/** For the plugin's author, in the browser's console: what a script asked for and Securo doesn't draw. */
export function unknown(what: string) {
  if (!warned.has(what) && warned.size < 50) { warned.add(what); console.warn(`Widget: Securo has no ${what.slice(0, 80)}, so it is left out`) }
  return null
}

const scalar = (v: unknown) => v === null || typeof v === 'string' || typeof v === 'number' || typeof v === 'boolean'
function safeStyle(v: unknown) {
  if (typeof v === 'number') return true
  if (typeof v !== 'string' || v.length > MAX_STYLE || !/^[\w\s#%.,()+*-]*$/.test(v)) return false
  // The name before each bracket, read backwards: a pattern for it would take quadratic time.
  for (let at = v.indexOf('('); at >= 0; at = v.indexOf('(', at + 1)) {
    let from = at
    while (from > 0 && /[\w-]/.test(v[from - 1])) from--
    if (!STYLE_FUNCTIONS.includes(v.slice(from, at))) return false
  }
  return true
}
function styleOf(asked: object) {
  const style: Record<string, unknown> = {}
  for (const [name, value] of Object.entries(asked)) {
    if (STYLES.includes(name) && safeStyle(value)) style[name] = value
    else if (value != null) unknown(`style ${name}${scalar(value) ? `: ${value}` : ''}`)
  }
  return style
}

/** Each `className` a script has used and nobody has looked at yet. */
const newClassNames = new Set<string>()
/** Each one that `checkClasses` has looked at. */
const checkedClassNames = new Set<string>()
/** Each class in the frame's own styles, by itself. */
const knownClasses = new Set<string>()

function propsOf(node: Sent) {
  const { props: own = [], events = [] } = PARTS[node.c]
  const props: any = {}
  for (const [name, value] of Object.entries(node.p).slice(0, MAX_PROPS)) {
    if (events.includes(name)) continue
    if (name === 'style') {
      if (value && typeof value === 'object') props.style = styleOf(value)
    } else if (!COMMON.includes(name) && !own.includes(name) && !/^aria-[a-z]+$/.test(name)) {
      unknown(`"${name}" on <${node.c}>`)
    } else if (typeof value === 'string') props[name] = value.slice(0, MAX_PROP_TEXT)
    else if (scalar(value)) props[name] = value
  }
  if (typeof props.className !== 'string') delete props.className
  else {
    // Securo's own effects, such as a background that is blurred and moves: a few thousand of those crash Safari's page.
    props.className = props.className.replace(/(^|\s)securo-\S*/g, (name: string) => unknown(`class "${name.trim()}"`) ?? ' ')
    if (!checkedClassNames.has(props.className)) newClassNames.add(props.className)
  }
  return props
}

function learnClasses(rules: Iterable<any>) {
  for (const rule of rules) {
    for (const [, name] of (rule.selectorText ?? '').matchAll(/\.((?:\\.|[\w-])+)/g)) knownClasses.add(name.replaceAll('\\', ''))
    if (rule.cssRules) learnClasses(rule.cssRules)
  }
}
/** Names the classes that aren't in the frame's styles. Once a second, not while drawing: it is only for the plugin's author. */
export function checkClasses() {
  if (!newClassNames.size) return
  if (!knownClasses.size) for (const sheet of document.styleSheets) learnClasses(sheet.cssRules)
  for (const className of newClassNames) {
    checkedClassNames.add(className)
    for (const name of className.split(/\s+/)) if (name && !knownClasses.has(name)) unknown(`class "${name}"`)
  }
  newClassNames.clear()
}

// Fields -----------------------------------------------------------------------

/** Where the caret goes when the script writes `given` over `text`: grouping digits changes what is before it, a cut what is after it. */
const caretIn = (given: string, text: string, caret: number) =>
  given.endsWith(text.slice(caret)) ? given.length - (text.length - caret) : Math.min(caret, given.length)

/** What every field does: it shows each key at once, and takes the script's value only once the script has answered that key. */
function useField(node: Sent) {
  const { value, className, maxLength, ...props } = propsOf(node)
  const given = String(value ?? '')
  const [text, setText] = useState(given)
  /** Whether an input method, such as a Japanese one, is in the middle of a word. No state: that would redraw the field just as a word begins. */
  const composing = useRef(false)
  const [, again] = useState(0)
  const ref = useRef<HTMLInputElement>(null)
  const lastKey = useRef(0)
  const caret = useRef<number | null>(null)
  // After every drawing, since `script.heard` is no state of React's. It ends by itself: once the text is the script's,
  // there is nothing left to do.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  useLayoutEffect(() => {
    if (script.heard < lastKey.current || given === text || composing.current) return
    const { selectionEnd } = ref.current!
    // A slider has none.
    if (selectionEnd !== null && ref.current === document.activeElement) caret.current = caretIn(given, text, selectionEnd)
    setText(given)
  })
  useLayoutEffect(() => {
    if (caret.current !== null) ref.current?.setSelectionRange(caret.current, caret.current)
    caret.current = null
  }, [text])

  const take = (next: string) => {
    setText(next)
    if (!listens(node, 'onChange')) return
    lastKey.current = ++keys
    script.tell({ i: node.i, on: 'onChange', v: next, seq: lastKey.current })
  }
  return {
    props, maxLength, text, take,
    // Text smaller than Securo's makes iPhones zoom in on a field.
    className: className?.replace(/(^|\s)(\w+:)*text-(xs|sm|base|lg|xl|\dxl)(?=\s|$)/g, ' '),
    input: { ref, value: text, onChange: (e: React.ChangeEvent<HTMLInputElement>) => take(e.target.value) },
    /** Beside `input`, for a field someone types in. */
    typing: {
      type: 'text', autoComplete: 'off',
      onCompositionStart: () => { composing.current = true },
      onCompositionEnd: (e: React.CompositionEvent<HTMLInputElement>) => {
        composing.current = false
        if (e.currentTarget.value !== text) take(e.currentTarget.value)
        // Redraws, to take what the script has written meanwhile.
        else again((n) => n + 1)
      },
      onBlur: (e: React.FocusEvent<HTMLInputElement>) => emit(node, 'onBlur', e.target.value),
      onKeyDown: (e: React.KeyboardEvent) => { if (e.key === 'Enter' && !e.nativeEvent.isComposing) emit(node, 'onEnter') },
    },
  }
}
/** As many letters as the script allows, up to `most`. */
const lettersIn = (maxLength: unknown, most: number) => Math.min(most, Math.max(1, Number(maxLength) || most))

function TextField({ node }: { node: Sent }) {
  const { props, maxLength, className, input, typing } = useField(node)
  return <Input {...props} {...input} {...typing} maxLength={lettersIn(maxLength, 1000)} className={className} />
}

/** The amount fields that are drawn, and those whose suffix has to be fitted. */
const amountFields = new Set<HTMLElement>(), unfitted = new Set<HTMLElement>()
let fitting = false
/**
 * Keeps room for each suffix, and hides it where the number needs the whole field: a number cut short looks like
 * another one. All fields in one go, since the browser lays out the page again for whatever is measured after a change.
 */
export function fitSuffixes() {
  fitting = false
  // What the page hides has no width. It waits until it is seen again.
  const boxes = [...unfitted].filter((box) => box.offsetWidth)
  const fields = boxes.map((box) => ({ input: box.querySelector('input')!, suffix: box.querySelector('span') }))
  boxes.forEach((box) => unfitted.delete(box))
  const room = fields.map(({ suffix }) => (suffix ? `${suffix.offsetWidth + 18}px` : ''))
  fields.forEach(({ input }, i) => { input.style.paddingInlineEnd = room[i] })
  const tight = fields.map(({ input }) => input.scrollWidth > input.clientWidth)
  fields.forEach(({ input, suffix }, i) => {
    if (!suffix) return
    suffix.style.visibility = tight[i] ? 'hidden' : ''
    if (tight[i]) input.style.paddingInlineEnd = ''
  })
}
function fitAgain() {
  amountFields.forEach((box) => unfitted.add(box))
  fitSuffixes()
}
let width = innerWidth
addEventListener('resize', () => {
  // The page changes the height with almost every drawing, which is nothing to a field.
  if (innerWidth !== width) fitAgain()
  width = innerWidth
})
// The first drawing may be there before its font. (There is none in a test.)
document.fonts?.addEventListener('loadingdone', fitAgain)

/** `components/amount-field.tsx` for a script: the same input and the same check, and the message is the script's to write. */
function AmountField({ node }: { node: Sent }) {
  const { props: { suffix: asked, ...props }, maxLength, text, className, input, typing } = useField(node)
  const suffix = typeof asked === 'string' ? asked.slice(0, 12) : ''
  const unreadable = unreadableAmount(text, script.locale, { places: 8 })
  const box = useRef<HTMLSpanElement>(null)
  useLayoutEffect(() => {
    const own = box.current!
    unfitted.add(own)
    amountFields.add(own)
    // Together with all the others that change now, and still before anyone sees it.
    if (!fitting) queueMicrotask(fitSuffixes)
    fitting = true
    return () => { unfitted.delete(own); amountFields.delete(own) }
  })
  return (
    <span ref={box} className={cn('relative inline-block', className)}>
      <Input
        {...props} {...input} {...typing} inputMode="decimal" maxLength={lettersIn(maxLength, 40)} className="w-full text-end tabular-nums"
        aria-invalid={props['aria-invalid'] ?? (unreadable || undefined)}
      />
      {suffix && <span className="pointer-events-none absolute inset-y-0 end-2.5 flex items-center text-sm text-muted-foreground">{suffix}</span>}
    </span>
  )
}

/** Drawn here, on the browser's own: each browser's looks different, and Chromium's turns white in the dark for some colors. */
function Slider({ node }: { node: Sent }) {
  const { props, text, take, className, input } = useField(node)
  /** What it had when a finger landed on it. */
  const before = useRef(text)
  const min = Number(props.min ?? 0), max = Number(props.max ?? 100)
  const at = max > min ? Math.min(1, Math.max(0, (Number(text) - min) / (max - min))) || 0 : 0
  return (
    <input
      type="range" {...props} {...input} className={cn('kit-slider w-full cursor-pointer disabled:cursor-not-allowed disabled:opacity-60', className)}
      style={{ ...props.style, '--at': at, '--fill': props.style?.accentColor ?? 'var(--primary)' }}
      // A finger that lands on the track and then scrolls the page has already moved the value: put it back.
      onPointerDown={() => { before.current = text }} onPointerCancel={() => take(before.current)}
    />
  )
}

/**
 * For someone who reads from right to left: a text with no such letter goes from left to right, or "1 year" in English
 * would end as "year 1". The span keeps it on the reader's side, also in a grid, which `dir="auto"` wouldn't.
 */
function inOrder(text: string) {
  const turned = document.documentElement.dir === 'rtl' && /\p{L}/u.test(text) && !/[\u0590-\u08ff\ufb1d-\ufefc]/.test(text)
  return turned ? <span><bdi>{text}</bdi></span> : text
}

const usable = (option: any) => typeof option?.value === 'string' && option.value !== '' && typeof option.label === 'string'
/** The field whose list is open or waits for room, the last one asked for. All lists share that room. */
let wanted: React.RefObject<HTMLButtonElement | null> | null = null
function Choice({ node }: { node: Sent }) {
  const { value, placeholder, disabled, className, ...props } = propsOf(node)
  // The list is read below. Anything else a script gives as `options` isn't for the trigger.
  delete props.options
  const given: any[] = Array.isArray(node.p.options) ? node.p.options : []
  const options = given.slice(0, MAX_OPTIONS).filter(usable)
  if (given.length > MAX_OPTIONS) unknown(`room for more than ${MAX_OPTIONS} options in <Select>`)
  if (options.length < Math.min(given.length, MAX_OPTIONS)) unknown('option without a text as value and label in <Select>')

  const field = useRef<HTMLButtonElement>(null)
  const [open, setOpen] = useState(false)
  const edges = useEdges(open)
  const close = useCallback(() => {
    if (wanted !== field) return
    wanted = null
    giveBack()
  }, [])
  const off = !!disabled
  // The script may switch it off while its list is open, or on its way.
  if (off && open) setOpen(false)
  useEffect(() => { if (off) close() }, [off, close])
  // Also when it takes the field away.
  useEffect(() => close, [close])
  const change = (next: boolean) => {
    if (!next) {
      close()
      return setOpen(false)
    }
    wanted = field
    const room = makeRoom(field.current!, Math.min(384, options.length * 36 + 12))
    if (!room) return setOpen(true)
    // The list closes by itself when the frame changes size, so it opens after that. The keyboard comes along now:
    // later the press would be too long ago.
    field.current!.focus({ preventScroll: true })
    void room.then(() => { if (wanted === field) setOpen(true) })
  }
  return (
    <Select value={String(value ?? '')} disabled={off} open={open} onOpenChange={change} onValueChange={(picked) => emit(node, 'onValueChange', picked)}>
      <SelectTrigger ref={field} {...props} role="combobox" className={cn('max-w-full', className)}><SelectValue placeholder={typeof placeholder === 'string' ? inOrder(placeholder) : placeholder} /></SelectTrigger>
      <SelectContent collisionPadding={edges} className="max-w-[calc(100vw-1rem)]">
        {options.map((option) => <SelectItem key={option.value} value={option.value}>{inOrder(option.label.slice(0, MAX_TEXT))}</SelectItem>)}
      </SelectContent>
    </Select>
  )
}

/** A button that turns off while it has the focus keeps it: otherwise the keyboard loses its place. */
function Press({ node, children }: { node: Sent; children: React.ReactNode }) {
  const { disabled, className, ...props } = propsOf(node)
  const [focused, setFocused] = useState(false)
  const keeps = !!disabled && focused
  return (
    <Button
      {...props} type="button" disabled={!!disabled && !focused} aria-disabled={keeps || undefined}
      className={cn(className, keeps && 'cursor-not-allowed opacity-50')}
      onClick={() => { if (!disabled) emit(node, 'onClick') }}
      onFocus={() => setFocused(true)} onBlur={() => setFocused(false)}
    >
      {children}
    </Button>
  )
}

// Drawing ----------------------------------------------------------------------

/** The parts with a component that reads the node itself. Nothing goes inside them. */
const FIELDS: Record<string, (props: { node: Sent }) => React.ReactNode> = { Input: TextField, AmountField, Slider, Select: Choice }

function draw(node: unknown, around: Around, count: ReturnType<typeof counter>): React.ReactNode {
  const within = count(node, around)
  if (typeof node === 'string' || typeof node === 'number') return String(node).slice(0, MAX_TEXT)
  if (!isPart(node)) return null
  if (!Object.hasOwn(PARTS, node.c)) return unknown(`<${node.c}>`)
  const Field = FIELDS[node.c]
  if (Field) return <Field key={node.i} node={node} />
  const drawn = Array.isArray(node.k) && node.k.length ? node.k.map((each) => draw(each, within, count)) : undefined
  // A text beside other parts is one line with them, and a part with a direction has its author's.
  const inside = drawn?.every((each) => typeof each === 'string') && node.p.dir === undefined ? inOrder(drawn.join('')) : drawn
  if (node.c === 'Button') return <Press key={node.i} node={node}>{inside}</Press>
  const Part = node.c === 'Label' ? Label : PLAIN.find((name) => name === node.c)!
  return <Part key={node.i} {...propsOf(node)}>{inside}</Part>
}

export function Drawing({ tree }: { tree: unknown[] }) {
  const count = counter()
  return <>{tree.map((node) => draw(node, NOTHING, count))}</>
}
