/**
 * A widget in real browsers, where jsdom can't tell: typing, the caret, the
 * keyboard's place, lists at the edge, and scripts that hang or flood.
 *
 *   frontend/widget-kit/checks/run.sh use.mjs
 */
import { HEAVY } from './attack.mjs'
import { frame, inEveryEngine, LIBRARY, sleep, widget } from './browsers.mjs'

const document = frame('whole')
const open = (context, script) => widget(context, { document, libraries: [LIBRARY], script })
/** Playwright now and then loses sight of the inner frame, though it is on the screen: then another tab. */
async function drawn(context, script) {
  for (let left = 3; ; left--) {
    const it = await open(context, script)
    await it.says(['drawn'])
    if (!left || await it.inside.locator('#securo > *').first().waitFor({ timeout: 3000 }).then(() => true, () => false)) return it
    await it.page.close()
  }
}
const PRE = 'const { React, start, ui, useSecuro } = Securo, h = React.createElement, { useState } = React;'

const FIELDS = `${PRE}
const group = (text) => text.replace(/\\D/g, '').replace(/\\B(?=(\\d{3})+$)/g, ',')
function Fields() {
  const [amount, setAmount] = useState(''), [name, setName] = useState(''), [plain, setPlain] = useState(''), [pick, setPick] = useState('b'), [at, setAt] = useState('5')
  return h('div', { className: 'space-y-2' },
    h(ui.AmountField, { id: 'amount', className: 'w-40', suffix: 'USD', value: amount, onChange: (text) => setAmount(group(text)) }),
    h(ui.Input, { id: 'upper', value: name, onChange: (text) => setName(text.toUpperCase()) }),
    h(ui.Input, { id: 'plain', value: plain, onChange: setPlain }),
    h(ui.Slider, { id: 'slider', 'aria-label': 'Slider', value: at, onChange: setAt }),
    h('p', { id: 'at' }, at),
    h(ui.Select, { id: 'pick', 'aria-label': 'Pick', value: pick, onValueChange: setPick, options: [...'abcdefghij'].map((value) => ({ value, label: 'Option ' + value })) }))
}
start(() => h(Fields))`

