import type { ElementType } from 'react'
import { Building2, PiggyBank, CreditCard, TrendingUp, Wallet, Landmark } from 'lucide-react'
import type { AccountType } from '@/types'

// Account-type → icon/color, the fallback shown when an account has no bank
// logo (manual accounts, and connected accounts whose provider exposes none).
export const ACCOUNT_TYPE_CONFIG: Record<
  AccountType,
  // `darkColor` is for the icon drawn straight on a dark card, without the light tile.
  { icon: ElementType; color: string; darkColor: string; bg: string; label: string }
> = {
  checking:    { icon: Building2,   color: 'text-indigo-600', darkColor: 'dark:text-indigo-400',  bg: 'bg-indigo-100',  label: 'accounts.typeChecking' },
  savings:     { icon: PiggyBank,   color: 'text-emerald-600', darkColor: 'dark:text-emerald-400', bg: 'bg-emerald-100', label: 'accounts.typeSavings' },
  credit_card: { icon: CreditCard,  color: 'text-violet-600', darkColor: 'dark:text-violet-400',  bg: 'bg-violet-100',  label: 'accounts.typeCreditCard' },
  loan:        { icon: Landmark,    color: 'text-rose-600', darkColor: 'dark:text-rose-400',    bg: 'bg-rose-100',    label: 'accounts.typeLoan' },
  investment:  { icon: TrendingUp,  color: 'text-amber-600', darkColor: 'dark:text-amber-400',   bg: 'bg-amber-100',   label: 'accounts.typeInvestment' },
  wallet:      { icon: Wallet,      color: 'text-rose-600', darkColor: 'dark:text-rose-400',    bg: 'bg-rose-100',    label: 'accounts.typeWallet' },
}

export function getAccountTypeConfig(type: string) {
  return ACCOUNT_TYPE_CONFIG[type as AccountType] ?? ACCOUNT_TYPE_CONFIG.checking
}
