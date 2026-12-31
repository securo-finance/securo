/**
 * Draws the list a widget's script sends, with Securo's own components.
 *
 * Nothing in the list is trusted: a part, prop, style or value that isn't in
 * `contract.ts` is left out.
 */
import * as React from 'react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { unreadableAmount } from '@/lib/amount-bounds'
import { cn } from '@/lib/utils'
import { COMMON, PARTS, PLAIN, STYLES, STYLE_FUNCTIONS } from './contract'
import { giveBack, makeRoom, useEdges } from './reader'

/* eslint-disable @typescript-eslint/no-explicit-any -- what a script sends has no type until it is checked */
const { useEffect, useLayoutEffect, useRef, useState } = React

const MAX_NODES = 5000
const MAX_DEPTH = 40
const MAX_TEXT = 5000
const MAX_OPTIONS = 500
const MAX_PROPS = 60
/** Of a class, a label for screen readers, a style. */
const MAX_PROP_TEXT = 1000
const MAX_STYLE = 200

/** The way back to the script: `tell` sends an event, and `heard` is the last key it has drawn an answer to. */
export const script = { tell: (() => {}) as (event: { i: number; on: string; v?: unknown; seq?: number }) => void, heard: 0, locale: 'en-US' }
let keys = 0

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
  for (let at = v.indexOf('('); at >= 0; at = v.indexOf('(', at + 1)) {
    let from = at
    while (from > 0 && /[\w-]/.test(v[from - 1])) from--
    if (!(STYLE_FUNCTIONS as readonly string[]).includes(v.slice(from, at))) return false
  }
  return true
}

/** Class names seen, for `checkClasses` to look at. */
const classes = { fresh: new Set<string>(), checked: new Set<string>(), known: new Set<string>() }

function propsOf(node: any) {
  const { props: own = [], events = [] } = PARTS[node.c]
  const props: any = {}
  for (const [name, value] of Object.entries<any>(node.p).slice(0, MAX_PROPS)) {
    if (name === 'style' && value && typeof value === 'object') {
      props.style = {}
      for (const [key, v] of Object.entries(value)) {
        if ((STYLES as readonly string[]).includes(key) && safeStyle(v)) props.style[key] = v
        else if (v != null) unknown(`style ${key}${scalar(v) ? `: ${v}` : ''}`)
      }
    } else if (events.includes(name)) continue
    else if ((COMMON as readonly string[]).includes(name) || own.includes(name) || /^aria-[a-z]+$/.test(name)) {
      if (scalar(value) && name !== 'style') props[name] = typeof value === 'string' ? value.slice(0, MAX_PROP_TEXT) : value
    } else unknown(`"${name}" on <${node.c}>`)
  }
  if (typeof props.className !== 'string') delete props.className
  else if (!classes.checked.has(props.className)) classes.fresh.add(props.className)
  return props
}
const listens = (node: any, on: string) => node.p[on]?.fn === 1

/** Names the classes that aren't in Securo's own styles. Once a second, not while drawing: it is only for the plugin's author. */
export function checkClasses() {
  if (!classes.fresh.size) return
  const read = (rules: Iterable<any>) => {
    for (const rule of rules) {
      for (const [, name] of (rule.selectorText ?? '').matchAll(/\.((?:\\.|[\w-])+)/g)) classes.known.add(name.replaceAll('\\', ''))
      if (rule.cssRules) read(rule.cssRules)
    }
  }
  if (!classes.known.size) for (const sheet of document.styleSheets) read(sheet.cssRules)
  for (const all of classes.fresh) {
    classes.checked.add(all)
    for (const name of all.split(/\s+/)) if (name && !classes.known.has(name)) unknown(`class "${name}"`)
  }
  classes.fresh.clear()
}

// Fields -----------------------------------------------------------------------

