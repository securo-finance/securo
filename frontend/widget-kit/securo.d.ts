/**
 * What Securo gives a widget's script (securo-ui@1), for an editor and a type checker.
 *
 * Securo puts `react` and `securo` in the worker itself, so a build leaves both out.
 * With `"jsxImportSource": "securo"`, a part or a prop that Securo doesn't draw is an error. Classes and the values
 * of styles are checked only while the widget runs: the browser's console names what is left out.
 */
declare module 'securo' {
  import type { ReactNode } from 'react'
  import type { Part } from 'securo/jsx-runtime'

  interface Text {
    value: string
    /** Gets the text, not an event. */
    onChange?: (text: string) => void
    /** Gets the text as it is when the field loses the focus. */
    onBlur?: (text: string) => void
    onEnter?: () => void
    placeholder?: string
    maxLength?: number
    disabled?: boolean
  }

  export const ui: {
    /** Turned off while it has the focus, it keeps it. */
    Button: Part<{
      variant?: 'default' | 'secondary' | 'outline' | 'ghost' | 'link' | 'destructive'
      size?: 'default' | 'xs' | 'sm' | 'lg' | 'icon' | 'icon-xs' | 'icon-sm' | 'icon-lg'
      disabled?: boolean
      onClick?: () => void
    }>
    /** `htmlFor` is the `id` of its field. */
    Label: Part<{ htmlFor?: string }>
    Input: Part<Text>
    /** A number the way the reader writes it: read it with `parseAmount`. Marked as wrong while it can't be read. */
    AmountField: Part<Text & { /** A short mark after the number, such as % or USD: 12 letters at most. Gone while the number needs the whole field. */ suffix?: string }>
    /** Up to 500 options. An option's `value` can't be empty. */
    Select: Part<{ value: string; options: { value: string; label: string }[]; placeholder?: string; disabled?: boolean; onValueChange?: (value: string) => void }>
    /** From 0 to 100 in steps of 1, unless told otherwise. `onChange` gets each step, as text. */
    Slider: Part<{ value: string | number; min?: number; max?: number; step?: number; disabled?: boolean; onChange?: (text: string) => void }>
  }

  /** The reader's side. The widget is drawn again when any of it changes, but the number format: an open widget keeps the one it started with. */
  export function useSecuro(): {
    lang: string
    dir: 'ltr' | 'rtl'
    /** The number format, which can differ from the language. */
    locale: string
    /** The view's currency. */
    currency: string
    dark: boolean
    /** The theme's colors by name, for a `style`: `colors.primary`, `colors['chart-1']`. */
    colors: Record<string, string>
    /**
     * Whether the reader may run the actions that save: turn their buttons off when not. It only hides them: whatever is
     * in `data` reaches viewers too, and the server refuses a save by itself.
     */
    canSave: boolean
    format: {
      currency(value: number, code?: string): string
      /** 12.5 is 12.50%. */
      percent(value: number, digits?: number): string
      /** A number to put in a field, without marks between thousands and with up to `digits` decimals (2). */
      number(value: number, digits?: number): string
      /** A day (`2026-12-30`) or a time, with day and month in the order Securo is set to. */
      date(when: string | number | Date, options?: Intl.DateTimeFormatOptions): string
    }
    /** `1,234.5` or `1.234,5`, as the reader writes it. Null when it isn't a number. */
    parseAmount(text: string): number | null
  }

  /**
   * Has the plugin's code on the server work something out: runs its `action` for one of the manifest's `actions`, with
   * any JSON up to 64 KB as `args`, and gives the answer. Only after something the person did in the widget: each click,
   * key or change is good for one action, within five seconds. When it fails, the error's `message` is a sentence for the reader.
   * After an action that `saves`, Securo reads the plugin's views again and hands the widget their new `data` before the
   * answer, waiting up to 10 seconds for them. Past that, or when they can't be read, the answer comes first and the new
   * `data` as soon as Securo has it.
   */
  export function run<T = unknown>(action: string, args?: unknown): Promise<T>

  /** Draws the widget, as a component: again whenever Securo has new `data`. */
  export function start<T>(view: (data: T) => ReactNode): void
}

declare module 'securo/jsx-runtime' {
  import type { Key, ReactNode } from 'react'

  type Style = Partial<Record<'background' | 'backgroundColor' | 'accentColor' | 'color', string> & Record<'width' | 'height', string | number>>
  type Common = { id?: string; className?: string; role?: string; dir?: 'ltr' | 'rtl' | 'auto'; style?: Style; children?: ReactNode } & { [aria: `aria-${string}`]: string | number | boolean | undefined }
  export type Part<P = object> = (props: P & Common) => ReactNode

  export const jsx: (type: unknown, props: unknown, key?: Key) => ReactNode
  export const jsxs: typeof jsx
  export const Fragment: (props: { children?: ReactNode }) => ReactNode
  export namespace JSX {
    type Element = ReactNode
    // eslint-disable-next-line @typescript-eslint/no-explicit-any -- a component of the author's may take anything
    type ElementType = keyof IntrinsicElements | ((props: any) => ReactNode)
    interface ElementChildrenAttribute { children: object }
    interface IntrinsicAttributes { key?: Key | null }
    type IntrinsicElements = Record<'div' | 'section' | 'span' | 'p' | 'strong' | 'ul' | 'li' | 'h3' | 'h4', Common & { key?: Key | null }>
  }
}
