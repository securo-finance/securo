/**
 * The calculator. It runs in the reader's browser, in a locked worker: it has
 * React and Securo's components, but no page, no session and no network.
 *
 * Written without JSX, so this file is what ships and there is no build step.
 */
const { React, start, ui, useSecuro } = Securo
const { useState } = React
const h = React.createElement

const WORDS = {
  en: {
    goal: 'I want to have', have: 'I already have', monthly: 'I save each month', growth: 'It grows each year by', reset: 'Start again',
    time: 'You get there in', now: 'You are already there.', never: 'That takes more than 100 years.', type: 'Type how much you want to have.',
    year: ['year', 'years'], month: ['month', 'months'], and: 'and',
    when: (month, saved, earned) => `In ${month}: ${saved} saved and ${earned} of growth.`,
  },
  pt: {
    goal: 'Quero ter', have: 'Já tenho', monthly: 'Guardo por mês', growth: 'Rende por ano', reset: 'Recomeçar',
    time: 'Você chega lá em', now: 'Você já chegou lá.', never: 'Isso leva mais de 100 anos.', type: 'Digite quanto você quer ter.',
    year: ['ano', 'anos'], month: ['mês', 'meses'], and: 'e',
    when: (month, saved, earned) => `Em ${month}: ${saved} guardados e ${earned} de rendimento.`,
  },
}
/** How far the slider goes: 40 steps, each a round part of the goal (50 for 10,000). */
const STEPS = 40
const stepOf = (goal) => 10 ** Math.floor(Math.log10(goal)) / 200

/** The same sum as in savings_time.py. */
function reach(goal, have, monthly, growth) {
  let total = have
  for (let months = 0; months <= 1200; months++) {
    if (total >= goal) return { months, saved: have + months * monthly, total }
    total = total * (1 + growth / 1200) + monthly
  }
  return null
}

function Calculator({ data }) {
  const { currency, format, lang, parseAmount } = useSecuro()
  const words = lang.startsWith('pt') ? WORDS.pt : WORDS.en
  // Only what the person changed: the rest follows `data`.
  const [typed, setTyped] = useState({})
  const set = (name) => (value) => setTyped((before) => ({ ...before, [name]: value }))
  const goalText = typed.goal ?? format.number(data.goal)
  const haveText = typed.have ?? ''
  const growth = typed.growth ?? String(data.growth)

  const goal = parseAmount(goalText)
  const have = parseAmount(haveText) ?? 0
  const step = goal > 0 ? stepOf(goal) : null
  const steps = Number(typed.steps ?? Math.round(data.monthly / stepOf(data.goal)))
  const monthly = step && steps * step
  const answer = step && reach(goal, have, monthly, Number(growth))

  const spell = (months) =>
    [[Math.floor(months / 12), words.year], [months % 12, words.month]]
      .filter(([count]) => count > 0)
      .map(([count, [one, many]]) => `${count} ${count === 1 ? one : many}`)
      .join(` ${words.and} `)
  const month = (months) => {
    const day = new Date(`${data.today}T00:00`)
    return format.date(new Date(day.getFullYear(), day.getMonth() + months, 1), { month: 'long', year: 'numeric' })
  }

  return h('div', { className: 'space-y-4' },
    h('div', { className: 'grid gap-3 sm:grid-cols-2' },
      h('div', { className: 'space-y-1.5' },
        h(ui.Label, { htmlFor: 'goal' }, words.goal),
        h(ui.AmountField, { id: 'goal', className: 'w-full', suffix: currency, value: goalText, 'aria-invalid': step === null, onChange: set('goal') })),
      h('div', { className: 'space-y-1.5' },
        h(ui.Label, { htmlFor: 'have' }, words.have),
        h(ui.AmountField, { id: 'have', className: 'w-full', suffix: currency, value: haveText, placeholder: '0', onChange: set('have') }))),
    h('div', { className: 'space-y-1.5' },
      h('div', { className: 'flex items-baseline justify-between gap-3' },
        h(ui.Label, { htmlFor: 'monthly' }, words.monthly),
        h('span', { className: 'text-sm font-semibold tabular-nums' }, step ? format.currency(monthly) : '–')),
      h(ui.Slider, { id: 'monthly', min: 1, max: STEPS, value: steps, disabled: !step, 'aria-valuetext': step ? format.currency(monthly) : undefined, onChange: set('steps') })),
    h('div', { className: 'flex flex-wrap items-end justify-between gap-3' },
      h('div', { className: 'space-y-1.5' },
        h(ui.Label, { htmlFor: 'growth' }, words.growth),
        h(ui.Select, { id: 'growth', value: growth, onValueChange: set('growth'), options: [0, 2, 4, 6, 8, 10].map((rate) => ({ value: String(rate), label: format.percent(rate, 0) })) })),
      h(ui.Button, { variant: 'outline', disabled: Object.keys(typed).length === 0, onClick: () => setTyped({}) }, words.reset)),
    h('div', { className: 'rounded-lg bg-muted/50 p-4', role: 'status' },
      !step ? h('p', { className: 'text-sm text-muted-foreground' }, words.type)
      : !answer ? h('p', { className: 'text-sm font-medium' }, words.never)
      : answer.months === 0 ? h('p', { className: 'text-sm font-medium' }, words.now)
      : h(React.Fragment, null,
          h('p', { className: 'text-sm text-muted-foreground' }, words.time),
          h('p', { className: 'text-2xl font-bold' }, spell(answer.months)),
          h('p', { className: 'text-sm text-muted-foreground' }, words.when(month(answer.months), format.currency(answer.saved), format.currency(answer.total - answer.saved))))))
}

start((data) => h(Calculator, { data }))
