import { useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { keepPreviousData, useQuery } from '@tanstack/react-query'
import { CheckIcon, ChevronDownIcon } from 'lucide-react'

import { Command, CommandGroup, CommandInput, CommandItem, CommandList } from '@/components/ui/command'
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover'
import { useFiscalOptionLabel } from '@/hooks/use-fiscal-option-label'
import { fiscalDocuments } from '@/lib/api'
import { cn } from '@/lib/utils'
import type { FiscalConfig, FiscalOption } from '@/types'

const PAUSE = 250

/** A searchable picker whose choices the server finds, by name or by code. */
export function FiscalLookup({
  issuer,
  field,
  value,
  config,
  onChange,
  id,
  name,
  disabled,
  ...aria
}: {
  issuer: string
  field: string
  value: string
  /** The answers so far: some choices depend on them. */
  config: FiscalConfig
  onChange: (option: FiscalOption) => void
  id: string
  /** What the field is called, for the search box. */
  name: string
  disabled?: boolean
  'aria-labelledby'?: string
  'aria-describedby'?: string
  'aria-invalid'?: boolean
}) {
  const { t } = useTranslation()
  const [open, setOpen] = useState(false)
  const [search, setSearch] = useState('')
  const [query, setQuery] = useState('')
  const label = useFiscalOptionLabel(issuer, field, value, config)

  useEffect(() => {
    const timer = setTimeout(() => setQuery(search.trim()), PAUSE)
    return () => clearTimeout(timer)
  }, [search])

  const { data, isError, isFetching } = useQuery({
    queryKey: ['fiscal-options', issuer, field, query, config],
    queryFn: () => fiscalDocuments.options(issuer, { field, query, config }),
    enabled: open,
    placeholderData: keepPreviousData,
  })
  // What Enter takes: the first of what was found, until the arrows move it.
  // Left alone, the list keeps pointing at what was there before the answer came.
  const [moved, setMoved] = useState<{ value: string; within?: FiscalOption[] }>({ value: '' })
  const highlighted = moved.within === data ? moved.value : ''
  const waiting = isFetching || query !== search.trim()
  const changeOpen = (next: boolean) => {
    setOpen(next)
    if (!next) {
      setSearch('')
      setQuery('')
    }
  }

  return (
    <Popover open={open} onOpenChange={changeOpen}>
      <PopoverTrigger asChild>
        <button
          {...aria}
          id={id}
          type="button"
          role="combobox"
          aria-expanded={open}
          disabled={disabled}
          data-testid={`fiscal-lookup-${field}`}
          onKeyDown={(event) => {
            if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
              event.preventDefault()
              changeOpen(true)
            }
          }}
          className="flex min-h-9 w-full items-center justify-between gap-2 rounded-md border border-input bg-card px-3 py-1.5 text-start text-sm shadow-xs transition-colors enabled:hover:bg-muted/50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-50 aria-invalid:border-destructive max-sm:min-h-11"
        >
          <span className={cn('min-w-0 flex-1 break-words', !value && 'text-muted-foreground')}>
            {value ? label : t('fiscalDocuments.setup.searchPlaceholder')}
          </span>
          <ChevronDownIcon className="size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
        </button>
      </PopoverTrigger>
      <PopoverContent
        align="start"
        collisionPadding={8}
        className="w-[var(--radix-popover-trigger-width)] min-w-[min(16rem,calc(100vw-2rem))] max-w-[calc(100vw-2rem)] max-h-[var(--radix-popover-content-available-height)] overflow-hidden p-0"
      >
        {/* The server already searched, and in the order that matters. */}
        <Command
          shouldFilter={false}
          value={highlighted || (data?.[0]?.value ?? '')}
          onValueChange={(next) => setMoved({ value: next, within: data })}
        >
          <CommandInput
            className="max-sm:h-11"
            aria-label={name}
            placeholder={t('fiscalDocuments.setup.searchPlaceholder')}
            value={search}
            onValueChange={setSearch}
            maxLength={200}
          />
          <CommandList
            aria-label={name}
            aria-busy={waiting}
            // One height whatever is found, so the search box stays under the fingers.
            className="h-[min(300px,calc(var(--radix-popover-content-available-height)_-_3rem))] max-h-none"
          >
            {!data?.length && (
              <p role="status" className="px-3 py-6 text-center text-sm text-muted-foreground">
                {isError
                  ? t('fiscalDocuments.setup.searchFailed')
                  : waiting
                    ? t('common.loading')
                    : search.trim()
                      ? t('common.noResults')
                      : t('fiscalDocuments.setup.typeToSearch')}
              </p>
            )}
            {!!data?.length && (
              <CommandGroup>
                {data.map((option) => (
                  <CommandItem
                    key={option.value}
                    value={option.value}
                    className={cn('cursor-pointer max-sm:min-h-11', value === option.value && 'bg-muted')}
                    onSelect={() => {
                      onChange(option)
                      changeOpen(false)
                    }}
                  >
                    <span className="min-w-0 flex-1 break-words">{option.label}</span>
                    {value === option.value && <CheckIcon className="size-4 shrink-0" aria-hidden="true" />}
                  </CommandItem>
                ))}
              </CommandGroup>
            )}
          </CommandList>
        </Command>
      </PopoverContent>
    </Popover>
  )
}
