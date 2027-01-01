/**
 * The form. What someone types goes to `action` in price_check.py when they
 * press Check or Enter, or pick another account, and the answer comes back.
 *
 * Written without JSX, so this file is what ships and there is no build step.
 */
const { React, run, start, ui, useSecuro } = Securo
const { useRef, useState } = React
const h = React.createElement

const WORDS = {
  en: {
    price: 'It costs', account: 'I pay from', check: 'Check', checking: 'Checking…', type: 'Type a price first.',
    left: (price, left, account) => `After ${price} you have ${left} left in ${account}.`,
    short: (price, missing, account) => `For ${price} you are ${missing} short in ${account}.`,
  },
  pt: {
    price: 'Custa', account: 'Pago com', check: 'Ver', checking: 'Calculando…', type: 'Digite um preço primeiro.',
    left: (price, left, account) => `Depois de ${price}, sobram ${left} em ${account}.`,
    short: (price, missing, account) => `Para ${price}, faltam ${missing} em ${account}.`,
  },
}

function Check({ data }) {
  const { format, lang, parseAmount } = useSecuro()
  const words = lang.startsWith('pt') ? WORDS.pt : WORDS.en
  const [text, setText] = useState('')
  const [picked, setPicked] = useState(null)
  const [busy, setBusy] = useState(false)
  // The last answer, or why there is none.
  const [said, setSaid] = useState(null)
  const latest = useRef(0)
  const account = data.accounts.find(({ id }) => id === picked) ?? data.accounts[0]

  async function check(from) {
    // Whatever comes back for an earlier check no longer counts.
    const turn = ++latest.current
    const price = parseAmount(text)
    if (price === null) {
      setBusy(false)
      return setSaid({ problem: words.type })
    }
    // Before anything else, so that the second click of a double click finds the button off.
    setBusy(true)
    let answer
    try {
      answer = await run('check', { account: from, price })
    } catch (error) {
      // Written for the reader, by price_check.py or by Securo. What they typed stays.
      answer = { problem: error.message }
    }
    // Another account was picked meanwhile: that answer is the one to show.
    if (turn !== latest.current) return
    setBusy(false)
    setSaid(answer)
  }
  function pay(from) {
    setPicked(from)
    if (text) void check(from)
  }
  function sentence({ price, left, currency, account: name }) {
    const money = (amount) => format.currency(Math.abs(Number(amount)), currency)
    return (Number(left) < 0 ? words.short : words.left)(money(price), money(left), name)
  }

  return h('div', { className: 'space-y-3' },
    h('div', { className: 'space-y-1.5' },
      h(ui.Label, { htmlFor: 'price' }, words.price),
      h(ui.AmountField, { id: 'price', className: 'w-full', suffix: account.currency, value: text, placeholder: '0', onChange: setText, onEnter: () => void check(account.id) })),
    h('div', { className: 'space-y-1.5' },
      h(ui.Label, { htmlFor: 'account' }, words.account),
      h(ui.Select, { id: 'account', className: 'w-full', value: account.id, onValueChange: pay, options: data.accounts.map(({ id, name }) => ({ value: id, label: name })) })),
    h(ui.Button, { className: 'w-full', disabled: busy, onClick: () => void check(account.id) }, busy ? words.checking : words.check),
    h('p', { role: 'status', className: `text-sm ${said?.problem ? 'text-destructive' : 'font-medium'}` }, said && (said.problem ?? sentence(said))))
}

start((data) => h(Check, { data }))