/** Shows each key at once, and takes the script's value only once it has answered that same key. */
function Field({ node, kind }: { node: any; kind: 'Input' | 'AmountField' | 'Slider' }) {
  const { value: sent, suffix, maxLength, className: asked, ...p } = propsOf(node)
  // Text smaller than Securo's makes iPhones zoom in on a field.
  const className = asked?.replace(/(^|\s)(\w+:)*text-(xs|sm|base|lg|xl|\dxl)(?=\s|$)/g, ' ')
  const given = String(sent ?? '')
  const [text, setText] = useState(given)
  const [, again] = useState(0)
  const el = useRef<HTMLInputElement>(null)
  const last = useRef(0)
  const composing = useRef(false)
  /** What a slider had when a finger landed on it. */
  const before = useRef(text)
  // Where the caret goes when the script writes something else than what was typed: grouping digits changes the text
  // before it, a cut the text after it.
  const caret = useRef<number | null>(null)
  // After every drawing: `script.heard` is no state of React's. It settles once the text is the script's.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  useLayoutEffect(() => {
    if (script.heard < last.current || given === text || composing.current) return
    const it = el.current!, end = it.selectionEnd ?? 0
    if (kind !== 'Slider' && it === document.activeElement) {
      caret.current = Math.max(0, given.endsWith(text.slice(end)) ? given.length - (text.length - end) : Math.min(end, given.length))
    }
    setText(given)
  })
  useLayoutEffect(() => {
    if (caret.current !== null) el.current?.setSelectionRange(caret.current, caret.current)
    caret.current = null
  }, [text])

  const take = (value: string) => {
    setText(value)
    if (listens(node, 'onChange')) { last.current = ++keys; script.tell({ i: node.i, on: 'onChange', v: value, seq: last.current }) }
  }
  const field = { ...p, ref: el, value: text, onChange: (e: React.ChangeEvent<HTMLInputElement>) => take(e.target.value) }
  if (kind === 'Slider') {
    // Drawn here, on the browser's own: each browser's looks different, and Chromium's turns white in the dark for some colors.
    const [min, max] = [Number(p.min ?? 0), Number(p.max ?? 100)]
    const at = max > min ? Math.min(1, Math.max(0, (Number(text) - min) / (max - min))) || 0 : 0
    return (
      <input
        type="range" {...field} className={cn('kit-slider w-full cursor-pointer disabled:cursor-not-allowed disabled:opacity-60', className)}
        style={{ ...p.style, '--at': at, '--fill': p.style?.accentColor ?? 'var(--primary)' }}
        // A finger that lands on the track and then scrolls the page has already moved the value: put it back.
        onPointerDown={() => { before.current = text }} onPointerCancel={() => take(before.current)}
      />
    )
  }
  const most = kind === 'Input' ? 1000 : 40
  const typed = {
    ...field, type: 'text', autoComplete: 'off', maxLength: Math.min(most, Math.max(1, Number(maxLength) || most)),
    onCompositionStart: () => { composing.current = true },
    onCompositionEnd: (e: React.CompositionEvent<HTMLInputElement>) => {
      composing.current = false
      if (e.currentTarget.value !== text) take(e.currentTarget.value)
      else again((n) => n + 1)
    },
    onBlur: (e: React.FocusEvent<HTMLInputElement>) => { if (listens(node, 'onBlur')) script.tell({ i: node.i, on: 'onBlur', v: e.target.value }) },
    onKeyDown: (e: React.KeyboardEvent) => {
      if (e.key === 'Enter' && !e.nativeEvent.isComposing && listens(node, 'onEnter')) script.tell({ i: node.i, on: 'onEnter' })
    },
  }
  if (kind === 'Input') return <Input {...typed} className={className} />
  return (
    <Amount suffix={typeof suffix === 'string' ? suffix.slice(0, 12) : ''} className={className}>
      {/* `components/amount-field.tsx` for a script: the same input and the same check, and the message is the script's to write. */}
      <Input
        {...typed} inputMode="decimal" className="w-full text-end tabular-nums"
        aria-invalid={p['aria-invalid'] ?? (unreadableAmount(text, script.locale, { places: 8 }) || undefined)}
      />
    </Amount>
  )
}

function Amount({ suffix, className, children }: { suffix: string; className?: string; children: React.ReactNode }) {
  const mark = useRef<HTMLSpanElement>(null)
  // Where the number needs the whole field, the suffix goes: a number cut short looks like another one.
  useLayoutEffect(() => {
    const fit = () => {
      const after = mark.current, it = after?.parentElement?.querySelector('input')
      if (!it || !after) return
      it.style.paddingInlineEnd = `${after.offsetWidth + 18}px`
      const tight = it.scrollWidth > it.clientWidth
      after.style.visibility = tight ? 'hidden' : ''
      if (tight) it.style.paddingInlineEnd = ''
    }
    fit()
    addEventListener('resize', fit)
    return () => removeEventListener('resize', fit)
  })
  return (
    <span className={cn('relative inline-block', className)}>
      {children}
      {suffix && <span ref={mark} className="pointer-events-none absolute inset-y-0 end-2.5 flex items-center text-sm text-muted-foreground">{suffix}</span>}
    </span>
  )
}

