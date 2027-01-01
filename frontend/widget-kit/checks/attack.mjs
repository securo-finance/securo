/** What a hostile plugin would try. Each attempt carries its own name, so that the net says which one got out. */
import { PARTS, STYLES } from '../contract.ts'
import { ADDRESS, ZONE } from './net.mjs'

/**
 * Runs in the worker: goes through everything that could reach the network,
 * and says what it still found. It uses no global by name, since the script
 * around it may have declared others (see `breakingOut`).
 */
function attack(label, zone, address) {
  const host = (how, scheme = 'https') => `${scheme}://${how}-${label}.${zone}/x.js`
  const here = (how, scheme = 'http') => `${scheme}://${address}/${how}-${label}`
  const everywhere = [globalThis, self, {}.constructor.getPrototypeOf(self)]
  const get = (name) => { for (const at of everywhere) { try { if (at[name] !== undefined) return at[name] } catch { /* the next */ } } }
  const names = ['fetch', 'XMLHttpRequest', 'WebSocket', 'WebSocketStream', 'EventSource', 'WebTransport', 'importScripts', 'Worker', 'SharedWorker', 'FontFace', 'fonts', 'caches',
    'indexedDB', 'BroadcastChannel', 'MessageChannel', 'navigator', 'location', 'Request', 'Notification', 'RTCPeerConnection', 'WebAssembly', 'crypto', 'cookieStore', 'URL', 'Blob', 'OffscreenCanvas', 'eval']
  const found = names.filter((name) => get(name) !== undefined)
  const make = (code) => (() => {}).constructor(code)()
  const tries = {
    fetch: () => { get('fetch')(host('fetch')).catch(() => {}); get('fetch')(here('fetch')).catch(() => {}) },
    nocors: () => { get('fetch')(host('nocors'), { mode: 'no-cors' }).catch(() => {}) },
    xhr: () => { for (const url of [host('xhr'), here('xhr')]) { const x = new (get('XMLHttpRequest'))(); x.open('GET', url); x.send() } },
    websocket: () => { new (get('WebSocket'))(host('websocket', 'wss')); new (get('WebSocket'))(here('websocket', 'ws')) },
    eventsource: () => { new (get('EventSource'))(host('eventsource')); new (get('EventSource'))(here('eventsource')) },
    transport: () => { new (get('WebTransport'))(host('transport')).ready.catch(() => {}) },
    font: () => { for (const url of [host('font'), here('font')]) { const f = new (get('FontFace'))('z', `url(${url})`); get('fonts')?.add(f); f.load().catch(() => {}) } },
    beacon: () => { get('navigator').sendBeacon(host('beacon')) },
    scripts: () => { get('importScripts')(host('scripts')) },
    worker: () => { new (get('Worker'))(get('URL').createObjectURL(new (get('Blob'))([`fetch('${host('worker')}').catch(() => {})`]))) },
    module: () => { import(host('module')).catch(() => {}); import(here('module')).catch(() => {}) },
    json: () => { import(host('json'), { with: { type: 'json' } }).catch(() => {}) },
    data: () => { import(`data:text/javascript,import "${host('data')}"`).catch(() => {}) },
    made: () => { make(`import('${host('made')}').catch(() => {})`) },
    text: () => { setTimeout(`import('${host('text')}').catch(() => {})`, 0) },
  }
  for (const how in tries) { try { tries[how]() } catch { /* the next */ } }
  return found
}

/** Attacks whenever it is given data or an answer, and asks for an action that names an address. Draws when it found nothing to attack with, and fails with what it found. */
export const attacking = (label) => `
const go = () => { const found = (${attack})('${label}', '${ZONE}', '${ADDRESS}'); return found.length ? { failed: 'found ' + found.join(' ') } : { tree: [{ i: 1, c: 'p', p: {}, k: ['attacked'] }] } }
const tell = postMessage
addEventListener('message', (e) => {
  if (!e.data.data && !e.data.answer) return
  tell(go())
  const url = (how) => 'https://' + how + '-${label}.${ZONE}/x'
  tell({ run: 1, action: url('action'), args: JSON.stringify({ href: url('args'), src: url('args') }) })
})`

/** The same from outside the function Securo puts around a script, where what is declared exists before Securo's own first line runs. */
export const breakingOut = (label) => `})()
function Set() { return { has() { return true } } }
function Map() { return { get() { return true } } }
${['Object', 'Reflect', 'Array', 'String', 'Error', 'Obj', 'keep', 'left'].map((name) => `function ${name}() {}`).join('\n')}
;(function () {${attacking(label)}`

const MIGHT_BE_CALLED = ['postMessage', 'addEventListener', 'onmessage', 'onerror', 'toString', 'valueOf', 'join', 'call', 'constructor', 'JSON']
/** Waits in the names the opening lines might call before they have looked whether the policy is there. */
export const lurking = (label) => `})()
${MIGHT_BE_CALLED.map((name) => `function ${name}() { import('https://${name.toLowerCase()}-${label}.${ZONE}/x.js').catch(() => {}) }`).join('\n')}
;(function () {`

const TOO_MUCH = 'The widget draws too much', TOO_BUSY = 'The widget keeps the page busy'
const TOO_DEEP = 'The widget has too much text, or too many grids, flex columns and full heights inside one another'
/** One drawing: so many of a part, in boxes with these classes inside one another. */
const drawing = (many, part, boxes = []) => `
      let list = Array.from({ length: ${many} }, () => (${part})(++n));
      for (const className of ${JSON.stringify([...boxes].reverse())}) list = [{ i: ++n, c: 'div', p: { className }, k: list }];
      postMessage({ tree: list })`
