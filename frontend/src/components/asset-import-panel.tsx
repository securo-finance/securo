import { useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useNavigate } from 'react-router-dom'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'
import { AlertCircle, AlertTriangle, CheckCircle2, ChevronDown, Download, FileText, Info, Settings2, Upload, X } from 'lucide-react'

import { assets as assetsApi, assetGroups as assetGroupsApi } from '@/lib/api'
import { formatCurrency, formatUnits, forwardArrow, ltrAmount } from '@/lib/format'
import type { AssetImportPreview, AssetImportRowError, AssetOrderImport } from '@/types'
import { ImportHistory } from '@/components/import-history'
import { Button } from '@/components/ui/button'
import { Label } from '@/components/ui/label'
import { useWorkspace } from '@/contexts/workspace-context'
import { useDisplayLocale } from '@/hooks/use-display-locale'

/** The Securo fields a CSV column can be mapped to; `*` marks the required ones. */
const MAPPABLE_FIELDS = [
  { key: 'ticker', required: true },
  { key: 'date', required: true },
  { key: 'quantity', required: true },
  { key: 'price', required: true },
  { key: 'fee', required: false },
  { key: 'kind', required: false },
  { key: 'currency', required: false },
  { key: 'notes', required: false },
  { key: 'old_units', required: false },
  { key: 'new_units', required: false },
] as const

const SELECT_CLASS =
  'border border-border rounded-md px-3 py-2 text-sm bg-card focus:outline-none focus-visible:ring-ring/30 focus-visible:ring-[2px]'

/**
 * Currencies a market feed quotes in minor units: 100 GBp is GBP 1.00. They
 * are the same codes the import service reads as pence and cents.
 */
const MINOR_UNIT_CURRENCIES = new Set(['GBp', 'GBX', 'gbx', 'ZAc', 'ZAC'])

/**
 * The amount as the file stated it. Intl reads "GBp" as GBP and would show a
 * pence price at 100 times its value, so a minor-unit row keeps the label the
 * file used instead of a currency symbol. A file that states no currency gets
 * the bare number, still in the workspace's decimal separator, with the 12
 * decimals a ledger price keeps and no exponent.
 */
function statedAmount(amount: number, currency: string | null, locale: string) {
  if (!currency) {
    return ltrAmount(new Intl.NumberFormat(locale, { maximumFractionDigits: 12, useGrouping: false }).format(amount))
  }
  if (!MINOR_UNIT_CURRENCIES.has(currency)) return formatCurrency(amount, currency, locale)
  const digits = new Intl.NumberFormat(locale, { minimumFractionDigits: 2, maximumFractionDigits: 2 })
  return ltrAmount(`${digits.format(amount)} ${currency}`)
}

/**
 * A price or fee cell: the amount in the currency the file paid it in, and,
 * when the order was converted, what the row becomes in the holding's
 * currency. A file that states no currency was already read in the holding's,
 * so the amount alone is what it is.
 */
function moneyCell(order: AssetOrderImport, field: 'price' | 'fee', locale: string) {
  const amount = order[field]
  const stated = statedAmount(amount, order.currency, locale)
  const converted = field === 'price' ? order.converted_price : order.converted_fee
  if (converted == null || !order.converted_currency) return stated
  return (
    <span className="inline-flex items-center gap-1">
      <span className="text-muted-foreground">{stated}</span>
      <span aria-hidden="true">{forwardArrow()}</span>
      <span>{formatCurrency(converted, order.converted_currency, locale)}</span>
    </span>
  )
}

/**
 * The investments half of the import page.
 *
 * Deliberately built from the same pieces as the transaction importer: one
 * dashed drop zone that also carries the template link, then a result card
 * whose first strip picks the destination — the wallet here, the account
 * there. Two importers that look different teach the same person two habits.
 */