function Choice({ node }: { node: any }) {
  const { value, placeholder, disabled, className, ...p } = propsOf({ ...node, p: { ...node.p, options: null, role: null } })
  const field = useRef<HTMLButtonElement>(null)
  const [open, setOpen] = useState(false)
  const edges = useEdges(open)
  // Also when the script takes it away while its list is open.
  useEffect(() => giveBack, [])
  const given: any[] = Array.isArray(node.p.options) ? node.p.options : []
  if (given.length > MAX_OPTIONS) unknown(`room for more than ${MAX_OPTIONS} options in <Select>`)
  const options = given.slice(0, MAX_OPTIONS).filter((o) =>
    (typeof o?.value === 'string' && o.value && typeof o.label === 'string') || unknown('option without a text as value and label in <Select>'))
  const change = (next: boolean) => {
    const room = next && makeRoom(field.current!, Math.min(384, options.length * 36 + 12))
    if (!next) giveBack()
    if (!room) return setOpen(next)
    // The list closes by itself when the frame changes size, so it opens after that. The keyboard comes along now:
    // later the press would be too long ago.
    field.current!.focus({ preventScroll: true })
    void room.then(() => setOpen(true))
  }
  return (
    <Select value={String(value ?? '')} disabled={!!disabled} open={open} onOpenChange={change} onValueChange={(v) => script.tell({ i: node.i, on: 'onValueChange', v })}>
      <SelectTrigger ref={field} {...p} role="combobox" className={cn('max-w-full', className)}><SelectValue placeholder={placeholder} /></SelectTrigger>
      <SelectContent collisionPadding={edges} className="max-w-[calc(100vw-1rem)]">
        {options.map((o) => <SelectItem key={o.value} value={o.value}>{o.label.slice(0, MAX_TEXT)}</SelectItem>)}
      </SelectContent>
    </Select>
  )
}

/** A button that turns off while it has the focus keeps it: otherwise the keyboard loses its place. */
function Press({ node, children }: { node: any; children: React.ReactNode }) {
  const { disabled, className, ...p } = propsOf(node)
  const [focused, setFocused] = useState(false)
  const keep = !!disabled && focused
  return (
    <Button
      {...p} type="button" disabled={!!disabled && !keep} aria-disabled={keep || undefined} className={cn(className, keep && 'cursor-not-allowed opacity-50')}
      onClick={disabled || !listens(node, 'onClick') ? undefined : () => script.tell({ i: node.i, on: 'onClick' })}
      onFocus={() => setFocused(true)} onBlur={() => setFocused(false)}
    >
      {children}
    </Button>
  )
}

// Drawing ----------------------------------------------------------------------

function draw(node: any, depth: number, count: { n: number }): React.ReactNode {
  if (++count.n > MAX_NODES || depth > MAX_DEPTH) throw new Error('The widget draws too much')
  if (typeof node === 'string' || typeof node === 'number') return String(node).slice(0, MAX_TEXT)
  if (!node || typeof node !== 'object' || typeof node.c !== 'string' || typeof node.i !== 'number' || !node.p || typeof node.p !== 'object') return null
  if (!Object.hasOwn(PARTS, node.c)) return unknown(`<${node.c}>`)
  if (node.c === 'Input' || node.c === 'AmountField' || node.c === 'Slider') return <Field key={node.i} node={node} kind={node.c} />
  if (node.c === 'Select') return <Choice key={node.i} node={node} />
  const children = Array.isArray(node.k) && node.k.length ? node.k.map((k: any) => draw(k, depth + 1, count)) : undefined
  if (node.c === 'Button') return <Press key={node.i} node={node}>{children}</Press>
  if (node.c === 'Label') return <Label key={node.i} {...propsOf(node)}>{children}</Label>
  const Plain = PLAIN.find((name) => name === node.c)
  return Plain ? <Plain key={node.i} {...propsOf(node)}>{children}</Plain> : null
}

export function Drawing({ tree }: { tree: unknown[] }) {
  const count = { n: 0 }
  return <>{tree.map((node) => draw(node, 0, count))}</>
}
