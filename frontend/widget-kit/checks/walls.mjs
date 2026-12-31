/** Builds the frame as Securo ships it, and once without each of its three walls: `leaks.mjs` must tell them apart. */
import { mkdirSync, readFileSync, writeFileSync } from 'node:fs'
import path from 'node:path'
import { buildFrame } from '../bundle.mjs'

const out = path.join(import.meta.dirname, '.built')

/** Puts other code in the place of one of the kit's files. */
const swap = (file, change) => ({
  name: 'missing-wall',
  enforce: 'pre',
  load(id) {
    if (!id.endsWith(`widget-kit/${file}`)) return
    const own = readFileSync(id, 'utf8'), other = change(own)
    if (other === own) throw new Error(`${file} is not as this check expects it`)
    return other
  },
})

const FRAMES = {
  whole: {},
  // The worker keeps everything it comes with. It still sends text and answers "still there?", or the frame wouldn't listen.
  'without-opening-lines': {
    extra: [swap('prelude.ts', () => `export const PRELUDE = "var post=postMessage;postMessage=function(m){post(JSON.stringify(m))};addEventListener('message',function(e){if(e.data.ping)postMessage({pong:e.data.ping})});"`)],
  },
  // The policy is gone, and with it the opening lines' question whether it is there: or the script wouldn't start.
  'without-policy': { extra: [swap('prelude.ts', (own) => own.replace(/^const ASK_POLICY = .*$/m, "const ASK_POLICY = ''"))], locked: false },
  // Only the policy is gone. The widget must refuse to start.
  'without-policy-only': { locked: false },
  // Draws whatever a script names.
  'without-list': {
    extra: [swap('draw.tsx', () => `
      import { useEffect, useRef } from 'react'
      export const script = { tell() {}, heard: 0, locale: '' }
      export const checkClasses = () => {}
      export const fitSuffixes = () => {}
      const element = (node) => {
        if (typeof node !== 'object') return document.createTextNode(node)
        const el = document.createElement(node.c)
        for (const [name, value] of Object.entries(node.p)) try {
          if (name === 'style') for (const [k, v] of Object.entries(value)) el.style.setProperty(k, v)
          else if (name === 'dangerouslySetInnerHTML') el.innerHTML = value.__html
          else el.setAttribute(name, value)
        } catch {}
        el.append(...node.k.map(element))
        return el
      }
      export function Drawing({ tree }) {
        const box = useRef(null)
        useEffect(() => { box.current.replaceChildren(...tree.map((node) => { try { return element(node) } catch { return '' } })) })
        return <div ref={box} />
      }`)],
  },
}

mkdirSync(out, { recursive: true })
await Promise.all(Object.entries(FRAMES).map(async ([name, options]) => writeFileSync(path.join(out, `${name}.txt`), await buildFrame(options))))