const failed = await inEveryEngine(async ({ context, must }) => {
  const same = (got, wanted, what) => must(JSON.stringify(got) === JSON.stringify(wanted), `${what}: ${JSON.stringify(got)}, not ${JSON.stringify(wanted)}`)

  async function typing() {
    const { page, inside } = await drawn(context, FIELDS)
    const value = (id) => inside.locator(`#${id}`).inputValue()
    const caret = (id) => inside.locator(`#${id}`).evaluate((el) => el.selectionStart)
    const key = async (...keys) => { for (const each of keys) await page.keyboard.press(each) }
    await inside.locator('#amount').click()
    await page.keyboard.type('1234567', { delay: 30 })
    await sleep(200)
    same([await value('amount'), await caret('amount')], ['1,234,567', 9], 'digits grouped by the script while typing')
    await inside.locator('#plain').click()
    await page.keyboard.type('The quick brown fox, àé', { delay: 0 })
    await sleep(300)
    same(await value('plain'), 'The quick brown fox, àé', 'typed as fast as it goes')
    await inside.locator('#upper').click()
    await page.keyboard.type('abcdef', { delay: 20 })
    await key('ArrowLeft', 'ArrowLeft')
    await page.keyboard.type('xy', { delay: 20 })
    await sleep(200)
    same([await value('upper'), await caret('upper')], ['ABCDXYEF', 6], 'typed in the middle of a text the script rewrites')
    // The keyboard alone, from one control to the next.
    await key('Tab', 'Tab', 'ArrowRight', 'ArrowRight', 'Tab')
    await sleep(200)
    same(await inside.locator('#at').innerText(), '7', 'a slider moved with the arrows')
    await key('Enter')
    // At the bottom of a low frame: it grows, and the list opens where all of it shows.
    await inside.getByRole('option', { name: 'Option c' }).waitFor()
    await sleep(300)
    const list = await inside.getByRole('listbox').boundingBox(), around = await page.locator('iframe').boundingBox()
    must(list.height > 200 && list.y >= around.y && list.y + list.height <= around.y + around.height, `a list has no room: ${JSON.stringify([list, around])}`)
    await key('ArrowDown', 'Enter')
    // Once the list has faded, which takes WebKit a second the first time.
    const back = () => inside.locator('body').evaluate(() => globalThis.document.activeElement.id)
    for (let i = 0; i < 40 && (await back()) !== 'pick'; i++) await sleep(100)
    same([await inside.locator('#pick').innerText(), await back()], ['Option c', 'pick'], 'an option picked with the keyboard, which then is back at the list')
    await key('Control+k')
    must((await page.evaluate(() => window.said)).some((m) => m.type === 'shortcut' && m.key === 'k'), "Securo's search shortcut isn't passed on")
  }

  async function focus() {
    // A list that opens a moment after it was asked for, while the person has gone on to type in Securo itself.
    const { page, inside } = await drawn(context, FIELDS)
    await page.evaluate(() => { const own = Object.assign(document.createElement('input'), { id: 'own' }); document.body.prepend(own) })
    await inside.locator('#pick').click()
    await page.locator('#own').click()
    await page.keyboard.type('mine', { delay: 80 })
    await sleep(300)
    same(await page.locator('#own').inputValue(), 'mine', 'typed in Securo while a list of the widget opens')
  }

  async function taken() {
    // The list's field goes while its list is open: the frame had grown for it.
    const { page, inside, said } = await drawn(context, `${PRE}
      function Gone() {
        const [on, set] = useState(true)
        React.useEffect(() => { setTimeout(() => set(false), 2500) }, [])
        return on ? h(ui.Select, { value: 'a', options: [...'abcdefgh'].map((value) => ({ value, label: value })) }) : h('p', null, 'gone')
      }
      start(() => h(Gone))`)
    await inside.getByRole('combobox').click()
    await inside.getByText('gone', { exact: true }).waitFor()
    await sleep(500)
    const heights = (await said()).filter((m) => m.type === 'height').map((m) => m.height)
    must(Math.max(...heights) > 200 && heights.at(-1) < 60, `the room for a list isn't given back: ${heights}`)
    await page.close()
  }

  async function off() {
    // A list that is switched off just after it was asked for, and one that is open by then.
    for (const wait of [20, 800]) {
      const { page, inside, send, said } = await drawn(context, `${PRE} start((data) => h(ui.Select, { value: 'a', disabled: !!data.off, options: [...'abcdefgh'].map((value) => ({ value, label: value })) }))`)
      await inside.getByRole('combobox').click()
      await sleep(wait)
      await send({ type: 'data', data: { off: true } })
      // Long enough for one that waits for room to come, and then for WebKit, whose first list takes two seconds to fade.
      await sleep(600)
      const gone = await inside.getByRole('listbox').waitFor({ state: 'detached', timeout: 6000 }).then(() => true, () => false)
      await send({ type: 'data', data: {} })
      await sleep(400)
      const heights = (await said()).filter((m) => m.type === 'height').map((m) => m.height)
      same([gone, await inside.getByRole('listbox').count(), heights.at(-1) < 60], [true, 0, true], `a list switched off ${wait} ms after the click: gone, still gone later, and its room given back (${heights})`)
      await page.close()
    }
  }

  async function others() {
    // The room is for the list that is open. Another one that is switched off, or taken away, leaves it alone.
    const { page, inside, send, said } = await drawn(context, `${PRE} start((data) => h('div', { className: 'flex gap-2' }, ...['one', 'two', 'three'].map((name) =>
      name === 'three' && data.now ? null : h(ui.Select, { key: name, 'aria-label': name, value: 'a', disabled: name === 'two' && !!data.now, options: [...'abcdefgh'].map((value) => ({ value, label: value })) }))))`)
    await inside.getByRole('combobox', { name: 'one' }).click()
    await inside.getByRole('listbox').waitFor()
    await send({ type: 'data', data: { now: true } })
    await sleep(1000)
    const heights = (await said()).filter((m) => m.type === 'height').map((m) => m.height)
    same([await inside.getByRole('listbox').count(), heights.at(-1) > 200], [1, true], `an open list while another is switched off and a third one goes (${heights})`)
    await page.close()
  }

  async function quick() {
    // Two lists asked for right after one another: only the second opens, and keeps its room when the first is switched off.
    for (const todo = ['left alone', 'switched off']; todo.length;) {
      const first = todo[0]
      const { page, inside, send, said } = await drawn(context, `${PRE} start((data) => h('div', { className: 'flex gap-2' }, ...['one', 'two'].map((name) =>
        h(ui.Select, { key: name, 'aria-label': name, value: 'a', disabled: name === 'one' && !!data.off, options: [...'abcdefgh'].map((value) => ({ value, label: name + value })) }))))`)
      const at = async (name) => { const { x, y } = await inside.getByRole('combobox', { name }).boundingBox(); return [x + 15, y + 15] }
      const one = await at('one'), two = await at('two')
      const from = Date.now()
      await page.mouse.click(...one)
      await sleep(40)
      await page.mouse.click(...two)
      // By then the first may be open, and the second press only closes it: this machine was too slow, so once more.
      if (Date.now() - from > 200) { await page.close(); continue }
      todo.shift()
      if (first === 'switched off') await send({ type: 'data', data: { off: true } })
      await sleep(1500)
      const lists = await inside.locator('[role=listbox][data-state=open]').allInnerTexts(), heights = (await said()).filter((m) => m.type === 'height').map((m) => m.height)
      same([lists.map((text) => text.slice(0, 4)), heights.at(-1) > 200], [['twoa'], true], `two lists clicked one after the other, the first ${first} (${heights})`)
      await page.close()
    }
  }

  async function again() {
    // A list asked for just after another one closed: before the room is given back, and while the page gets lower.
    const { page, inside } = await drawn(context, `${PRE} start(() => h('div', { className: 'flex gap-2' }, ...['one', 'two'].map((name) =>
      h(ui.Select, { key: name, 'aria-label': name, value: 'a', options: [...'abcdefgh'].map((value) => ({ value, label: value })) }))))`)
    const list = inside.locator('[role=listbox][data-state=open]')
    for (const pause of [50, 350]) {
      await inside.getByRole('combobox', { name: 'one' }).click()
      await list.waitFor()
      await sleep(500)
      await page.keyboard.press('Escape')
      await sleep(pause)
      await inside.getByRole('combobox', { name: 'two' }).click()
      await sleep(1300)
      must(await list.count() === 1, `a list asked for ${pause} ms after another one closed doesn't stay open`)
      await page.keyboard.press('Escape')
      await sleep(1500)
    }
    await page.close()
  }

  async function suffix() {
    // Its room fits it, also when the font comes after the first drawing, and when the page had hidden the widget meanwhile.
    const { page, inside, send } = await drawn(context, `${PRE} start((data) => h(ui.AmountField, { id: 'amount', className: 'w-40', suffix: data.suffix ?? 'USD', value: '25' }))`)
    const room = () => inside.locator('#amount').evaluate((input) => [parseFloat(input.style.paddingInlineEnd), input.nextElementSibling.offsetWidth + 18])
    const show = (on) => page.locator('iframe').evaluate((frame, display) => { frame.style.display = display }, on ? 'block' : 'none')
    await sleep(500)
    const first = await room()
    same(first[0], first[1], 'the room for a suffix')
    await show(false)
    await send({ type: 'data', data: { suffix: 'per month' } })
    await sleep(600)
    await show(true)
    await send({ type: 'seen', top: 0, bottom: 600, most: 600 })
    await sleep(400)
    const after = await room()
    must(after[0] === after[1] && after[1] > first[1], `the room for a suffix drawn while hidden: ${after}, before ${first}`)
    await page.close()
  }

  async function acting() {
    // An action follows something the person did in the widget, once for each (ADR 0116).
    const { page, inside, said, send } = await drawn(context, `${PRE} const { run } = Securo
      const many = (what) => { for (let i = 0; i < 27; i++) run(what).catch(() => {}) }
      function Ask() {
        const [text, set] = useState(''), [at, slide] = useState('5'), [answer, show] = useState(''), [busy, turn] = useState(false), [off, take] = useState(false)
        const once = React.useRef(0)
        React.useEffect(() => { many('opened') }, [])
        const ask = async () => { turn(true); show(await run('answered', { text })); turn(false) }
        return h('div', null,
          h(ui.Button, { id: 'many', onClick: () => many('clicked') }, 'Many'),
          [...'abcdefgh'].reduce((inside, name) => h(ui.Button, { onClick: () => many('nested') }, inside), h('span', { id: 'nested' }, 'Nested')),
          h(ui.Button, { id: 'outer', onClick: () => many('labelled') }, h(ui.Label, { id: 'label', htmlFor: 'inner' }, 'Labelled')),
          h(ui.Button, { id: 'inner', onClick: () => many('labelled') }, 'Inner'),
          h(ui.Button, { id: 'later', onClick: () => setTimeout(() => many('later'), 6500) }, 'Later'),
          h(ui.Button, { id: 'ask', disabled: busy, onClick: ask }, 'Ask'),
          h(ui.Input, { id: 'text', value: text, onChange: set, onEnter: () => many('entered'), onBlur: () => many('left') }),
          h(ui.Button, { id: 'take', onClick: () => setTimeout(() => take(true), 6500) }, 'Take'),
          h(ui.Input, { id: 'taken', value: '', disabled: off, onBlur: () => many('taken') }),
          h(ui.Slider, { id: 'slide', value: at, onChange: (value) => { slide(value); clearTimeout(once.current); once.current = setTimeout(() => run('slid').catch(() => {}), 200) } }),
          h('p', { id: 'answer' }, answer))
      }
      start(() => h(Ask))`)
    /** How often an action was asked for, and how often after something the person did. */
    const asked = async (action) => { const all = (await said()).filter((m) => m.type === 'run' && m.action === action); return [all.length, all.filter((m) => m.asked).length] }
    const el = (id) => inside.locator(`#${id}`)
    await sleep(300)
    same(await asked('opened'), [27, 0], 'actions by themselves, as the widget opens')
    await el('many').click()
    await sleep(200)
    same(await asked('clicked'), [27, 1], 'actions after one click')

    // However many buttons it goes through.
    await el('nested').click()
    await el('label').click()
    await sleep(200)
    same([(await asked('nested'))[1], (await asked('labelled'))[1]], [1, 1], 'actions after one click on buttons inside one another, and on a label')

    await el('text').click()
    await page.keyboard.press('Tab')
    await sleep(200)
    same(await asked('left'), [27, 0], 'actions after leaving a field as it was')
    await el('text').click()
    await page.keyboard.type('ab')
    await page.keyboard.press('Enter')
    await sleep(200)
    await page.keyboard.press('Tab')
    await sleep(200)
    same([await asked('entered'), await asked('left')], [[27, 3], [54, 1]], 'actions after two letters and Enter, and after leaving a field that was changed')

    // The script turns its button off at the first click: the second one of a double click asks for nothing.
    await el('ask').dblclick()
    await sleep(300)
    same(await asked('answered'), [1, 1], 'actions after a double click')
    const { id, args } = (await said()).find((m) => m.action === 'answered')
    same(JSON.parse(args), { text: 'ab' }, 'what an action takes along')
    await send({ type: 'answer', id, result: 'It is 42.' })
    await inside.getByText('It is 42.').waitFor()

    // A slider when it is pressed, and when it is let go after longer than browsers count someone as active.
    const { x, y, width, height } = await el('slide').boundingBox()
    await page.mouse.move(x + width * 0.3, y + height / 2)
    await page.mouse.down()
    await sleep(5400)
    await page.mouse.move(x + width * 0.6, y + height / 2, { steps: 4 })
    await page.mouse.up()
    await sleep(500)
    same(await asked('slid'), [2, 2], 'actions after a slider was held and released')

    // Too long after the click, and a field the script itself makes the person leave.
    await el('later').click()
    await el('take').click()
    await el('taken').click()
    await sleep(7000)
    same([await asked('later'), (await asked('taken'))[1]], [[27, 0], 0], 'actions long after a click, and after the script took a field away')
    await page.close()
  }

  async function stuck() {
    const { page, says } = await open(context, `${PRE} start(() => { const [on, set] = useState(false); if (on) for (;;); return h(ui.Button, { onClick: () => set(true) }, 'Hang') })`)
    await says(['drawn'])
    await page.mouse.click(30, 20)
    await page.evaluate(() => { window.ticks = 0; setInterval(() => window.ticks++, 50) })
    const from = Date.now(), { kind } = await says(['failed'], 15_000), took = Date.now() - from, ticks = await page.evaluate(() => window.ticks)
    must(kind === 'hung' && took > 3000, `a script that hangs: ${kind} after ${took} ms`)
    must(ticks > took / 50 / 2, `the page stood still while a script hung: ${ticks} ticks in ${took} ms`)
  }

  async function broken() {
    for (const [what, script, wanted] of [
      ['a script that throws', 'throw new Error("on purpose")', ['broken', 'on purpose']],
      ['a script that floods', 'for (let i = 0; i < 3000; i++) postMessage({ ack: i })', ['broken', 'too many messages']],
      ['a script that draws too much', 'postMessage({ tree: Array(6000).fill("x") })', ['broken', 'draws too much']],
      ['a script that never draws', '', ['hung', 'never drew']],
    ]) {
      const { kind, detail } = await (await open(context, script)).says(['failed'], 14_000)
      must(kind === wanted[0] && detail.includes(wanted[1]), `${what}: ${kind} ${detail}`)
    }
  }

  /** One at a time: it is the page's own time that counts. */
  async function heavy() {
    for (const [what, [why, script]] of Object.entries(HEAVY)) {
      const { page, says } = await open(context, script)
      await page.evaluate(() => {
        let most = 0, last = performance.now()
        window.stood = () => Math.max(most, performance.now() - last)
        setInterval(() => { most = window.stood(); last = performance.now() }, 20)
      })
      const said = await says(why === null ? ['drawn', 'failed'] : ['failed'], 12_000), stood = await page.evaluate(() => window.stood())
      must(said.detail === (why ?? undefined) && said.type !== 'nothing' && stood < 3500, `${what}: ${JSON.stringify(said)}, and the page stood still for ${Math.round(stood)} ms`)
      await page.close()
    }
  }

  // Only the tab in front has the keyboard, so these come before the others open theirs.
  await typing()
  await focus()
  await taken()
  await suffix()
  await off()
  await others()
  await quick()
  await again()
  await acting()
  await Promise.all([stuck(), broken()])
  await heavy()
})
process.exit(failed ? 1 : 0)
