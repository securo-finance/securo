/**
 * How much a script may have drawn.
 *
 * Firefox and Safari draw a widget on the page's own thread: until it is done
 * nothing in Securo moves, and nothing can stop it halfway. So a drawing that
 * would take long is refused before it starts. `checks/use.mjs` draws some of
 * the heaviest that pass, and some that must not.
 */
import { isPart, type Sent } from './contract'

const MAX_PARTS = 5000
const MAX_DEPTH = 20
/** Parts and every ten letters of a text, each counted as often as a browser may lay it out. */
const MAX_LAYOUTS = 10_000
/** Longer texts are cut. */
export const MAX_TEXT = 5000
/** So are longer attributes, such as a class or a label for screen readers. */
export const MAX_PROP_TEXT = 1000
export const MAX_OPTIONS = 500

/** What is around a part: how deep it is, whether it is directly in a costly box, and how often it is laid out. */
export interface Around { depth: number; inCostly: boolean; times: number }
/** Below one, since the first few boxes inside one another cost next to nothing. */
export const NOTHING: Around = { depth: 0, inCostly: false, times: 1 / 32 }

/** Whether a part has such a class, once it is cut as it will be drawn. */
const has = ({ p: { className } }: Sent, name: RegExp) => typeof className === 'string' && name.test(className.slice(0, MAX_PROP_TEXT))
const isGrid = (part: Sent) => has(part, /(^|[\s:])grid(\s|$)/)
/** Whether its height depends on what is around it. */
function isTall(part: Sent) {
  const { height } = (part.p.style ?? {}) as { height?: unknown }
  return has(part, /(^|[\s:])(min-)?h-full(\s|$)/) || (typeof height === 'string' && !/^[\d.]+(px|r?em)$/.test(height))
}
/** What takes the most time: a grid with columns, and one or a tall box that lines up the texts in it. */
const isCostly = (part: Sent) =>
  (isGrid(part) && has(part, /(^|[\s:])grid-cols-/)) || ((isGrid(part) || isTall(part)) && has(part, /(^|[\s:])items-baseline(\s|$)/))
/**
 * How often what is inside a box is laid out. Safari does it again and again, and boxes inside one another multiply:
 * with twelve grids the page would never come back. The numbers come from timing hundreds of pairs of boxes in WebKit,
 * and thousands of random ones in WebKit and Firefox.
 */
function timesIn(part: Sent, { inCostly, times }: Around) {
  // One costly box directly in another multiplies from the first on.
  if (isCostly(part)) return 4 * (inCostly ? Math.max(1, times) : times)
  return isGrid(part) || isTall(part) || has(part, /(^|[\s:])flex-col(\s|$)/) ? 2.5 * times : times
}

/** How many letters of it are drawn: a text, what stands in a field, or what a closed list shows. */
function lettersDrawn(node: unknown) {
  if (typeof node === 'string') return Math.min(MAX_TEXT, node.length)
  if (!isPart(node)) return 0
  const { value, placeholder, options } = node.p
  let texts = [value, placeholder]
  if (node.c === 'Select') {
    // More than one option may have the value, and all of them show.
    const chosen = Array.isArray(options) && typeof value !== 'object' ? options.slice(0, MAX_OPTIONS).filter((option) => option?.value === String(value)) : []
    texts = [placeholder, ...chosen.map(({ label }) => label)]
  }
  return texts.reduce((sum: number, text) => sum + (typeof text === 'string' ? Math.min(MAX_TEXT, text.length) : 0), 0)
}

/** Adds up one drawing, and says what is around whatever a part has inside. */
export function counter() {
  let parts = 0, layouts = 0
  return (node: unknown, around: Around): Around => {
    const part = isPart(node) ? node : null
    const times = part ? timesIn(part, around) : around.times
    parts += 1
    layouts += Math.max(1, around.times) + Math.max(1, times) * lettersDrawn(node) / 10
    // A list is some twelve parts, and has its options ready while it is closed.
    if (part?.c === 'Select') parts += 11 + (Array.isArray(part.p.options) ? Math.min(MAX_OPTIONS, part.p.options.length) : 0)
    // An amount field is three, and laid out again to fit its suffix, which adds up inside other boxes.
    if (part?.c === 'AmountField') { parts += 2; layouts += Math.max(2, 20 * times) }
    if (parts > MAX_PARTS || around.depth >= MAX_DEPTH) throw new Error('The widget draws too much')
    if (layouts > MAX_LAYOUTS) throw new Error('The widget has too much text, or too many grids, flex columns and full heights inside one another')
    return { depth: around.depth + 1, inCostly: !!part && isCostly(part), times }
  }
}
