import type { LucideIcon } from 'lucide-react'
import { Landmark, PiggyBank, Target, Upload, Users, Wallet } from 'lucide-react'
import type { ModuleId } from '@/lib/modules'
import type { GettingStartedProgress } from '@/types'

export interface GettingStartedStep {
  /** The words to show, when they differ from the step's own (`key`). */
  labelKey?: string
  key: string
  icon: LucideIcon
  to: string
  /** History state for the page it opens (the bank step opens the connection). */
  state?: Record<string, unknown>
  done: boolean
  /** Not counted to finish: a bank connection or a second person is a choice. */
  optional?: boolean
}

export interface GettingStartedContext {
  progress: GettingStartedProgress
  /** What the person said they want first; brings the matching steps forward. */
  intents?: string[]
  /** Who the workspace is for: a couple or family gets the invite early. */
  audience?: string
  /** More than one person spends for this business: the team gets invited. */
  team?: boolean
  /** Where the person said their numbers come from (`accounts`: a bank). */
  numbers?: string
  hasModule: (id: ModuleId) => boolean
  canManage: boolean
  bankProviders: boolean
}

/** The steps that apply to this workspace, in the order they make sense. */
export function gettingStartedSteps({
  progress,
  hasModule,
  canManage,
  bankProviders,
  intents = [],
  audience,
  team = false,
  numbers,
}: GettingStartedContext): GettingStartedStep[] {
  const steps: GettingStartedStep[] = []
  // Who chose their bank gets it first and required. Its accounts come with
  // the connection, so adding them by hand (next to the wallet every
  // workspace starts with) is not asked of them.
  const viaBank = numbers === 'accounts' && hasModule('accounts') && bankProviders
  if (viaBank) {
    steps.push({ key: 'bank', icon: Landmark, to: '/accounts', state: { connectBank: true }, done: progress.bank_connection })
  } else if (hasModule('accounts')) {
    steps.push({ key: 'accounts', icon: Wallet, to: '/accounts', done: progress.accounts })
  }
  if (hasModule('import') || hasModule('transactions')) {
    steps.push({
      key: 'transactions',
      icon: Upload,
      to: hasModule('import') ? '/import' : '/transactions',
      done: progress.transactions,
    })
  }
  if (!viaBank && hasModule('accounts') && bankProviders) {
    steps.push({ key: 'bank', icon: Landmark, to: '/accounts', state: { connectBank: true }, done: progress.bank_connection, optional: true })
  }
  if (hasModule('budgets')) {
    steps.push({ key: 'budget', icon: PiggyBank, to: '/budgets', done: progress.budget })
  }
  if (hasModule('goals')) {
    steps.push({ key: 'goal', icon: Target, to: '/goals', done: progress.goal })
  }
  if (canManage) {
    // For a couple or a team, sharing is the point, not an extra: worded for
    // them and no longer optional.
    const invitee = audience === 'couple' ? 'sharePartner' : team ? 'shareTeam' : undefined
    steps.push({
      key: 'share',
      labelKey: invitee,
      icon: Users,
      to: '/workspace/settings',
      done: progress.shared,
      optional: !invitee,
    })
  }
  // The data steps stay first: nothing else shows a number of theirs. After
  // them, what the person asked for comes before the rest.
  const wanted = new Set([...intents.flatMap((i) => INTENT_STEPS[i] ?? []), ...(audience === 'couple' || team ? ['share'] : [])])
  const lead = steps.filter((s) => s.key === 'accounts' || s.key === 'transactions' || (viaBank && s.key === 'bank'))
  const rest = steps.filter((s) => !lead.includes(s))
  return [...lead, ...rest.filter((s) => wanted.has(s.key)), ...rest.filter((s) => !wanted.has(s.key))]
}

/** The steps each intent of the first-run conversation brings forward. */
const INTENT_STEPS: Record<string, string[]> = {
  debt: ['budget'],
  spending: ['budget'],
  reserve: ['goal'],
  dream: ['goal'],
  investments: ['goal'],
  household: ['share'],
  separate_money: ['bank'],
  cash_flow: ['bank'],
  get_paid: ['bank'],
  expenses: ['share', 'budget'],
}
