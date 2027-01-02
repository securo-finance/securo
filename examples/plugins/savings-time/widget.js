/**
 * The calculator. It runs in the reader's browser, in a locked worker: it has
 * React and Securo's components, but no page, no session and no network.
 * Saving goes through the plugin's code on the server (`save` in
 * savings_time.py), which keeps the plan for everyone in the workspace.
 *
 * Written without JSX, so this file is what ships and there is no build step.
 */
const { React, run, start, ui, useSecuro } = Securo
const { useState } = React
const h = React.createElement

const WORDS = {
  en: {
    lang: 'en', goal: 'I want to have', have: 'I already have', monthly: 'I save each month', growth: 'It grows each year by', reset: 'Start again',
    save: 'Save for everyone', saving: 'Saving…', saved: 'Saved. Everyone in this workspace now starts from this plan.',
    viewOnly: 'Only people who can edit this workspace can save a plan.',
    stale: 'Someone saved a new plan while you were changing this one. Start again to see it.',
    time: 'You get there in', now: 'You are already there.', never: 'That takes more than 100 years.', type: 'Type how much you want to have.',
    year: ['year', 'years'], month: ['month', 'months'], and: 'and',
    when: (month, saved, earned) => `In ${month}: ${saved} saved and ${earned} of growth.`,
  },
  pt: {
    lang: 'pt', goal: 'Quero ter', have: 'Já tenho', monthly: 'Guardo por mês', growth: 'Rende por ano', reset: 'Recomeçar',
    save: 'Salvar para todos', saving: 'Salvando…', saved: 'Salvo. Todos neste espaço de trabalho agora começam deste plano.',
    viewOnly: 'Só quem pode editar este espaço de trabalho pode salvar um plano.',
    stale: 'Alguém salvou um plano novo enquanto você mudava este. Recomece para vê-lo.',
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

/** "1 year and 8 months" */
function spell(months, words) {
  return [[Math.floor(months / 12), words.year], [months % 12, words.month]]
    .filter(([count]) => count > 0)
    .map(([count, [one, many]]) => `${count} ${count === 1 ? one : many}`)
    .join(` ${words.and} `)
}

/** How long it takes, and what of it was saved. `answer` is what `reach` found. */
function Answer({ answer, today, words }) {
  const { format } = useSecuro()
  if (!answer) return h('p', { className: 'text-sm font-medium' }, words.never)
  if (answer.months === 0) return h('p', { className: 'text-sm font-medium' }, words.now)

  const day = new Date(`${today}T00:00`)
  // In the language of the sentence around it, which may not be the reader's: `format.date` would write it in theirs.
  const month = new Intl.DateTimeFormat(words.lang, { month: 'long', year: 'numeric' }).format(new Date(day.getFullYear(), day.getMonth() + answer.months, 1))
  return h(React.Fragment, null,
    h('p', { className: 'text-sm text-muted-foreground' }, words.time),
    h('p', { className: 'text-2xl font-bold' }, spell(answer.months, words)),
    h('p', { className: 'text-sm text-muted-foreground' }, words.when(month, format.currency(answer.saved), format.currency(answer.total - answer.saved))))
}

/** A field with its label above it. */
const labelled = (id, label, field) => h('div', { className: 'space-y-1.5' }, h(ui.Label, { htmlFor: id }, label), field)

function Calculator({ data }) {
  const { canSave, currency, format, lang, parseAmount } = useSecuro()
  const words = lang.startsWith('pt') ? WORDS.pt : WORDS.en
  // Only what the person changed: the rest follows `data`, which is the saved plan.
  const [typed, setTyped] = useState({})
  // The version of the plan those changes started from, and the only one they are saved over: `data` moves on when
  // someone saves meanwhile, in this tab or another.
  const [from, setFrom] = useState(undefined)
  // After a save, the version it went over, until Securo hands the widget the plan just saved, with a new one: mostly
  // before the answer, later when the views are slow. Till then the fields show what was saved, and wait.
  const [savedOver, setSavedOver] = useState(undefined)
  const [saving, setSaving] = useState(false)
  const [said, setSaid] = useState(null)
  const set = (name) => (value) => {
    setTyped((before) => ({ ...before, [name]: value }))
    setFrom((before) => (before === undefined ? data.version : before))
    setSaid(null)
  }
  const startAgain = () => {
    setTyped({})
    setFrom(undefined)
    setSavedOver(undefined)
    setSaid(null)
  }
  // The saved plan came, with its new version: the fields follow `data` again. Set while drawing, so the draft and the
  // new plan are never drawn side by side.
  if (savedOver !== undefined && data.version !== savedOver) {
    setTyped({})
    setFrom(undefined)
    setSavedOver(undefined)
  }
  const goalText = typed.goal ?? format.number(data.goal)
  const haveText = typed.have ?? (data.have ? format.number(data.have) : '')
  const growth = typed.growth ?? String(data.growth)

  const goal = parseAmount(goalText)
  const have = parseAmount(haveText) ?? 0
  const step = goal > 0 ? stepOf(goal) : null
  const steps = Number(typed.steps ?? Math.round(data.monthly / stepOf(data.goal)))
  const monthly = step && steps * step
  const answer = step && reach(goal, have, monthly, Number(growth))
  const changed = Object.keys(typed).length > 0
  const waiting = saving || savedOver !== undefined
  // Someone saved while these changes were made: they would go over a plan the person hasn't seen. Not while this
  // widget's own save runs or its plan is on the way.
  const stale = changed && !waiting && from !== data.version

  async function save() {
    // Off before anything is asked: the second click of a double click does nothing, and the fields wait too.
    setSaving(true)
    try {
      // If someone saved since, Securo saves nothing and says so.
      await run('save', { version: from, plan: { goal, have, monthly, growth: Number(growth) } })
      setSavedOver(from)
      setSaid({ text: words.saved })
    } catch (error) {
      setSaid({ text: error.message, failed: true })
    }
    setSaving(false)
  }

  return h('div', { className: 'space-y-4' },
    h('div', { className: 'grid gap-3 sm:grid-cols-2' },
      labelled('goal', words.goal,
        h(ui.AmountField, { id: 'goal', className: 'w-full', suffix: currency, value: goalText, 'aria-invalid': step === null, disabled: waiting, onChange: set('goal') })),
      labelled('have', words.have,
        h(ui.AmountField, { id: 'have', className: 'w-full', suffix: currency, value: haveText, placeholder: '0', disabled: waiting, onChange: set('have') }))),
    h('div', { className: 'space-y-1.5' },
      h('div', { className: 'flex items-baseline justify-between gap-3' },
        h(ui.Label, { htmlFor: 'monthly' }, words.monthly),
        h('span', { className: 'text-sm font-semibold tabular-nums' }, step ? format.currency(monthly) : '–')),
      h(ui.Slider, { id: 'monthly', min: 1, max: STEPS, value: steps, disabled: !step || waiting, 'aria-valuetext': step ? format.currency(monthly) : undefined, onChange: set('steps') })),
    h('div', { className: 'flex flex-wrap items-end justify-between gap-3' },
      labelled('growth', words.growth,
        h(ui.Select, { id: 'growth', value: growth, disabled: waiting, onValueChange: set('growth'), options: [0, 2, 4, 6, 8, 10].map((rate) => ({ value: String(rate), label: format.percent(rate, 0) })) })),
      h('div', { className: 'flex flex-wrap gap-2' },
        h(ui.Button, { variant: 'outline', disabled: !changed || saving, onClick: startAgain }, words.reset),
        h(ui.Button, { disabled: !canSave || !changed || !step || waiting || stale, onClick: save }, saving ? words.saving : words.save))),
    h('div', { className: 'rounded-lg bg-muted/50 p-4', role: 'status' },
      step ? h(Answer, { answer, today: data.today, words }) : h('p', { className: 'text-sm text-muted-foreground' }, words.type)),
    // Read out when it changes, as the answer above is. What Securo said of the last save comes first: after "no
    // answer", the newer plan may be this person's own.
    h('p', { className: (said ? said.failed : stale) ? 'text-sm text-destructive' : 'text-sm text-muted-foreground', 'aria-live': 'polite' },
      said ? said.text : stale ? words.stale : canSave ? '' : words.viewOnly))
}

start((data) => h(Calculator, { data }))
