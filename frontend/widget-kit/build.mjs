/** Builds what a custom widget needs, as text files the page fetches: the two frames in one document, and the library. */
import { chownSync, mkdirSync, statSync, writeFileSync } from 'node:fs'
import path from 'node:path'
import { buildFrame, bundle } from './bundle.mjs'

const src = path.join(import.meta.dirname, '../src')
const out = path.join(src, 'widget-kit')

const [frame, library] = await Promise.all([buildFrame(), bundle('securo-ui.ts')])
const files = { 'frame.txt': frame, 'securo-ui-1.txt': library.js }
mkdirSync(out, { recursive: true })
for (const [name, text] of Object.entries(files)) writeFileSync(path.join(out, name), text)
// The development container runs as root in your folder: the files go to whoever owns that.
const { uid, gid } = statSync(src)
if (process.getuid?.() === 0) for (const file of ['', ...Object.keys(files)]) chownSync(path.join(out, file), uid, gid)
