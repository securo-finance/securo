/// <reference types="node" />
import { readFileSync, readdirSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { describe, expect, it } from 'vitest'

const LOCALES_DIR = path.dirname(fileURLToPath(import.meta.url))
const LOCALES = readdirSync(LOCALES_DIR)
  .filter((f: string) => f.endsWith('.json'))
  .map((f: string) => f.replace(/\.json$/, ''))

function readRaw(locale: string): string {
  return readFileSync(path.join(LOCALES_DIR, `${locale}.json`), 'utf-8')
}

function flattenKeys(obj: Record<string, unknown>, prefix = ''): string[] {
  return Object.entries(obj).flatMap(([k, v]) => {
    const full = prefix ? `${prefix}.${k}` : k
    return v !== null && typeof v === 'object' && !Array.isArray(v)
      ? flattenKeys(v as Record<string, unknown>, full)
      : [full]
  })
}

function flattenValues(obj: Record<string, unknown>, prefix = ''): Map<string, string> {
  const result = new Map<string, string>()
  for (const [k, v] of Object.entries(obj)) {
    const full = prefix ? `${prefix}.${k}` : k
    if (typeof v === 'string') result.set(full, v)
    else if (v !== null && typeof v === 'object' && !Array.isArray(v))
      for (const entry of flattenValues(v as Record<string, unknown>, full))
        result.set(entry[0], entry[1])
  }
  return result
}

function extractPlaceholders(value: string): Set<string> {
  return new Set((value.match(/\{\{(\w+)\}\}/g) ?? []))
}

// i18next plural suffixes — some languages (e.g. Polish) expand a single base
// key into _zero/_one/_two/_few/_many/_other forms instead of using one string.
const PLURAL_SUFFIXES = ['_zero', '_one', '_two', '_few', '_many', '_other']

function pluralBase(key: string): string | null {
  for (const s of PLURAL_SUFFIXES) {
    if (key.endsWith(s)) {
      const base = key.slice(0, -s.length)
      // One suffix, not a chain. Without this, "title_one_other" reduces
      // to "title_one", which en does have, and a malformed key rides in
      // as though it were a plural form of a real one.
      return PLURAL_SUFFIXES.some((inner) => base.endsWith(inner)) ? null : base
    }
  }
  return null
}

function hasKeyOrPluralForms(keys: Set<string>, baseKey: string): boolean {
  return keys.has(baseKey) || PLURAL_SUFFIXES.some((s) => keys.has(`${baseKey}${s}`))
}

/**
 * Minimal JSON parser that detects duplicate keys at any nesting level.
 * JSON.parse silently discards duplicates (last-wins), so we need our own walk.
 */
function findDuplicateKeys(source: string): string[] {
  const duplicates: string[] = []
  let i = 0

  const ws = () => { while (i < source.length && ' \t\r\n'.includes(source[i])) i++ }

  const str = (): string => {
    i++ // skip "
    let s = ''
    while (i < source.length && source[i] !== '"') {
      if (source[i] === '\\') { i++; s += source[i++] }
      else s += source[i++]
    }
    i++ // skip "
    return s
  }

  const val = (keyPath: string): void => {
    ws()
    if (source[i] === '{') obj(keyPath)
    else if (source[i] === '[') arr(keyPath)
    else if (source[i] === '"') str()
    else while (i < source.length && !' \t\r\n,}]'.includes(source[i])) i++
  }

  const obj = (keyPath: string): void => {
    i++ // skip {
    ws()
    const seen = new Set<string>()
    while (i < source.length && source[i] !== '}') {
      ws()
      if (source[i] !== '"') break
      const key = str()
      const full = keyPath ? `${keyPath}.${key}` : key
      if (seen.has(key)) duplicates.push(full)
      seen.add(key)
      ws(); i++ // skip :
      val(full)
      ws()
      if (source[i] === ',') i++
      ws()
    }
    i++ // skip }
  }

  const arr = (keyPath: string): void => {
    i++ // skip [
    ws()
    let idx = 0
    while (i < source.length && source[i] !== ']') {
      val(`${keyPath}[${idx++}]`)
      ws()
      if (source[i] === ',') i++
      ws()
    }
    i++ // skip ]
  }

  ws(); val('')
  return duplicates
}

describe('i18n locale files', () => {
  describe('no duplicate keys', () => {
    for (const locale of LOCALES) {
      it(`${locale}.json`, () => {
        const duplicates = findDuplicateKeys(readRaw(locale))
        expect(duplicates, `Duplicate keys: ${duplicates.join(', ')}`).toEqual([])
      })
    }
  })

  describe('all languages contain all keys from en.json', () => {
    const enKeys = new Set(flattenKeys(JSON.parse(readRaw('en'))))

    for (const locale of LOCALES.filter((l: string) => l !== 'en')) {
      it(locale, () => {
        const keys = new Set(flattenKeys(JSON.parse(readRaw(locale))))
        // A key is covered if the locale has the key directly OR has at least one
        // i18next plural form of it (e.g. _one/_few/_many/_other for Polish).
        const missing = [...enKeys].filter((k) => !hasKeyOrPluralForms(keys, k))
        expect(missing, `Keys missing in ${locale}:`).toEqual([])
      })
    }
  })

  describe('no extra keys not present in en.json', () => {
    const enKeys = new Set(flattenKeys(JSON.parse(readRaw('en'))))

    for (const locale of LOCALES.filter((l: string) => l !== 'en')) {
      it(locale, () => {
        const keys = new Set(flattenKeys(JSON.parse(readRaw(locale))))
        // A key is valid if it exists in en directly, OR if it is a plural
        // form of a key en carries. English has two plural categories and
        // Slavic languages have four, so "title_few" is a translation of
        // "title_one"/"title_other" rather than an invented key: matching
        // against the bare base alone would have forced those languages to
        // choose between reading correctly and passing here.
        const extra = [...keys].filter((k) => {
          if (enKeys.has(k)) return false
          const base = pluralBase(k)
          return !(base && hasKeyOrPluralForms(enKeys, base))
        })
        expect(extra, `Extra keys in ${locale} not in en:`).toEqual([])
      })
    }
  })

  describe('placeholder variables match en.json', () => {
    const enValues = flattenValues(JSON.parse(readRaw('en')))

    for (const locale of LOCALES.filter((l: string) => l !== 'en')) {
      it(locale, () => {
        const localeValues = flattenValues(JSON.parse(readRaw(locale)))
        const mismatches: string[] = []

        for (const [key, enValue] of enValues) {
          const enPlaceholders = extractPlaceholders(enValue)
          if (enPlaceholders.size === 0) continue

          // For plural-form locales the base key won't exist — check each plural form instead.
          const keysToCheck = localeValues.has(key)
            ? [key]
            : PLURAL_SUFFIXES.map((s) => `${key}${s}`).filter((k) => localeValues.has(k))

          for (const localeKey of keysToCheck) {
            const missing = [...enPlaceholders].filter(
              (p) => !extractPlaceholders(localeValues.get(localeKey)!).has(p),
            )
            if (missing.length > 0)
              mismatches.push(`${localeKey}: missing ${missing.map((p) => `{{${p}}}`).join(', ')}`)
          }
        }

        expect(mismatches, `Placeholder mismatches in ${locale}:`).toEqual([])
      })
    }
  })

  it('contains every locale plural form used by backup count summaries', () => {
    const entities = ['accounts', 'transactions', 'categories', 'rules', 'budgets', 'goals']

    for (const locale of LOCALES) {
      const data = JSON.parse(readRaw(locale)) as {
        backup: { counts: Record<string, string> }
      }
      const categories = new Intl.PluralRules(locale).resolvedOptions().pluralCategories
      const missing = entities.flatMap((entity) =>
        categories
          .map((category) => `${entity}_${category}`)
          .filter((key) => !data.backup.counts[key]?.includes('{{count}}')),
      )
      expect(missing, `Backup count plural forms missing in ${locale}:`).toEqual([])
    }
  })

  it('contains every locale plural form used by the price refresh toast', () => {
    const counts = ['refreshAllPricesUpdated', 'refreshAllPricesNoQuote', 'refreshAllPricesLeftOut']

    for (const locale of LOCALES) {
      const data = JSON.parse(readRaw(locale)) as { assets: Record<string, string> }
      const categories = new Intl.PluralRules(locale).resolvedOptions().pluralCategories
      const missing = counts.flatMap((key) =>
        categories
          .map((category) => `${key}_${category}`)
          .filter((k) => !data.assets[k]?.includes('{{count}}')),
      )
      expect(missing, `Price refresh plural forms missing in ${locale}:`).toEqual([])
    }
  })

  it('contains every locale plural form used by a card bill countdown', () => {
    // One base string read "Due in 1 days" and "Overdue by 1 days".
    const counts = ['dueIn', 'overdueDays']

    for (const locale of LOCALES) {
      const data = JSON.parse(readRaw(locale)) as { accounts: Record<string, string> }
      const categories = new Intl.PluralRules(locale).resolvedOptions().pluralCategories
      const missing = counts.flatMap((key) =>
        categories
          .map((category) => `${key}_${category}`)
          .filter((k) => !data.accounts[k]?.includes('{{count}}')),
      )
      expect(missing, `Bill countdown plural forms missing in ${locale}:`).toEqual([])
    }
  })

  // i18next v21+ reads _one/_other/_few/..., not the v3 `_plural` suffix. A
  // key left on `_plural` is never looked up, so the calendar said "3 item".
  it('uses no retired _plural suffix', () => {
    for (const locale of LOCALES) {
      const legacy = flattenKeys(JSON.parse(readRaw(locale))).filter((key) => key.endsWith('_plural'))
      expect(legacy, `Legacy _plural keys in ${locale}:`).toEqual([])
    }
  })

  it('contains every locale plural form used by the calendar day item count', () => {
    for (const locale of LOCALES) {
      const data = JSON.parse(readRaw(locale)) as { transactions: Record<string, string> }
      const categories = new Intl.PluralRules(locale).resolvedOptions().pluralCategories
      const missing = categories
        .map((category) => `calendarItemCount_${category}`)
        .filter((k) => !data.transactions[k]?.includes('{{count}}'))
      expect(missing, `Calendar item count plural forms missing in ${locale}:`).toEqual([])
    }
  })

  // A usage limit's sentence is picked by its maximum, so a limit of 1 reads
  // in the singular (#685). A missing category falls back to the bare key,
  // which no longer exists, and the toast would show the key itself.
  it('contains every locale plural form used by the usage limit sentences', () => {
    const en = JSON.parse(readRaw('en')) as { quota: Record<string, Record<string, string>> }
    const bases = (group: string) =>
      Object.keys(en.quota[group]).filter((k) => k.endsWith('_other')).map((k) => k.replace(/_other$/, ''))

    for (const locale of LOCALES) {
      const data = JSON.parse(readRaw(locale)) as { quota: Record<string, Record<string, string>> }
      const categories = new Intl.PluralRules(locale).resolvedOptions().pluralCategories
      const missing = ['reached', 'ownerReached'].flatMap((group) =>
        bases(group).flatMap((base) =>
          categories
            .map((category) => `${group}.${base}_${category}`)
            .filter((k) => !data.quota[group][k.slice(group.length + 1)]?.includes('{{maximum}}')),
        ),
      )
      expect(bases('reached')).toHaveLength(5)
      expect(missing, `Usage limit plural forms missing in ${locale}:`).toEqual([])
    }
  })

  // The form a limit of 1 picks names the maximum once, in the limit itself:
  // advice built on it ("until fewer than 1 are left") cannot be followed.
  // Japanese and Chinese have one form for every number, and the Russian and
  // Ukrainian "one" also covers 21, so their advice cannot count at all.
  it('gives advice a limit of 1 can follow in every usage limit sentence', () => {
    const en = JSON.parse(readRaw('en')) as { quota: Record<string, Record<string, string>> }
    for (const locale of LOCALES) {
      const data = JSON.parse(readRaw(locale)) as { quota: Record<string, Record<string, string>> }
      const category = new Intl.PluralRules(locale).select(1)
      const counting = ['reached', 'ownerReached'].flatMap((group) =>
        Object.keys(en.quota[group])
          .filter((k) => k.endsWith('_other'))
          .map((k) => `${group}.${k.replace(/_other$/, `_${category}`)}`)
          .filter((k) => (data.quota[k.split('.')[0]][k.split('.')[1]].match(/\{\{maximum\}\}/g) ?? []).length > 1),
      )
      expect(counting, `Usage limit sentences in ${locale} that count down to the maximum at 1:`).toEqual([])
    }
  })

  // Every screen that offers a language picker reads SUPPORTED_LANGS, so a
  // translation that ships a bundle without landing in that list is offered
  // nowhere. Read the source rather than importing it: the module initialises
  // i18next against browser APIs this node-environment suite does not have.
  it('offers every locale bundle in SUPPORTED_LANGS', () => {
    const source = readFileSync(path.join(LOCALES_DIR, '..', 'lib', 'i18n.ts'), 'utf-8')
    const block = source.match(/SUPPORTED_LANGS[^=]*=\s*\[([\s\S]*?)\]/)
    expect(block, 'SUPPORTED_LANGS not found in lib/i18n.ts').not.toBeNull()

    const offered = [...block![1].matchAll(/code:\s*'([^']+)'/g)].map((m) => m[1])
    expect(LOCALES.filter((locale) => !offered.includes(locale)).sort()).toEqual([])
    expect(offered.filter((code) => !LOCALES.includes(code)).sort()).toEqual([])
  })

  it('contains imported-description normalization labels in every locale', () => {
    const required = [
      'transactions.originalDescription',
      'transactions.restoreOriginalDescription',
      'rules.setDescription',
      'rules.descriptionValuePlaceholder',
      'rules.invalidDescriptionValue',
      'rules.fieldRawPayee',
    ]

    for (const locale of LOCALES) {
      const keys = new Set(flattenKeys(JSON.parse(readRaw(locale))))
      expect(
        required.filter((key) => !keys.has(key)),
        `Normalization labels missing in ${locale}:`,
      ).toEqual([])
    }
  })

  it('contains new recurrence labels in every locale', () => {
    const required = [
      'recurring.biweekly',
      'recurring.semiannual',
      'recurring.fourweekly',
      'recurring.biennial',
      'recurring.triennial',
    ]

    for (const locale of LOCALES) {
      const keys = new Set(flattenKeys(JSON.parse(readRaw(locale))))
      expect(
        required.filter((key) => !keys.has(key)),
        `Recurrence labels missing in ${locale}:`,
      ).toEqual([])
    }
  })

  it('contains portfolio performance labels in every locale', () => {
    const required = [
      'assets.tabPerformance',
      'assets.performanceTitle',
      'assets.performanceDescription',
      'assets.performanceScope',
      'assets.performanceAllAssets',
      'assets.performanceCustomAssets',
      'assets.performanceSelectAssets',
      'assets.performanceBenchmarks',
      'assets.performanceAddBenchmark',
      'assets.performanceBenchmarkLimit',
      'assets.performanceNoSelection',
      'assets.performanceExcessVs',
      'assets.benchmarkSearchPlaceholder',
      'assets.benchmarkSearchHint',
      'assets.benchmarkNoResults',
      'assets.changeBenchmark',
      'assets.performancePeriodReturn',
      'assets.benchmarkReturn',
      'assets.excessReturn',
      'assets.performanceNoData',
      'assets.performanceNoPortfolio',
      'assets.performanceLoadError',
      'assets.performanceCashFlowHint',
      'assets.performanceTimeWeightedUse',
      'assets.performanceTimeWeightedBenchmarkUse',
      'assets.performanceMoneyWeightedUse',
      'assets.performanceMoneyWeightedBenchmarkHint',
    ]

    for (const locale of LOCALES) {
      const keys = new Set(flattenKeys(JSON.parse(readRaw(locale))))
      expect(
        required.filter((key) => !keys.has(key)),
        `Portfolio performance labels missing in ${locale}:`,
      ).toEqual([])
    }
  })

  // The price-history surface keys are required by both row consumers, so
  // assert them explicitly in addition to the en-driven parity checks above.
  it('contains price-history labels in every locale', () => {
    const required = [
      'recurring.priceHistory',
      'recurring.viewPriceHistory',
      'recurring.priceChangesTitle',
      'recurring.priceChangesEmpty',
      'recurring.priceChangeBadge',
      'recurring.priceChangeIncrease',
      'recurring.priceChangeDecrease',
      'recurring.priceChangeAmount',
      'recurring.priceChangeDelta',
      'recurring.priceChangeGap',
      'recurring.priceChangeInsufficient',
    ]

    for (const locale of LOCALES) {
      const keys = new Set(flattenKeys(JSON.parse(readRaw(locale))))
      expect(
        required.filter((key) => !keys.has(key)),
        `Price-history labels missing in ${locale}:`,
      ).toEqual([])
    }
  })
})
