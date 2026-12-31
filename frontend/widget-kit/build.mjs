/** Builds what a custom widget needs, as text files the page fetches: the two frames in one document, and the library. */
import { createHash } from 'node:crypto'
import { chownSync, mkdirSync, readFileSync, statSync, writeFileSync } from 'node:fs'
import path from 'node:path'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'
import { build } from 'vite'

const here = import.meta.dirname
const out = path.join(here, '../src/widget-kit')

/** `frame.css` inside the app's own stylesheet: the same tokens and base, scanning only what a widget can draw. */
const styles = {
  name: 'widget-styles',
  enforce: 'pre',
  load(id) {
    if (!id.endsWith('widget-kit/frame.css')) return
    const app = readFileSync(path.join(here, '../src/index.css'), 'utf8')
      .replace(/^@import url\(.*\n/, '')
      .replace('@import "tailwindcss";', '@import "tailwindcss" source(none);')
    const at = app.indexOf('@custom-variant')
    if (at < 0 || app.includes('@import url') || !app.includes('source(none)')) throw new Error('src/index.css no longer starts as the widget kit expects')
    return app.slice(0, at) + readFileSync(id, 'utf8') + app.slice(at)
  },
}

/** Securo loads its font from Google, which a widget's frame can't: it carries the same font. */
const RANGES = {
  latin: 'U+0000-00FF,U+0131,U+0152-0153,U+02BB-02BC,U+02C6,U+02DA,U+02DC,U+2000-206F,U+20AC,U+2122,U+2191,U+2193,U+2212,U+2215,U+FEFF,U+FFFD',
  'latin-ext': 'U+0100-02BA,U+02BD-02C5,U+02C7-02CC,U+02CE-02D7,U+02DD-02FF,U+1D00-1DBF,U+1E00-1E9F,U+1EF2-1EFF,U+20A0-20AB,U+20AD-20C0',
}
const fonts = Object.entries(RANGES).map(([name, range]) => {
  const file = readFileSync(path.join(here, `../node_modules/@fontsource-variable/geist/files/geist-${name}-wght-normal.woff2`))
  return `@font-face{font-family:Geist;font-weight:100 900;src:url(data:font/woff2;base64,${file.toString('base64')}) format('woff2');unicode-range:${range}}`
}).join('')

async function bundle(entry, plugins = []) {
  const result = await build({
    root: here, configFile: false, logLevel: 'error', plugins,
    define: { 'process.env.NODE_ENV': '"production"' },
    resolve: { alias: { '@': path.join(here, '../src') } },
    build: { write: false, lib: { entry: path.join(here, entry), formats: ['iife'], name: 'kit', fileName: () => 'kit.js', cssFileName: 'kit' } },
  })
  const files = [result].flat()[0].output
  return { js: files.find((f) => f.type === 'chunk').code, css: String(files.find((f) => f.fileName.endsWith('.css'))?.source ?? '') }
}

const attribute = (text) => text.replace(/&/g, '&amp;').replace(/"/g, '&quot;')
// An HTML parser rewrites these before it hashes the script, and no hash would match.
const inScript = (code) => code.replace(/<\/script/gi, '<\\/script').replace(/<!--/g, '<\\!--').replace(/\0/g, '\\x00').replace(/\r/g, '\\r')

/** The document with both frames. A check builds it with one wall missing: `extra` swaps a file, `locked` is the policy. */
export async function buildFrame({ extra = [], locked = true } = {}) {
  const frame = await bundle('frame.tsx', [...extra, styles, react(), tailwindcss()])
  const code = inScript(frame.js)
  // The second wall (ADR 0112). It holds for both frames and the worker, which take it from the document they are made in.
  const policy = [
    "default-src 'none'", `script-src 'sha256-${createHash('sha256').update(code).digest('base64')}'`, 'worker-src blob:',
    "style-src 'unsafe-inline'", 'font-src data:', "form-action 'none'", "base-uri 'none'",
  ].join('; ')
  const meta = locked ? `<meta http-equiv="Content-Security-Policy" content="${policy}">` : ''
  const inner = `<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width"><style>${fonts}${frame.css}</style></head><body><div id="securo"></div><script>${code}</script></body></html>`
  return `<!doctype html><html><head><meta charset="utf-8">${meta}</head><body style="margin:0;height:100vh;overflow:hidden"><iframe role="presentation" sandbox="allow-scripts" style="border:0;width:100%;height:100%;display:block" srcdoc="${attribute(inner)}"></iframe></body></html>`
}

if (import.meta.main ?? process.argv[1] === import.meta.filename) {
  const [frame, library] = await Promise.all([buildFrame(), bundle('securo-ui.ts')])
  mkdirSync(out, { recursive: true })
  const files = { 'frame.txt': frame, 'securo-ui-1.txt': library.js }
  for (const [name, text] of Object.entries(files)) writeFileSync(path.join(out, name), text)
  // The development container runs as root in your folder: the files go to whoever owns that.
  const { uid, gid } = statSync(path.join(here, '../src'))
  if (process.getuid?.() === 0) for (const file of ['', ...Object.keys(files)]) chownSync(path.join(out, file), uid, gid)
}
