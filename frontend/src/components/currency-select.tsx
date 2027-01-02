import { useMemo, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { CheckIcon, ChevronDownIcon } from 'lucide-react'

import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover'
import { Hint } from '@/components/ui/tooltip'
import { Command, CommandEmpty, CommandGroup, CommandInput, CommandItem, CommandList } from '@/components/ui/command'
import { CURRENCIES } from '@/lib/currencies'
import { cn, normalizeText } from '@/lib/utils'

interface CurrencyOption {
  code: string
  name?: string
  flag?: string
  symbol?: string
}

// Shared by setup, registration and recurring forms. The loaded currency
// catalogue can replace the bundled list without losing a saved currency.
interface CurrencySelectProps {
  value: string
  onChange: (code: string) => void
  id?: string
  className?: string
  options?: readonly CurrencyOption[]
  // Narrow triggers (an amount's currency) show only the code; the list
  // still names each currency.
  compact?: boolean
  disabled?: boolean
}

export function CurrencySelect({ value, onChange, id, className, options = CURRENCIES, compact = false, disabled = false }: CurrencySelectProps) {
  const { t, i18n } = useTranslation()
  const [open, setOpen] = useState(false)
  const [search, setSearch] = useState('')
  const language = i18n.resolvedLanguage ?? i18n.language
  const currencies = useMemo(() => {
    let names: Intl.DisplayNames | undefined
    try {
      names = new Intl.DisplayNames([language], { type: 'currency', fallback: 'none' })
    } catch {
      // Keep the supplied names if the runtime has no currency display data.
    }
    const items: CurrencyOption[] = value && !options.some((option) => option.code === value)
      ? [...options, { code: value }]
      : [...options]
    return items.sort((a, b) => a.code.localeCompare(b.code)).map((option) => {
      let localizedName: string | undefined
      try {
        localizedName = names?.of(option.code)
      } catch {
        // Configured currencies can use codes Intl does not support (e.g. USDT).
      }
      return {
        ...option,
        name: option.name ?? localizedName ?? option.code,
        localizedName,
      }
    })
  }, [options, value, language])
  const selected = currencies.find((currency) => currency.code === value)
  const fullLabel = selected
    ? `${selected.code}${selected.name !== selected.code ? ` — ${selected.name}` : ''}`
    : value || t('common.searchCurrency')
  const label = compact && value ? value : fullLabel
  const changeOpen = (next: boolean) => {
    setOpen(next)
    if (!next) setSearch('')
  }

  const trigger = (
    <PopoverTrigger asChild>
      <button
        id={id}
        type="button"
        role="combobox"
        aria-expanded={open}
        disabled={disabled}
        onKeyDown={(event) => {
          if (disabled) return
          if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
            event.preventDefault()
            changeOpen(true)
          }
        }}
        className={cn('flex h-9 w-full items-center justify-between gap-2 rounded-md border border-input bg-card px-3 py-2 text-start text-sm shadow-xs transition-colors hover:bg-muted/50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-50', className)}
      >
        {selected?.flag && !compact && <span aria-hidden="true">{selected.flag}</span>}
        <span className="min-w-0 flex-1 truncate">{label}</span>
        <ChevronDownIcon className="size-4 shrink-0 opacity-50" aria-hidden="true" />
      </button>
    </PopoverTrigger>
  )

  return (
    <Popover open={open} onOpenChange={changeOpen}>
      {/* A compact trigger shows only the code; the name is its hint. */}
      {compact ? <Hint label={fullLabel}>{trigger}</Hint> : trigger}
      <PopoverContent align="start" collisionPadding={8} className="w-[var(--radix-popover-trigger-width)] min-w-[min(16rem,calc(100vw-2rem))] max-w-[calc(100vw-2rem)] max-h-[var(--radix-popover-content-available-height)] overflow-hidden p-0">
        <Command filter={(code, query, keywords) => normalizeText([code, ...(keywords ?? [])].join(' ')).includes(normalizeText(query).trim()) ? 1 : 0}>
          <CommandInput
            aria-label={t('common.searchCurrency')}
            placeholder={t('common.searchCurrency')}
            value={search}
            onValueChange={setSearch}
          />
          <CommandList
            aria-label={t('common.searchCurrency')}
            className="min-h-0 max-h-[calc(var(--radix-popover-content-available-height)_-_2.5rem)] [scrollbar-width:none] [&::-webkit-scrollbar]:hidden"
            // Filtering keeps the panel's height so its search field cannot
            // jump to the other side of the trigger while someone is typing.
            style={{ height: Math.max(72, Math.min(300, currencies.length * 36)) }}
          >
            <CommandEmpty>{t('common.noResults')}</CommandEmpty>
            <CommandGroup>
              {currencies.map((currency) => (
                <CommandItem
                  key={currency.code}
                  value={currency.code}
                  keywords={[currency.name, currency.localizedName ?? '', currency.symbol ?? '']}
                  className={cn('cursor-pointer', value === currency.code && 'bg-muted')}
                  onSelect={() => {
                    onChange(currency.code)
                    changeOpen(false)
                  }}
                >
                  {currency.flag && <span aria-hidden="true">{currency.flag}</span>}
                  <span className="min-w-0 flex-1 break-words">
                    {currency.code}{currency.name !== currency.code && ` — ${currency.name}`}
                  </span>
                  {value === currency.code && <CheckIcon className="size-4 shrink-0" aria-hidden="true" />}
                </CommandItem>
              ))}
            </CommandGroup>
          </CommandList>
        </Command>
      </PopoverContent>
    </Popover>
  )
}
