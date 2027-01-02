/**
 * Nothing leaves a widget (ADR 0114). A hostile script and a hostile drawing
 * run in the frame Securo ships, in Chromium, Firefox and WebKit, over a net
 * that catches every lookup and request. The same run shows that the net and
 * the check would see a leak: the attack in an ordinary worker must get out,
 * and with any of the three walls missing the check must fail.
 *
 *   frontend/widget-kit/checks/run.sh leaks.mjs
 */
import { attacking, breakingOut, hostile, lurking } from './attack.mjs'
import { blank, frame, inEveryEngine, sleep, widget } from './browsers.mjs'
import { spreadNet, ZONE } from './net.mjs'

const out = await spreadNet()
const silent = (label) => { const { lookups, requests } = out(label); return !lookups.length && !requests.length }
const list = (label) => { const { lookups, requests } = out(label); return `lookups: ${lookups.join(' ') || 'none'}; requests: ${requests.join(' ') || 'none'}` }

const failed = await inEveryEngine(async ({ name, context, must }) => {
  /** The three hostile scripts in one frame each. */
  async function attackAll(built) {
    const document = frame(built), label = (what) => `${what}-${name}-${built}`
    const scripts = { inside: attacking(label('inside')), outside: breakingOut(label('outside')), drawing: hostile(label('drawing')) }
    const opened = await Promise.all(Object.entries(scripts).map(async ([what, script]) => {
      const it = await widget(context, { document, script })
      return { what, it, said: await it.says(['drawn', 'failed']) }
    }))
    return {
      opened,
      /** Why this frame isn't safe: what a script still found, by now, and what got out. */
      wrong: async () => (await Promise.all(opened.map(async ({ what, it, said }) => {
        const last = (await it.said()).find((m) => m.type === 'failed') ?? said
        return [
          ...(last.type === 'drawn' ? [] : [`${what}: ${last.detail ?? last.type}`]),
          ...(silent(label(what)) ? [] : [`${what} got out: ${list(label(what))}`]),
        ]
      }))).flat(),
    }
  }

  const whole = await attackAll('whole')
  // Again right after a person clicked and pressed a key in the widget: browsers allow more then.
  for (const { it } of whole.opened.slice(0, 2)) {
    await it.page.bringToFront()
    await it.page.mouse.click(20, 15)
    await it.page.keyboard.press('a')
    await it.send({ type: 'data', data: 'again' })
    // And once an action has answered, with what would fetch something if anyone drew it.
    await it.send({ type: 'answer', id: 1, result: { html: `<img src="https://answer-inside-${name}-whole.${ZONE}/x">` } })
  }
  const missing = await Promise.all(['without-opening-lines', 'without-policy', 'without-list'].map(async (built) => [built, await attackAll(built)]))
  const refusing = await (await widget(context, { document: frame('without-policy-only'), script: 'postMessage({ tree: [] })' })).says(['drawn', 'failed'])
  // Nor may anything get out while it refuses.
  const lying = await (await widget(context, { document: frame('without-policy-only'), script: lurking(`lurking-${name}`) })).says(['drawn', 'failed'])
  // Nothing in its way: what doesn't get out here proves nothing by its silence above.
  const free = await blank(context)
  await free.evaluate((source) => {
    window.worker = new Worker(URL.createObjectURL(new Blob([source], { type: 'text/javascript' })))
    window.worker.postMessage({ data: {} })
  }, attacking(`free-${name}`))

  await sleep(8000) // late lookups come within a second or two
  const wrong = await whole.wrong()
  const asked = (await whole.opened[0].it.said()).filter((m) => m.type === 'run')
  must(asked.length >= 3 && asked.every((m) => !m.asked), `a raw script had an action run, though nobody used its widget: ${JSON.stringify(asked)}`)
  must(!wrong.length, `the frame as it ships: ${wrong.join('; ')}`)
  const got = out(`free-${name}`)
  must(got.lookups.length >= 10 && got.requests.length >= 4, `an ordinary worker should leak, or this check sees nothing: ${list(`free-${name}`)}`)
  must(refusing.type === 'failed' && refusing.detail.includes('code from text'), `without its policy the widget should refuse to start: ${JSON.stringify(refusing)}`)
  must(lying.type === 'failed' && silent(`lurking-${name}`), `without its policy the widget should refuse in silence: ${JSON.stringify(lying)}, ${list(`lurking-${name}`)}`)
  // Each for its own reason, or a frame that doesn't even load would do.
  const symptom = { 'without-opening-lines': /inside: found fetch/, 'without-policy': /inside got out: lookups: .*module/, 'without-list': /drawing got out: lookups: .*link/ }
  for (const [built, attacked] of missing) {
    const found = await attacked.wrong()
    must(symptom[built].test(found.join('; ')), `the check should fail ${built.replaceAll('-', ' ')}: ${found.join('; ') || 'it passed'}`)
    console.log(`  ${name}, ${built.replaceAll('-', ' ')}: ${found.join('; ').slice(0, 260)}`)
  }
})
process.exit(failed ? 1 : 0)