export function AssetImportPanel() {
  const { t } = useTranslation()
  // The workspace number format, like the holdings: quantity, price and fee
  // in the preview read the same as they will once imported.
  const locale = useDisplayLocale()
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const { canWrite } = useWorkspace()
  const fileInputRef = useRef<HTMLInputElement | null>(null)

  const [file, setFile] = useState<File | null>(null)
  const [preview, setPreview] = useState<AssetImportPreview | null>(null)
  const [mapping, setMapping] = useState<Record<string, string>>({})
  const [mappingOpen, setMappingOpen] = useState(false)
  // The table shows the file's first page by default; a long file reaches the
  // rest through one button.
  const [showAllRows, setShowAllRows] = useState(false)
  const [groupId, setGroupId] = useState<string>('')
  const [loading, setLoading] = useState(false)
  const [importing, setImporting] = useState(false)
  const [dragOver, setDragOver] = useState(false)

  const { data: wallets } = useQuery({
    queryKey: ['asset-groups'],
    queryFn: () => assetGroupsApi.list(),
  })

  async function runPreview(
    selected: File,
    nextMapping: Record<string, string>,
    nextGroup: string,
    options: { keepOpen?: boolean } = {},
  ) {
    setLoading(true)
    try {
      const result = await assetsApi.previewImport(selected, {
        column_mapping: nextMapping,
        group_id: nextGroup || null,
      })
      setPreview(result)
      setShowAllRows(false)
      // The mapping panel opens while a required column is missing. A file
      // that reads cleanly closes it, but the collapsed bar keeps the column
      // choices reachable: a wrong guess shows up as skipped rows, and the
      // fix is changing a dropdown, not re-uploading the file.
      if (result.parse_error) setMappingOpen(true)
      else if (!options.keepOpen) setMappingOpen(false)
    } catch {
      toast.error(t('assetImport.previewError'))
      setPreview(null)
      setMappingOpen(false)
    } finally {
      setLoading(false)
    }
  }

  function handleFile(selected: File | null) {
    setFile(selected)
    setPreview(null)
    setMapping({})
    if (selected) runPreview(selected, {}, groupId)
  }

  function handleReset() {
    handleFile(null)
    if (fileInputRef.current) fileInputRef.current.value = ''
  }

  function handleDrop(e: React.DragEvent) {
    e.preventDefault()
    setDragOver(false)
    const dropped = e.dataTransfer.files?.[0]
    if (dropped) handleFile(dropped)
  }

  // Re-preview on every change, so the counts on screen always describe the
  // import that would actually run.
  function handleMappingChange(field: string, column: string) {
    const next = { ...mapping, [field]: column }
    if (!column) delete next[field]
    setMapping(next)
    if (file) runPreview(file, next, groupId)
  }

  function handleWalletChange(value: string) {
    setGroupId(value)
    // Changing the destination re-previews the same mapping, so the panel
    // stays exactly where the user left it.
    if (file) runPreview(file, mapping, value, { keepOpen: true })
  }

  async function handleImport() {
    if (!preview || preview.orders.length === 0) return
    setImporting(true)
    try {
      const result = await assetsApi.importOrders(
        preview.orders as AssetOrderImport[],
        groupId || null,
        file?.name,
      )
      queryClient.invalidateQueries({ queryKey: ['assets'] })
      queryClient.invalidateQueries({ queryKey: ['asset-groups'] })
      queryClient.invalidateQueries({ queryKey: ['asset-performance'] })
      queryClient.invalidateQueries({ queryKey: ['import-logs'] })
      toast.success(t('assetImport.imported', { count: result.imported }))
      navigate('/assets')
    } catch {
      toast.error(t('assetImport.importError'))
    } finally {
      setImporting(false)
    }
  }

  const importable = preview?.orders.length ?? 0
  const rowErrors = preview?.errors ?? []
  const walletWarnings = preview?.warnings ?? []
  const needsMapping = !!preview?.parse_error
  // Every row the file had that the import will not take, refused ones
  // included, in the order the file lists them. A refused row is shown where
  // the user expects to find it — in the list, next to the rows that do read —
  // so a wrong column is something to look at, not a line in a footnote.
  const tableRows: Array<
    { row: number; order: AssetOrderImport } | { row: number; error: AssetImportRowError }
  > = [
    ...(preview?.orders ?? []).map((order) => ({ row: order.row, order })),
    ...rowErrors.map((error) => ({ row: error.row, error })),
  ].sort((a, b) => a.row - b.row)
  const reasonText = (error: AssetImportRowError) =>
    t(`assetImport.reason.${error.reason}`, error.reason) + (error.detail ? ` (${error.detail})` : '')
  // Compact view of the explicit choices, shown in the collapsed bar so a
  // wrong column can be spotted without re-opening the grid.
  const mappingSummary = MAPPABLE_FIELDS.map(({ key }) =>
    mapping[key] ? `${t(`assetImport.field.${key}`)}: ${mapping[key]}` : null,
  )
    .filter((item): item is string => item !== null)
    .join('  ·  ')

  return (
    <div className="space-y-6">
      {canWrite && (
        <div
          className={`cursor-pointer rounded-xl border-2 border-dashed bg-card transition-all ${
            dragOver ? 'border-primary bg-primary/5' : 'border-border hover:border-border'
          }`}
          onDragOver={(e) => { e.preventDefault(); setDragOver(true) }}
          onDragLeave={() => setDragOver(false)}
          onDrop={handleDrop}
          onClick={() => !loading && fileInputRef.current?.click()}
        >
          <input
            ref={fileInputRef}
            type="file"
            accept=".csv,text/csv"
            className="hidden"
            onChange={(e) => handleFile(e.target.files?.[0] ?? null)}
          />

          <div className="flex flex-col items-center justify-center px-6 py-12 text-center">
            {loading ? (
              <>
                <div className="mb-4 flex h-12 w-12 animate-pulse items-center justify-center rounded-full bg-primary/10">
                  <FileText size={22} className="text-primary" />
                </div>
                <p className="text-sm font-semibold text-foreground">{t('assetImport.reading')}</p>
                <p className="mt-1 text-xs text-muted-foreground">{file?.name}</p>
              </>
            ) : file && preview && !needsMapping ? (
              <>
                <div className="mb-4 flex h-12 w-12 items-center justify-center rounded-full bg-emerald-100">
                  <CheckCircle2 size={22} className="text-emerald-500" />
                </div>
                <p className="text-sm font-semibold text-foreground">{file.name}</p>
                <p className="mt-1 text-xs text-muted-foreground">
                  {t('assetImport.summaryOrders', { count: importable })}
                </p>
                <button
                  className="mt-3 flex items-center gap-1 text-xs text-muted-foreground transition-colors hover:text-rose-500"
                  onClick={(e) => { e.stopPropagation(); handleReset() }}
                >
                  <X size={12} /> {t('import.removeFile')}
                </button>
              </>
            ) : (
              <>
                <div className="mb-4 flex h-12 w-12 items-center justify-center rounded-full bg-muted">
                  <Upload size={22} className="text-muted-foreground" />
                </div>
                <p className="mb-1 text-sm font-semibold text-foreground">{t('import.dragOrClick')}</p>
                <p className="text-xs text-muted-foreground">{t('assetImport.chooseHint')}</p>
                <button
                  className="mt-2 flex items-center gap-1 text-xs text-primary transition-colors hover:text-primary/80"
                  onClick={(e) => { e.stopPropagation(); assetsApi.importTemplate() }}
                >
                  <Download size={12} />
                  {t('assetImport.downloadTemplate')}
                </button>
              </>
            )}
          </div>
        </div>
      )}

      {preview && (
        <div className="overflow-hidden rounded-xl border border-border bg-card shadow-sm">
          <button
            type="button"
            onClick={() => setMappingOpen((open) => !open)}
            aria-expanded={needsMapping || mappingOpen}
            className="flex w-full items-center gap-2 border-b border-border bg-muted/30 px-5 py-4 text-start"
          >
            <Settings2 size={14} className="shrink-0 text-muted-foreground" />
            <span className="text-xs font-medium text-muted-foreground">
              {needsMapping ? t('assetImport.mapPrompt') : t('assetImport.columnMapping')}
            </span>
            {!needsMapping && mappingSummary && (
              <span className="min-w-0 truncate text-xs text-muted-foreground/70">
                {mappingSummary}
              </span>
            )}
            <ChevronDown
              size={16}
              className={`ms-auto shrink-0 text-muted-foreground transition-transform ${
                needsMapping || mappingOpen ? 'rotate-180' : ''
              }`}
            />
          </button>
          {(needsMapping || mappingOpen) && (
            <div className="grid gap-3 p-5 sm:grid-cols-2">
              {MAPPABLE_FIELDS.map(({ key, required }) => (
                <div key={key} className="grid gap-1">
                  <Label htmlFor={`map-${key}`} className="text-xs">
                    {t(`assetImport.field.${key}`)}{required ? ' *' : ''}
                  </Label>
                  <select
                    id={`map-${key}`}
                    className={SELECT_CLASS}
                    value={mapping[key] ?? ''}
                    onChange={(e) => handleMappingChange(key, e.target.value)}
                  >
                    <option value="">{t('assetImport.ignoreColumn')}</option>
                    {(preview?.csv_columns ?? []).map((col) => (
                      <option key={col} value={col}>{col}</option>
                    ))}
                  </select>
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      {preview && !needsMapping && (
        <div className="overflow-hidden rounded-xl border border-border bg-card shadow-sm">
          <div className="border-b border-border px-4 py-4 sm:px-5">
            <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-sm">
              <span className="font-semibold text-foreground">
                {t('assetImport.summaryOrders', { count: importable })}
              </span>
              <span className="text-xs text-muted-foreground">
                {t('assetImport.summaryHoldings', {
                  created: preview.holdings_created,
                  matched: preview.holdings_matched,
                })}
              </span>
              {preview.skipped > 0 && (
                <span className="text-xs text-muted-foreground">
                  {t('assetImport.summarySkipped', { count: preview.skipped })}
                </span>
              )}
            </div>
          </div>

          {/* Destination strip, in the place the account picker holds on the
              transactions side. */}
          <div className="border-b border-border bg-muted/50 px-4 py-4 sm:px-5">
            <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:gap-4">
              <Label htmlFor="asset-import-wallet" className="shrink-0 whitespace-nowrap text-sm text-muted-foreground">
                {t('assetImport.importTo')}
              </Label>
              <select
                id="asset-import-wallet"
                className={`flex-1 ${SELECT_CLASS}`}
                value={groupId}
                onChange={(e) => handleWalletChange(e.target.value)}
              >
                <option value="">{t('assetImport.noWallet')}</option>
                {(wallets ?? []).map((w) => (
                  <option key={w.id} value={w.id}>{w.name}</option>
                ))}
              </select>
            </div>
          </div>

          {walletWarnings.length > 0 && (
            <div className="border-b border-border bg-blue-50 px-4 py-3 dark:bg-blue-950 sm:px-5">
              <p className="mb-2 flex items-center gap-2 text-sm font-medium text-blue-700 dark:text-blue-300">
                <Info size={14} />
                {t('assetImport.walletWarningTitle')}
              </p>
              <ul className="space-y-1 text-xs text-blue-600 dark:text-blue-300/80">
                {walletWarnings.map((w) => (
                  <li key={`${w.ticker}-${w.reason}`}>
                    {t(`assetImport.warning.${w.reason}`, { ticker: w.ticker, wallet: w.wallet ?? '—' })}
                  </li>
                ))}
              </ul>
            </div>
          )}

          {rowErrors.length > 0 && (
            <div className="flex items-center justify-between gap-3 border-b border-border bg-amber-500/10 px-4 py-3 sm:px-5">
              <p className="flex items-center gap-2 text-sm font-medium text-amber-700 dark:text-amber-400">
                <AlertTriangle size={14} />
                {t('assetImport.rowsSkipped', { count: rowErrors.length })}
              </p>
              {/* The usual cause of a skipped row is a column picked for the
                  wrong field; send the user straight to the grid. */}
              {!needsMapping && !mappingOpen && (
                <button
                  type="button"
                  onClick={() => setMappingOpen(true)}
                  className="shrink-0 text-xs font-medium text-primary hover:underline"
                >
                  {t('assetImport.adjustMapping')}
                </button>
              )}
            </div>
          )}

          {tableRows.length > 0 && (
            <div className="overflow-x-auto">
              <table className="w-full text-sm">
                <thead className="bg-muted/40 text-xs uppercase text-muted-foreground">
                  <tr>
                    <th className="px-3 py-2 text-start sm:px-5">{t('assetImport.field.ticker')}</th>
                    <th className="hidden px-3 py-2 text-start sm:table-cell">{t('assetImport.field.date')}</th>
                    <th className="hidden px-3 py-2 text-start sm:table-cell">{t('assetImport.field.kind')}</th>
                    <th className="hidden px-3 py-2 text-end sm:table-cell">{t('assetImport.field.quantity')}</th>
                    <th className="hidden px-3 py-2 text-end sm:table-cell">{t('assetImport.field.price')}</th>
                    <th className="hidden px-3 py-2 text-end sm:table-cell">{t('assetImport.field.fee')}</th>
                    <th className="hidden px-3 py-2 text-start sm:table-cell sm:px-5">{t('assetImport.reasonColumn')}</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-border">
                  {(showAllRows ? tableRows : tableRows.slice(0, 50)).map((entry) =>
                    'order' in entry ? (
                      <tr key={entry.row}>
                        <td className="px-3 py-1.5 font-medium sm:px-5">
                          {entry.order.ticker}
                          {/* A phone cannot hold every column, so the ticker
                              cell carries the same row as one readable line. */}
                          <span className="mt-0.5 block text-xs font-normal text-muted-foreground tabular-nums sm:hidden">
                            {entry.order.kind === 'split'
                              ? `${entry.order.date} · ${t('assetImport.kind.split')} · ${t('assetImport.splitRatio', { old: entry.order.old_units, new: entry.order.new_units })}`
                              : `${entry.order.date} · ${t(`assetImport.kind.${entry.order.kind}`)} · ${formatUnits(entry.order.quantity, locale)} × ${statedAmount(entry.order.price, entry.order.currency, locale)}${entry.order.fee ? ` · ${t('assetImport.field.fee')} ${statedAmount(entry.order.fee, entry.order.currency, locale)}` : ''}`}
                          </span>
                        </td>
                        <td className="hidden px-3 py-1.5 sm:table-cell">{entry.order.date}</td>
                        <td className="hidden px-3 py-1.5 sm:table-cell">
                          <span
                            className={
                              entry.order.kind === 'split'
                                ? 'text-muted-foreground'
                                : entry.order.kind === 'sell'
                                  ? 'text-rose-500'
                                  : 'text-emerald-500'
                            }
                          >
                            {t(`assetImport.kind.${entry.order.kind}`)}
                          </span>
                        </td>
                        {entry.order.kind === 'split' ? (
                          <td colSpan={3} className="hidden px-3 py-1.5 text-end tabular-nums sm:table-cell sm:pe-5">
                            {t('assetImport.splitRatio', {
                              old: entry.order.old_units,
                              new: entry.order.new_units,
                            })}
                          </td>
                        ) : (
                          <>
                            <td className="hidden px-3 py-1.5 text-end tabular-nums sm:table-cell">{formatUnits(entry.order.quantity, locale)}</td>
                            <td className="hidden px-3 py-1.5 text-end tabular-nums sm:table-cell">{moneyCell(entry.order, 'price', locale)}</td>
                            <td className="hidden px-3 py-1.5 text-end tabular-nums sm:table-cell">{moneyCell(entry.order, 'fee', locale)}</td>
                          </>
                        )}
                        {/* No reason cell: an imported row has nothing to explain. */}
                      </tr>
                    ) : (
                      // A refused row keeps its place in the list: the file's
                      // own row number, whatever ticker it did carry, and the
                      // reason it will not be imported. On a phone the reason
                      // lives under the ticker, never off to the right.
                      <tr key={entry.row} className="bg-amber-500/5">
                        <td className="px-3 py-1.5 font-medium text-muted-foreground sm:px-5">
                          {entry.error.ticker ?? '—'}
                          <span className="mt-0.5 block text-xs font-normal sm:hidden">
                            <span className="text-muted-foreground">#{entry.row}</span>
                            {' · '}
                            <span className="text-amber-700 dark:text-amber-400">{reasonText(entry.error)}</span>
                          </span>
                        </td>
                        <td colSpan={5} className="hidden px-3 py-1.5 text-xs text-muted-foreground sm:table-cell">
                          #{entry.row}
                        </td>
                        <td className="hidden px-3 py-1.5 text-xs text-amber-700 dark:text-amber-400 sm:table-cell sm:px-5">
                          {reasonText(entry.error)}
                        </td>
                      </tr>
                    ),
                  )}
                </tbody>
              </table>
              {tableRows.length > 50 && !showAllRows && (
                // The first page holds 50 rows; a refused row can sit past
                // them, and its reason has to stay one click away.
                <div className="border-t border-border px-4 py-2 sm:px-5">
                  <button
                    type="button"
                    onClick={() => setShowAllRows(true)}
                    className="text-xs font-medium text-primary hover:underline"
                  >
                    {t('assetImport.showAllRows', { count: tableRows.length })}
                  </button>
                </div>
              )}
            </div>
          )}

          <div className="flex items-center justify-between gap-3 border-t border-border px-4 py-4 sm:px-5">
            {importable === 0 ? (
              <span className="flex items-center gap-1.5 text-xs text-amber-600">
                <AlertCircle size={12} />
                {t('assetImport.nothingToImport')}
              </span>
            ) : (
              <span />
            )}
            <div className="flex gap-2">
              <Button variant="outline" onClick={handleReset}>
                <X size={14} className="me-1" />
                {t('common.cancel')}
              </Button>
              <Button onClick={handleImport} disabled={importing || loading || importable === 0} className="gap-2">
                <Upload size={14} />
                {importing ? t('assetImport.importing') : t('assetImport.confirm', { count: importable })}
              </Button>
            </div>
          </div>
        </div>
      )}

      <ImportHistory entity="asset_orders" />
    </div>
  )
}
