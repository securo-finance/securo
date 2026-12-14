const HEX = /^#?([0-9a-f]{3}|[0-9a-f]{6})$/i
const RGB = /^(?:rgb\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})\s*\)|(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3}))$/i

/**
 * A color typed by hand, as the `#rrggbb` a native color input holds, or null
 * when it is not one.
 *
 * Accepts hex with or without `#` (`#E1B99D`, `e1b99d`, short `#abc` expanded
 * to `#aabbcc`), `rgb(225, 185, 157)` and a bare `225, 185, 157`. Channels must
 * be whole numbers from 0 to 255.
 */
export function parseColor(input: string): string | null {
  const text = input.trim()

  const hex = HEX.exec(text)
  if (hex) {
    const digits = hex[1].length === 3 ? [...hex[1]].map((d) => d + d).join('') : hex[1]
    return `#${digits.toLowerCase()}`
  }

  const rgb = RGB.exec(text)
  if (rgb) {
    const channels = rgb.slice(1).filter((c) => c !== undefined).map(Number)
    if (channels.some((c) => c > 255)) return null
    return `#${channels.map((c) => c.toString(16).padStart(2, '0')).join('')}`
  }

  return null
}
