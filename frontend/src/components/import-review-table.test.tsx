/**
 * A long description truncates in the import review instead of pushing the
 * amount and the category out of the box, and the box itself scrolls sideways.
 */
import { screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import { ImportReviewTable } from '@/components/import-review-table'
import { renderWithProviders } from '@/test/utils'
import type { ImportReviewTransaction } from '@/types'

const longDescription = 'CARD PURCHASE 303-1588213-6475504 '.repeat(12).trim()

function renderTable() {
  return renderWithProviders(
    <ImportReviewTable
      transactions={[
        { _id: 'row-1', date: '2026-10-08', description: longDescription, amount: 24.99, type: 'debit', excluded: false } as ImportReviewTransaction,
      ]}
      categories={[]}
      groups={[]}
      userCurrency="USD"
      locale="en-US"
      dateLocale="en-US"
      searchQuery=""
      filterCategoryIds={[]}
      filterUncategorized={false}
      statusFilter="all"
      currentPage={1}
      onToggleExcluded={vi.fn()}
      onToggleAllFiltered={vi.fn()}
      onChangeCategory={vi.fn()}
      onSearchChange={vi.fn()}
      onCategoryIdsChange={vi.fn()}
      onUncategorizedChange={vi.fn()}
      onStatusFilterChange={vi.fn()}
      onPageChange={vi.fn()}
    />,
  )
}

describe('ImportReviewTable', () => {
  it('truncates a long description and shows it in full in a hint, also from the keyboard', async () => {
    const { user } = renderTable()

    const description = screen.getByText(longDescription)
    // jsdom has no layout, so this pins the classes that cap the column.
    expect(description).toHaveClass('truncate')
    expect(description.closest('td')).toHaveClass('max-w-0')

    // Bounded: without the hint the description never takes focus.
    for (let i = 0; i < 20 && document.activeElement !== description; i++) await user.tab()
    expect(description).toHaveFocus()
    expect(await screen.findByRole('tooltip')).toHaveTextContent(longDescription)
  })

  it('shows a cut description in full on a tap, where hints do not open, and cuts it again on the next', async () => {
    const { user } = renderTable()
    const description = screen.getByRole('button', { name: longDescription })
    expect(description).toHaveAttribute('aria-expanded', 'false')
    expect(description).toHaveClass('max-sm:min-h-11')

    await user.pointer({ keys: '[TouchA]', target: description })
    expect(description).toHaveAttribute('aria-expanded', 'true')
    expect(description).toHaveClass('whitespace-normal')
    expect(description).not.toHaveClass('truncate')

    await user.pointer({ keys: '[TouchA]', target: description })
    expect(description).toHaveAttribute('aria-expanded', 'false')
    expect(description).toHaveClass('truncate')
  })

  it.each(['{Enter}', ' '])('opens and cuts a description with the key "%s"', async (key) => {
    const { user } = renderTable()
    const description = screen.getByRole('button', { name: longDescription })
    description.focus()

    await user.keyboard(key)
    expect(description).toHaveAttribute('aria-expanded', 'true')
    await user.keyboard(key)
    expect(description).toHaveAttribute('aria-expanded', 'false')
  })

  it('keeps the horizontal scroll bar on the box, not below the last row', () => {
    renderTable()

    const container = screen.getByRole('table').parentElement!
    expect(container).toHaveAttribute('data-slot', 'table-container')
    expect(container.parentElement).toHaveClass('overflow-auto', '[&>[data-slot=table-container]]:overflow-visible')
  })
})