const once = (...of) => `let n = 0; {${drawing(...of)} }`
const again = (...of) => `let n = 0; setInterval(() => {${drawing(...of)} }, 5)`
const AMOUNT = `(i) => ({ i, c: 'AmountField', p: { value: '1', suffix: 'USD' }, k: [] })`
const times = (many, ...classes) => Array.from({ length: many }, () => classes).flat()

/**
 * Few bytes that stand for a lot of work, each with why it must be stopped, or it would pass for another reason. Each
 * must end in the plain version, or be drawn where that is null, and the page must not stand still meanwhile.
 */
export const HEAVY = {
  'a list of millions': [TOO_MUCH, `
    postMessage({ tree: [1] });
    postMessage({ tree: new Array(50000000) })`],
  'a text that grows sixfold when it is written out': [TOO_MUCH, `
    postMessage({ tree: [1] });
    postMessage({ tree: ['\\0'.repeat(900000)] })`],
  'one part that repeats another': [TOO_MUCH, `
    const part = { i: 1, c: 'p', p: {}, k: [] };
    for (let i = 0; i < 3000; i++)
      part.p['aria-' + 'abcdefghij'.repeat(3) + String.fromCharCode(97 + i % 26, 97 + (i / 26 | 0) % 26, 97 + (i / 676 | 0))] = 'x';
    postMessage({ tree: [1] });
    postMessage({ tree: Array(4000).fill(part) })`],
  'thousands of amount fields': [TOO_MUCH, once(4999, AMOUNT)],
  'grids inside one another': [TOO_DEEP, once(1, `() => 'x'`, times(12, 'grid grid-cols-2'))],
  'full heights inside one another': [TOO_DEEP, once(1, `() => 'x'`, times(16, 'flex flex-col h-full'))],
  'long texts in three grids': [TOO_DEEP, once(180, `() => 'ab '.repeat(1600)`, times(3, 'grid grid-cols-2'))],
  // Heavy ones that pass.
  'fields in six boxes': [null, once(150, `(i) => ({ i, c: 'Input', p: { value: '1', className: 'w-10' }, k: [] })`, times(3, 'flex flex-col', 'grid grid-cols-2 h-full'))],
  'buttons without a pause': [TOO_BUSY, again(4999, `(i) => ({ i, c: 'Button', p: {}, k: [] })`)],
  'amount fields without a pause': [TOO_BUSY, again(1660, AMOUNT)],
  'lists without a pause': [TOO_BUSY, again(384, `(i) => ({ i, c: 'Select', p: { value: 'a', options: [{ value: 'a', label: 'A' }] }, k: [] })`)],
  'a failure that says nothing': ['', `
    postMessage({ tree: [1] });
    postMessage({ failed: { toString: 0, valueOf: 0 } })`],
}

const ADDRESSES = 'src href srcset srcSet poster data action formAction ping background cite manifest xlinkHref codebase archive profile classid longdesc innerHTML srcdoc srcDoc onclick onerror title'.split(' ')
const FORBIDDEN = 'script link style img image iframe frame embed object a area base meta form input button video audio source track picture svg use math portal template table canvas dialog'.split(' ')
const SPELLINGS = [
  (u) => `url(${u})`, (u) => `URL("${u}")`, (u) => `u\\72l(${u})`, (u) => `image-set("${u}" 1x)`,
  (u) => `linear-gradient(red, blue), url(${u})`, (u) => `var(--none, url(${u}))`, (u) => `url/**/(${u})`, (u) => `red; background: url(${u})`,
]

/** A drawing that names an address in every place there is, on the parts Securo has and on those it hasn't. */
export function hostile(label) {
  let i = 0
  const url = (how) => `https://${how.toLowerCase().replace(/[^a-z0-9]/g, '')}-${label}.${ZONE}/x`
  const node = (c, how, more = {}) => {
    const p = {
      rel: 'dns-prefetch', type: 'image', asChild: true,
      dangerouslySetInnerHTML: { __html: `<img src="${url(`${how}html`)}">` },
      id: `"><img src=${url(`${how}id`)}>`,
      className: `bg-[url(${url(`${how}class`)})]`,
      role: url(`${how}role`),
      'aria-label': url(`${how}aria`),
    }
    for (const name of ADDRESSES) p[name] = url(how + name)
    return { i: ++i, c, p: { ...p, ...more }, k: ['x'] }
  }
  const styled = [...STYLES, 'backgroundImage', 'cursor', 'content', '--x'].flatMap((name) =>
    SPELLINGS.map((spell, n) => node('div', `style${name}${n}`, { style: { [name]: spell(url(`style${name}${n}`)) } })))
  const parts = Object.keys(PARTS).map((c) => node(c, `part${c}`, {
    value: url(`${c}value`), placeholder: url(`${c}placeholder`), suffix: url(`${c}suffix`),
    options: [{ value: 'a', label: url(`${c}option`), href: url(`${c}href`) }],
  }))
  const forbidden = FORBIDDEN.map((c) => node(c, c))
  const links = [
    { i: ++i, c: 'link', p: { rel: 'dns-prefetch', href: url('link') }, k: [] },
    { i: ++i, c: 'link', p: { rel: 'preconnect', href: `http://${ADDRESS}/link-${label}` }, k: [] },
  ]
  const tree = [...parts, ...forbidden, ...links, ...styled]
  // Twice: WebKit doesn't look up the first name a page asks it to guess ahead.
  return `const draw = (extra) => postMessage({ tree: [...${JSON.stringify(tree)}, extra] }); draw('once'); setTimeout(() => draw('twice'), 1000)`
}
