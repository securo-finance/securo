import { describe, expect, it } from 'vitest'
import { previewPastLoanPayments } from './loan-payments-preview'

describe('previewPastLoanPayments', () => {
  it('counts principal-only payments when no paying account is selected', () => {
    const result = previewPastLoanPayments({
      startingBalance: 1200,
      balanceDate: '2026-01-01',
      today: '2026-03-20',
      originalAmount: 1200,
      interestRate: 0,
      ratePeriod: 'monthly',
      termMonths: 12,
      firstPaymentDate: '2026-01-10',
      amortization: 'sac',
      payerMode: 'none',
    })

    expect(result).toEqual({
      totalCount: 3,
      expenseCount: 0,
      expenseTotal: 0,
      principalOnlyCount: 3,
      principalOnlyTotal: 300,
      stopReason: null,
    })
  })

  it('counts full interest + principal expenses when creating a new paying account', () => {
    const result = previewPastLoanPayments({
      startingBalance: 12000,
      balanceDate: '2026-01-01',
      today: '2026-03-20',
      originalAmount: 12000,
      interestRate: 1,
      ratePeriod: 'monthly',
      termMonths: 12,
      firstPaymentDate: '2026-01-10',
      amortization: 'price',
      payerMode: 'create',
    })

    expect(result.totalCount).toBe(3)
    expect(result.expenseCount).toBe(3)
    expect(result.expenseTotal).toBe(3198.57)
    expect(result.principalOnlyCount).toBe(0)
    expect(result.principalOnlyTotal).toBe(0)
    expect(result.stopReason).toBeNull()
  })

  it('splits earlier installments to principal-only when an existing paying account opened later', () => {
    const result = previewPastLoanPayments({
      startingBalance: 1200,
      balanceDate: '2026-01-01',
      today: '2026-03-20',
      originalAmount: 1200,
      interestRate: 0,
      ratePeriod: 'monthly',
      termMonths: 12,
      firstPaymentDate: '2026-01-10',
      amortization: 'sac',
      payerMode: 'existing',
      payerBalanceDate: '2026-02-10',
    })

    expect(result).toEqual({
      totalCount: 3,
      expenseCount: 1,
      expenseTotal: 100,
      principalOnlyCount: 2,
      principalOnlyTotal: 200,
      stopReason: null,
    })
  })

  it('reports 0 payments and payment_below_interest when debt exceeds what the contract payment covers', () => {
    const result = previewPastLoanPayments({
      startingBalance: 100000,
      balanceDate: '2026-01-01',
      today: '2026-03-20',
      originalAmount: 10000,
      interestRate: 1,
      ratePeriod: 'monthly',
      termMonths: 12,
      firstPaymentDate: '2026-01-10',
      amortization: 'price',
      payerMode: 'create',
    })

    expect(result).toEqual({
      totalCount: 0,
      expenseCount: 0,
      expenseTotal: 0,
      principalOnlyCount: 0,
      principalOnlyTotal: 0,
      stopReason: 'payment_below_interest',
    })
  })

  it('reports 0 payments and no_due_dates when the first installment is after today', () => {
    const result = previewPastLoanPayments({
      startingBalance: 12000,
      balanceDate: '2026-01-01',
      today: '2026-03-20',
      originalAmount: 12000,
      interestRate: 1,
      ratePeriod: 'monthly',
      termMonths: 12,
      firstPaymentDate: '2026-04-10',
      amortization: 'price',
      payerMode: 'create',
    })

    expect(result).toEqual({
      totalCount: 0,
      expenseCount: 0,
      expenseTotal: 0,
      principalOnlyCount: 0,
      principalOnlyTotal: 0,
      stopReason: 'no_due_dates',
    })
  })

  it('advances past-term installments strictly after balanceDate', () => {
    const result = previewPastLoanPayments({
      startingBalance: 250,
      balanceDate: '2026-11-01',
      today: '2026-12-27',
      originalAmount: 1200,
      interestRate: 0,
      ratePeriod: 'monthly',
      termMonths: 12,
      firstPaymentDate: '2025-01-10',
      amortization: 'sac',
      payerMode: 'none',
    })

    expect(result).toEqual({
      totalCount: 2,
      expenseCount: 0,
      expenseTotal: 0,
      principalOnlyCount: 2,
      principalOnlyTotal: 200,
      stopReason: null,
    })
  })

  it('applies readjustments dated after balanceDate', () => {
    const result = previewPastLoanPayments({
      startingBalance: 1200,
      balanceDate: '2026-01-01',
      today: '2026-02-20',
      originalAmount: 1200,
      interestRate: 0,
      ratePeriod: 'monthly',
      termMonths: 12,
      firstPaymentDate: '2026-01-10',
      amortization: 'sac',
      readjustments: [{ date: '2026-02-01', percent: 10 }],
      payerMode: 'create',
    })

    expect(result).toEqual({
      totalCount: 2,
      expenseCount: 2,
      expenseTotal: 210,
      principalOnlyCount: 0,
      principalOnlyTotal: 0,
      stopReason: null,
    })
  })
})
