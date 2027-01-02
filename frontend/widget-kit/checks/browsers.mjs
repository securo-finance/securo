/** What the browser checks share: the browsers as people have them, and a page that holds a widget as Securo does. */
import { mkdtempSync, readFileSync } from 'node:fs'
import http from 'node:http'
import path from 'node:path'
import { chromium, firefox, webkit } from 'playwright-core'

export const sleep = (ms) => new Promise((done) => { setTimeout(done, ms) })
const here = import.meta.dirname
export const frame = (name) => readFileSync(path.join(here, '.built', `${name}.txt`), 'utf8')
export const LIBRARY = readFileSync(path.join(here, '../../src/widget-kit/securo-ui-1.txt'), 'utf8')

/**
 * The whole browser with a normal profile, and guessing ahead switched on. It
 * decides whether a check can see anything: Playwright's usual Chromium, the
 * headless shell, looks up no host a page only mentions, and would call a
 * leaking widget safe.
 */
const ENGINES = {
  chromium: [chromium, { channel: 'chromium' }],
  firefox: [firefox, { firefoxUserPrefs: { 'network.http.speculative-parallel-limit': 20, 'network.dns.disablePrefetch': false, 'network.dns.disablePrefetchFromHTTPS': false } }],
  webkit: [webkit, {}],
}

/** Runs a check in every engine at once. Gives how many failed, and says which. */
export async function inEveryEngine(check) {
  const results = await Promise.all(Object.entries(ENGINES).map(async ([name, [engine, own]]) => {
    const context = await engine.launchPersistentContext(mkdtempSync('/tmp/profile-'), { viewport: { width: 1000, height: 800 }, ...own })
    context.setDefaultTimeout(10_000)
    const failed = []
    try {
      await check({ name, context, must: (ok, what) => { if (!ok) failed.push(what) } })
    } catch (error) {
      failed.push(String(error.stack ?? error))
    }
    console.log(`${name} ${context.browser()?.version() ?? ''}: ${failed.length ? 'FAILED' : 'passed'}${failed.map((what) => `\n  - ${what}`).join('')}`)
    await Promise.race([context.close(), sleep(3000)])
    return failed.length
  }))
  return results.reduce((sum, n) => sum + n, 0)
}

/** An empty site of our own. On 127.0.0.1 a browser trusts it as it does https, and gives its workers more to take away. */
const site = http.createServer((_, answer) => { answer.setHeader('Content-Type', 'text/html; charset=utf-8'); answer.end('<!doctype html><title>check</title><body style="margin:0">') })
await new Promise((ready) => { site.listen(0, '127.0.0.1', ready) })
export async function blank(context) {
  const page = await context.newPage()
  await page.goto(`http://127.0.0.1:${site.address().port}/`)
  return page
}

export const READER = { lang: 'en', dir: 'ltr', locale: 'en-US', dateLocale: 'en-US', guessed: false, currency: 'USD', dark: false, colors: {} }

/** Opens a script in one of the frames, on an empty page. `document` is the frame's text. */
export async function widget(context, { document, script, libraries = [], data = {} }) {
  const page = await blank(context)
  await page.evaluate(({ document: text, start }) => {
    window.said = []
    const el = Object.assign(document.createElement('iframe'), { sandbox: 'allow-scripts', style: 'border:0;width:100%;height:600px;display:block' })
    window.send = (message) => el.contentWindow[0].postMessage(message, '*')
    addEventListener('message', ({ source, data: m }) => {
      if (source !== el.contentWindow[0]) return
      window.said.push(m)
      if (m.type === 'ready') window.send(start)
      // Taller at once, lower once it rests, as Securo's page does it.
      if (m.type === 'height') {
        clearTimeout(window.lower)
        const set = () => { el.style.height = `${m.height + 8}px` }
        if (m.height + 8 > el.clientHeight) set()
        else window.lower = setTimeout(set, 400)
      }
      if (m.type === 'where') window.send({ type: 'seen', top: 0, bottom: innerHeight, most: innerHeight })
    })
    el.srcdoc = text
    document.body.append(el)
  }, { document, start: { type: 'start', script, libraries, data, context: { reader: READER, tokens: {}, shortcuts: ['k'] } } })
  const said = () => page.evaluate(() => window.said)
  /** Waits until the frame says one of these. */
  const says = async (types, ms = 9000) => {
    for (const until = Date.now() + ms; Date.now() < until; await sleep(50)) {
      const message = (await said()).find((m) => types.includes(m.type))
      if (message) return message
    }
    return { type: 'nothing' }
  }
  return { page, said, says, send: (message) => page.evaluate((m) => window.send(m), message), inside: page.locator('iframe').contentFrame().locator('iframe').contentFrame() }
}
