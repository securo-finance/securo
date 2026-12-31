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

export const PLAIN = ['div', 'section', 'span', 'p', 'strong', 'ul', 'li', 'h3', 'h4'] as const

export const PARTS: Readonly<Record<string, Part>> = {
  ...Object.fromEntries(PLAIN.map((name) => [name, {}])),
  Button: { props: ['variant', 'size', 'disabled'], events: ['onClick'] },
  Label: { props: ['htmlFor'] },
  Input: TEXT,
  AmountField: { ...TEXT, props: [...TEXT.props, 'suffix'] },
  Select: { props: ['value', 'options', 'placeholder', 'disabled'], events: ['onValueChange'] },
  Slider: { props: ['value', 'min', 'max', 'step', 'disabled'], events: ['onChange'] },
}

/** Every part takes these, and any `aria-` attribute. */
export const COMMON = ['id', 'className', 'role', 'dir', 'style'] as const

export const STYLES = ['background', 'backgroundColor', 'accentColor', 'color', 'width', 'height'] as const
/** What a style's value may call. Not `url` or anything else that fetches. */
export const STYLE_FUNCTIONS = ['var', 'rgb', 'rgba', 'hsl', 'oklch', 'color-mix', 'linear-gradient', 'conic-gradient', 'calc'] as const

/** What `Securo` holds in the worker, and what `useSecuro()` gives. */
export const LIBRARY = ['React', 'jsx', 'start', 'ui', 'useSecuro'] as const
export const READER = ['lang', 'dir', 'locale', 'currency', 'dark', 'colors', 'format', 'parseAmount'] as const
/** The names in `colors`: the theme's own, as CSS variables of the same name. */
export const COLORS = [
  'background', 'foreground', 'card', 'card-foreground', 'primary', 'primary-foreground', 'secondary', 'secondary-foreground',
  'muted', 'muted-foreground', 'accent', 'accent-foreground', 'destructive', 'border', 'input', 'ring', 'chart-muted',
  'chart-income', 'chart-expense', ...Array.from({ length: 12 }, (_, i) => `chart-${i + 1}`),
]
