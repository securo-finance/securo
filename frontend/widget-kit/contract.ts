/**
 * securo-ui@1: everything a widget's script may name. What isn't here isn't drawn.
 *
 * Installed plugins count on it, so a released version only grows, and
 * nothing that takes a web address or HTML goes in. `contract.test.tsx` fails
 * when it changes, and `securo.d.ts` describes it to authors.
 */
interface Part {
  /** Beside COMMON. */
  props?: readonly string[]
  /** The script hears of these: a function there arrives as `{ fn: 1 }`. */
  events?: readonly string[]
}

const TEXT = { props: ['value', 'placeholder', 'maxLength', 'disabled'], events: ['onChange', 'onBlur', 'onEnter'] }

/** Elements of a page, drawn as they are. */
export const PLAIN = ['div', 'section', 'span', 'p', 'strong', 'ul', 'li', 'h3', 'h4'] as const

/** Securo's own components. */
export const COMPONENTS: Readonly<Record<string, Part>> = {
  Button: { props: ['variant', 'size', 'disabled'], events: ['onClick'] },
  Label: { props: ['htmlFor'] },
  Input: TEXT,
  AmountField: { ...TEXT, props: [...TEXT.props, 'suffix'] },
  Select: { props: ['value', 'options', 'placeholder', 'disabled'], events: ['onValueChange'] },
  Slider: { props: ['value', 'min', 'max', 'step', 'disabled'], events: ['onChange'] },
}

export const PARTS: Readonly<Record<string, Part>> = { ...Object.fromEntries(PLAIN.map((name) => [name, {}])), ...COMPONENTS }

/** A part on its way from the worker to the drawing. What is only text travels as text. */
export interface Sent {
  /** Its number, by which an event finds it again. */
  i: number
  /** Its name in PARTS. */
  c: string
  /** Its props. */
  p: Record<string, unknown>
  /** What is inside it. */
  k?: unknown
}
/** What a script sends has no type until it is checked. */
export function isPart(node: unknown): node is Sent {
  const { c, i, p } = (node ?? {}) as Partial<Sent>
  return typeof c === 'string' && typeof i === 'number' && !!p && typeof p === 'object'
}

/** Every part takes these, and any `aria-` attribute. */
export const COMMON: readonly string[] = ['id', 'className', 'role', 'dir', 'style']

export const STYLES: readonly string[] = ['background', 'backgroundColor', 'accentColor', 'color', 'width', 'height']
/** What a style's value may call. Not `url` or anything else that fetches. */
export const STYLE_FUNCTIONS: readonly string[] = ['var', 'rgb', 'rgba', 'hsl', 'oklch', 'color-mix', 'linear-gradient', 'conic-gradient', 'calc']

/** What `Securo` holds in the worker, and what `useSecuro()` gives. */
export const LIBRARY: readonly string[] = ['React', 'jsx', 'run', 'start', 'ui', 'useSecuro']
/** What an action may take, as JSON (ADR 0116). The server counts again, in bytes. */
export const MAX_ARGS = 64 * 1024
export const READER: readonly string[] = ['lang', 'dir', 'locale', 'currency', 'dark', 'colors', 'canSave', 'format', 'parseAmount']
/** The names in `colors`: the theme's own, as CSS variables of the same name. */
export const COLORS = [
  'background', 'foreground', 'card', 'card-foreground', 'primary', 'primary-foreground', 'secondary', 'secondary-foreground',
  'muted', 'muted-foreground', 'accent', 'accent-foreground', 'destructive', 'border', 'input', 'ring', 'chart-muted',
  'chart-income', 'chart-expense', ...Array.from({ length: 12 }, (_, i) => `chart-${i + 1}`),
]
