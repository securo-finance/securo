import { roundHalfUp } from '@/lib/format'
import type { LoanAmortization, LoanRatePeriod, LoanReadjustment } from '@/types'

const PAYOFF_TOLERANCE = 1.0
const MAX_PROJECTION_MONTHS = 1200

export type PastPaymentsStopReason = 'payment_below_interest' | 'no_due_dates' | null

export interface PastLoanPaymentsPreviewInput {
  startingBalance: number
  balanceDate: string
  today: string
  originalAmount: number
  interestRate: number
  ratePeriod: LoanRatePeriod
  termMonths: number
  firstPaymentDate: string
  amortization: LoanAmortization
  readjustments?: LoanReadjustment[]
  payerMode: 'none' | 'create' | 'existing'
  payerBalanceDate?: string | null
}

export interface PastLoanPaymentsPreview {
  totalCount: number
  expenseCount: number
  expenseTotal: number
  principalOnlyCount: number
  principalOnlyTotal: number
  stopReason: PastPaymentsStopReason
}

interface ScheduleInstallment {
  number: number
  dueDate: string
  payment: number
  interest: number
  principal: number
  balance: number
  readjustments: LoanReadjustment[]
  contractAmountBefore: number
  balanceBefore: number
}

function cents(value: number): number {
  return roundHalfUp(value, 2) ?? Math.round(value * 100) / 100
}

function addCents(a: number, b: number): number {
  return Math.round((a + b) * 100) / 100
}

function subCents(a: number, b: number): number {
  return Math.round((a - b) * 100) / 100
}

function parseIsoDate(iso: string): [number, number, number] | null {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(iso)
  if (!match) return null
  return [Number(match[1]), Number(match[2]), Number(match[3])]
}

function addMonths(startIso: string, months: number): string {
  const parts = parseIsoDate(startIso)
  if (!parts) return startIso
  const [year, month, day] = parts
  const monthIndex = month - 1 + months
  const newYear = year + Math.floor(monthIndex / 12)
  const newMonth = (((monthIndex % 12) + 12) % 12) + 1
  const maxDay = new Date(Date.UTC(newYear, newMonth, 0)).getUTCDate()
  const newDay = Math.min(day, maxDay)
  return `${String(newYear).padStart(4, '0')}-${String(newMonth).padStart(2, '0')}-${String(newDay).padStart(2, '0')}`
}

function monthlyRate(ratePercent: number, ratePeriod: LoanRatePeriod): number {
  const rate = ratePercent / 100
  if (ratePeriod === 'monthly') return rate
  if (ratePeriod === 'yearly_nominal') return rate / 12
  return (1 + rate) ** (1 / 12) - 1
}

function readjustmentFactor(readjustments: readonly LoanReadjustment[]): number {
  let factor = 1
  for (const r of readjustments) {
    factor *= 1 + r.percent / 100
  }
  return factor
}

function buildSchedule(params: {
  principal: number
  rate: number
  termMonths: number
  firstPaymentDate: string
  method: LoanAmortization
  readjustments: readonly LoanReadjustment[]
}): ScheduleInstallment[] {
  const { principal, rate, termMonths, firstPaymentDate, method } = params
  const pending = [...params.readjustments].sort((a, b) => a.date.localeCompare(b.date))

  let fixedPayment = 0
  let fixedPrincipal = 0
  if (method === 'price') {
    fixedPayment =
      rate === 0
        ? cents(principal / termMonths)
        : cents((principal * rate) / (1 - (1 + rate) ** -termMonths))
  } else {
    fixedPrincipal = cents(principal / termMonths)
  }

  const schedule: ScheduleInstallment[] = []
  let balance = principal

  for (let number = 1; number <= termMonths; number += 1) {
    const dueDate = addMonths(firstPaymentDate, number - 1)
    const applied: LoanReadjustment[] = []
    while (pending.length > 0 && pending[0].date <= dueDate) {
      applied.push(pending.shift()!)
    }
    const factor = readjustmentFactor(applied)
    const amountBefore = method === 'price' ? fixedPayment : fixedPrincipal
    const balanceBefore = cents(balance)
    if (factor !== 1) {
      balance = cents(balance * factor)
      if (method === 'price') {
        fixedPayment = cents(fixedPayment * factor)
      } else {
        fixedPrincipal = cents(fixedPrincipal * factor)
      }
    }
    const interest = cents(balance * rate)
    let principalPart: number
    if (number === termMonths) {
      principalPart = balance
    } else if (method === 'price') {
      principalPart = subCents(fixedPayment, interest)
    } else {
      principalPart = fixedPrincipal
    }
    balance = subCents(balance, principalPart)
    schedule.push({
      number,
      dueDate,
      payment: addCents(interest, principalPart),
      interest,
      principal: principalPart,
      balance: cents(balance),
      readjustments: applied,
      contractAmountBefore: amountBefore,
      balanceBefore,
    })
  }
  return schedule
}

function lastRounding(
  schedule: ScheduleInstallment[],
  cutoff: string,
  method: LoanAmortization,
  rate: number,
): number {
  const allReadjustments = schedule.flatMap((row) => row.readjustments)
  const inForce = allReadjustments.filter((r) => r.date <= cutoff)
  const effective =
    inForce.length < allReadjustments.length
      ? buildSchedule({
          principal: schedule[0].balanceBefore,
          rate,
          termMonths: schedule.length,
          firstPaymentDate: schedule[0].dueDate,
          method,
          readjustments: inForce,
        })
      : schedule
  const last = effective[effective.length - 1]
  const regular = cents(last.contractAmountBefore * readjustmentFactor(last.readjustments))
  return subCents(method === 'price' ? last.payment : last.principal, regular)
}

