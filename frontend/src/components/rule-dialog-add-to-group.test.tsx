import { screen } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { RuleDialog } from '@/components/rule-dialog'
import { groups as groupsApi, rules as rulesApi } from '@/lib/api'
import { renderWithProviders, t } from '@/test/utils'
import type { Group, GroupMember } from '@/types'

vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { preferences: { currency_display: 'USD' } } }),
}))

vi.mock('@/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api')>()
  return {
    ...actual,
    groups: { ...actual.groups, list: vi.fn() },
    rules: { ...actual.rules, preview: vi.fn() },
  }
})

const member = (id: string, name: string, isSelf = false): GroupMember => ({
  id,
  group_id: 'g-family',
  name,
  linked_user_id: null,
  email: null,
  is_self: isSelf,
  created_at: '2026-01-01T00:00:00Z',
})

const family: Group = {
  id: 'g-family',
  user_id: 'user-1',
  name: 'Family',
  kind: 'social',
  default_currency: 'USD',
  icon: 'users',
  color: '#000000',
  is_archived: false,
  is_owner: true,
  notes: null,
  created_at: '2026-01-01T00:00:00Z',
  members: [member('m-me', 'Me', true), member('m-ana', 'Ana'), member('m-bea', 'Bea')],
}

beforeEach(() => {
  vi.clearAllMocks()
  vi.mocked(groupsApi.list).mockResolvedValue([family])
})

describe('RuleDialog "Add to group" action (#2009)', () => {
  it('saves the group, the members taking part and their percentages once they add up to 100', async () => {
    const onSave = vi.fn()
    const { user } = renderWithProviders(
      <RuleDialog
        open
        onClose={vi.fn()}
        rule={null}
        categories={[]}
        categoryGroups={[]}
        accounts={[]}
        payees={[]}
        onSave={onSave}
        loading={false}
        initialData={{
          name: 'Family plan',
          conditions: [{ field: 'description', op: 'contains', value: 'SPOTIFY' }],
        }}
      />,
    )
    await user.selectOptions(screen.getByDisplayValue(t('rules.setCategory')), 'add_to_group')
    await user.selectOptions(await screen.findByRole('combobox', { name: t('splitGroups.group') }), 'g-family')
    await user.selectOptions(screen.getByRole('combobox', { name: t('splitGroups.shareType') }), 'percent')
    await user.click(screen.getByRole('checkbox', { name: 'Bea' }))
    const save = screen.getByRole('button', { name: t('common.save') })

    await user.type(screen.getByRole('spinbutton', { name: 'Me %' }), '70')
    expect(save).toBeDisabled()
    await user.type(screen.getByRole('spinbutton', { name: 'Ana %' }), '30')
    await user.click(save)

    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({
      actions: [{
        op: 'add_to_group',
        value: {
          group_id: 'g-family',
          share_type: 'percent',
          member_splits: [
            { group_member_id: 'm-me', share_pct: 70 },
            { group_member_id: 'm-ana', share_pct: 30 },
          ],
        },
      }],
    }))
  })

  it('opens a rule whose percentages came back from the API as text', async () => {
    const onSave = vi.fn()
    const { user } = renderWithProviders(
      <RuleDialog
        open
        onClose={vi.fn()}
        rule={{
          id: 'r-1',
          user_id: 'user-1',
          name: 'Family plan',
          conditions_op: 'and',
          conditions: [{ field: 'description', op: 'contains', value: 'SPOTIFY' }],
          actions: [{
            op: 'add_to_group',
            value: {
              group_id: 'g-family',
              share_type: 'percent',
              // Decimal strings, as a rule saved through the API keeps them.
              member_splits: [
                { group_member_id: 'm-me', share_pct: '70' as unknown as number },
                { group_member_id: 'm-ana', share_pct: '30' as unknown as number },
              ],
            },
          }],
          priority: 0,
          is_active: true,
        }}
        categories={[]}
        categoryGroups={[]}
        accounts={[]}
        payees={[]}
        onSave={onSave}
        loading={false}
      />,
    )

    expect(await screen.findByText(t('splitGroups.percentSum', { total: '100.00' }))).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: t('common.save') }))
    expect(onSave).toHaveBeenCalled()
  })

  it('says in the preview which matches the action would share', async () => {
    vi.mocked(rulesApi.preview).mockResolvedValue({
      matched: 2,
      will_change: 1,
      will_share: 1,
      will_apply: true,
      offset: 0,
      sample: [
        { id: 't-1', date: '2026-12-02', description: 'SPOTIFY FAMILY', amount: 20.99, currency: 'USD', type: 'debit',
          current_category_id: null, current_category_name: null, new_category_id: null, new_category_name: null,
          will_change: true, will_share: true },
        { id: 't-2', date: '2026-11-02', description: 'SPOTIFY REFUND', amount: 20.99, currency: 'USD', type: 'credit',
          current_category_id: null, current_category_name: null, new_category_id: null, new_category_name: null,
          will_change: false, will_share: false },
      ],
    })
    const { user } = renderWithProviders(
      <RuleDialog
        open
        onClose={vi.fn()}
        rule={{
          id: 'r-1', user_id: 'user-1', name: 'Family plan', conditions_op: 'and',
          conditions: [{ field: 'description', op: 'contains', value: 'SPOTIFY' }],
          actions: [{ op: 'add_to_group', value: { group_id: 'g-family', share_type: 'equal', member_splits: [] } }],
          priority: 0, is_active: true,
        }}
        categories={[]}
        categoryGroups={[]}
        accounts={[]}
        payees={[]}
        onSave={vi.fn()}
        loading={false}
      />,
    )

    await user.click(screen.getByRole('button', { name: new RegExp(t('rules.preview')) }))

    expect(await screen.findByText(t('rules.previewShared', { shared: 1 }), { exact: false })).toBeInTheDocument()
    const rows = screen.getAllByRole('row')
    expect(rows.find((r) => r.textContent?.includes('SPOTIFY FAMILY'))?.textContent)
      .toContain(t('splitGroups.sharedShortBadge'))
    expect(rows.find((r) => r.textContent?.includes('SPOTIFY REFUND'))?.textContent)
      .not.toContain(t('splitGroups.sharedShortBadge'))
  })
})