function nextPaymentAtBalance(
  installment: ScheduleInstallment,
  contractAmount: number,
  actualBalance: number,
  method: LoanAmortization,
  rate: number,
  payoffTolerance = PAYOFF_TOLERANCE,
): ScheduleInstallment | null {
  const interest = cents(actualBalance * rate)
  let principal: number
  if (method === 'price') {
    principal = Math.min(subCents(contractAmount, interest), actualBalance)
    if (principal <= 0) return null
  } else {
    principal = Math.min(contractAmount, actualBalance)
  }
  if (subCents(actualBalance, principal) <= payoffTolerance) {
    principal = actualBalance
  }
  return {
    ...installment,
    payment: addCents(interest, principal),
    interest,
    principal,
    balance: cents(subCents(actualBalance, principal)),
  }
}

/**
 * Mirrors backend `loan_schedule.project_payments_between` and the paying-account
 * split in `account_service._generate_past_loan_payments` so the user can see how
 * many historical payments will be created (and why 0 would be created) before saving.
 */
export function previewPastLoanPayments(
  input: PastLoanPaymentsPreviewInput,
): PastLoanPaymentsPreview {
  const empty = (stopReason: PastPaymentsStopReason): PastLoanPaymentsPreview => ({
    totalCount: 0,
    expenseCount: 0,
    expenseTotal: 0,
    principalOnlyCount: 0,
    principalOnlyTotal: 0,
    stopReason,
  })

  if (
    input.startingBalance <= 0
    || input.originalAmount <= 0
    || !Number.isInteger(input.termMonths)
    || input.termMonths < 1
    || !parseIsoDate(input.balanceDate)
    || !parseIsoDate(input.today)
    || !parseIsoDate(input.firstPaymentDate)
    || input.balanceDate >= input.today
  ) {
    return empty('no_due_dates')
  }

  const rate = monthlyRate(input.interestRate, input.ratePeriod)
  const schedule = buildSchedule({
    principal: input.originalAmount,
    rate,
    termMonths: input.termMonths,
    firstPaymentDate: input.firstPaymentDate,
    method: input.amortization,
    readjustments: input.readjustments ?? [],
  })
  if (schedule.length === 0) return empty('no_due_dates')

  let start = schedule.filter((row) => row.dueDate <= input.balanceDate).length
  if (start >= schedule.length) {
    const [bY, bM] = parseIsoDate(input.balanceDate)!
    const [fY, fM] = parseIsoDate(schedule[0].dueDate)!
    const monthsAhead = (bY - fY) * 12 + (bM - fM)
    start = Math.max(start, monthsAhead)
    while (addMonths(schedule[0].dueDate, start) <= input.balanceDate) {
      start += 1
    }
  }

  const last = schedule[schedule.length - 1]
  const firstDue = addMonths(schedule[0].dueDate, start)
  if (firstDue > input.today) return empty('no_due_dates')

  const firstTolerance = Math.max(
    PAYOFF_TOLERANCE,
    lastRounding(schedule, firstDue, input.amortization, rate),
  )
  const laterTolerance = Math.max(
    PAYOFF_TOLERANCE,
    lastRounding(schedule, last.dueDate, input.amortization, rate),
  )

  const rows: ScheduleInstallment[] = []
  let balance = input.startingBalance
  let stoppedBelowInterest = false

  for (let index = start; index < start + MAX_PROJECTION_MONTHS; index += 1) {
    const dueDate = addMonths(schedule[0].dueDate, index)
    if (dueDate > input.today) break

    let template: ScheduleInstallment
    if (index < schedule.length) {
      template = schedule[index]
      const ahead =
        index === start
          ? template.readjustments.filter((r) => r.date > input.balanceDate)
          : template.readjustments
      const factor = readjustmentFactor(ahead)
      if (factor !== 1) {
        balance = cents(balance * factor)
      }
    } else {
      template = {
        ...last,
        number: index + 1,
        dueDate,
        readjustments: [],
        contractAmountBefore: cents(
          last.contractAmountBefore * readjustmentFactor(last.readjustments),
        ),
      }
    }

    const amount = cents(
      template.contractAmountBefore * readjustmentFactor(template.readjustments),
    )
    const tolerance = index === start ? firstTolerance : laterTolerance
    const row = nextPaymentAtBalance(
      template,
      amount,
      balance,
      input.amortization,
      rate,
      tolerance,
    )
    if (row === null) {
      stoppedBelowInterest = true
      break
    }
    rows.push(row)
    balance = row.balance
    if (balance <= 0) break
  }

  let expenseCount = 0
  let expenseTotal = 0
  let principalOnlyCount = 0
  let principalOnlyTotal = 0

  for (const row of rows) {
    const postsToPayer =
      input.payerMode === 'create'
      || (input.payerMode === 'existing'
        && (!input.payerBalanceDate || row.dueDate > input.payerBalanceDate))
    if (postsToPayer) {
      if (row.payment <= 0) continue
      expenseCount += 1
      expenseTotal = addCents(expenseTotal, row.payment)
    } else {
      if (row.principal <= 0) continue
      principalOnlyCount += 1
      principalOnlyTotal = addCents(principalOnlyTotal, row.principal)
    }
  }

  const totalCount = expenseCount + principalOnlyCount
  const stopReason: PastPaymentsStopReason = stoppedBelowInterest
    ? 'payment_below_interest'
    : totalCount === 0
      ? 'no_due_dates'
      : null

  return {
    totalCount,
    expenseCount,
    expenseTotal,
    principalOnlyCount,
    principalOnlyTotal,
    stopReason,
  }
}

