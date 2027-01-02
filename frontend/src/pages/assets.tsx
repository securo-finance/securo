import { useState, useMemo, useEffect, useRef, useId, type ButtonHTMLAttributes, type ReactNode } from 'react'
import {
  closestCenter,
  DndContext,
  KeyboardSensor,
  useSensor,
  useSensors,
  type DragEndEvent,
  type DraggableSyntheticListeners,
} from '@dnd-kit/core'
import {
  SortableContext,
  sortableKeyboardCoordinates,
  useSortable,
  verticalListSortingStrategy,
} from '@dnd-kit/sortable'
import { CSS } from '@dnd-kit/utilities'
import { useTranslation } from 'react-i18next'
import { useDisplayLocale, useDisplayLocaleSettled, useDateLocale } from '@/hooks/use-display-locale'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { useRegisterPageChatContext } from '@/lib/page-chat-context'
import { accounts as accountsApi, assets, assetGroups, currencies as currenciesApi } from '@/lib/api'
import { dateTickFormatter, localDateString, todayInTimezone } from '@/lib/date-utils'
import { useEffectiveTimezone } from '@/hooks/use-timezone'
import { toast } from 'sonner'
import { Button } from '@/components/ui/button'
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogFooter,
} from '@/components/ui/dialog'
import { Badge } from '@/components/ui/badge'
import { Hint } from '@/components/ui/tooltip'
import { AssetRowContextMenu, AssetRowMenuButton, type AssetRowAction } from '@/components/asset-row-actions'
import { Skeleton } from '@/components/ui/skeleton'
import { DatePickerInput } from '@/components/ui/date-picker-input'
import type {
  Asset,
  AssetGroup,
  AssetTransaction,
  AssetValue,
  HoldingPerformance,
  MarketSymbolMatch,
  MarketSymbolQuote,
  PortfolioInvestedPoint,
} from '@/types'
import { withInvested } from '@/lib/portfolio-invested'
import {
  Home,
  Car,
  Gem,
  TrendingUp,
  Package,
  Plus,
  Pencil,
  Trash2,
  ChevronDown,
  ChevronUp,
  ChevronRight,
  EllipsisVertical,
  GripVertical,
  RefreshCw,
  Wallet,
  FolderInput,
  LineChart,
  Layers,
  Bitcoin,
  PieChart,
  AlertTriangle,
  Upload,
  Activity,
  Link2,
  TextCursorInput,
  ArrowDown,
  ArrowUp,
  HelpCircle,
  Undo2,
} from 'lucide-react'
import {
  AreaChart,
  Area,
  Line,
  XAxis,
  YAxis,
  Tooltip as RechartsTooltip,
  ResponsiveContainer,
  CartesianGrid,
} from 'recharts'
import { useLocation, useNavigate } from 'react-router-dom'
import { PageHeader } from '@/components/page-header'
import { HoldingPriceHistory } from '@/components/price-history-fill'
import { PortfolioPerformance } from '@/components/portfolio-performance'
import { ExchangeRateSetupAction, ExchangeRateSetupIcon } from '@/components/exchange-rate-setup-notice'
import { needsConversion, useExchangeRatesNeedSetup } from '@/hooks/use-exchange-rates-need-setup'
import { PropertyEquitySummary } from '@/components/property-equity-summary'
import { getAssetDisplayName, getAssetLabel } from '@/lib/asset-label'
import { LinkTickerDialog } from '@/components/link-ticker-dialog'
import { LOAN_COLLATERAL_TYPES } from '@/lib/property-equity'
import { usePrivacyMode } from '@/hooks/use-privacy-mode'
import { useMediaQuery } from '@/hooks/use-media-query'
import { useAuth } from '@/contexts/auth-context'
import { useWorkspace } from '@/contexts/workspace-context'
import { useCollapsedState } from '@/contexts/collapsed-state'
import { useCollectionFilter } from '@/contexts/collection-filter-context'
import { getAssetProfit } from '@/lib/asset-profit'
import { getStaleProviderValueDate } from '@/lib/asset-provider-freshness'
import { getAssetValuePrimary, getPortfolioShare, getPortfolioTotalPrimary } from '@/lib/asset-portfolio-share'
import {
  PORTFOLIO_RANGE_OPTIONS,
  filterPortfolioTrend,
  loadPortfolioRange,
  incomeStartDate,
  portfolioRangeWindow,
  savePortfolioRange,
  type PortfolioRangeKey,
} from '@/lib/asset-portfolio-range'
import { dateToTimestamp, isShortSpan, timeAxisTicks } from '@/lib/portfolio-performance-utils'
import { formatTransactionTotal, getTransactionTotalCurrency } from '@/lib/asset-transaction-total'
import { canRecordSplit, formatSplitRatio, parseSplitUnits } from '@/lib/asset-split'
import { SplitFields } from '@/components/split-fields'
import { WithdrawalNotice } from '@/components/asset-withdrawal-notice'
import { useDraftLocale } from '@/hooks/use-draft-locale'
import { SplitSuggestionNotice } from '@/components/asset-split-suggestion'
import { StalledQuoteHint } from '@/components/asset-stalled-quote-hint'
import { useSplitSuggestions } from '@/hooks/use-split-suggestions'
import {
  compactTickStep,
  formatAmountInput,
  formatCompactNumber,
  formatCurrency,
  formatPercent,
  ltrAmount,
  formatUnits,
  parseAmountInput,
  roundHalfUp,
} from '@/lib/format'
import { assetErrorMessage } from '@/lib/asset-error-message'
import { InfoTip, INFO_TIP_TAP_AREA } from '@/components/ui/info-tip'
import { cn } from '@/lib/utils'
import { AssetIncomeSection } from '@/components/asset-income'
import { AssetIncomeTab } from '@/components/asset-income-tab'
import { CHART_COLORS } from '@/lib/chart-colors'
import { SurfacePointerSensor } from '@/lib/drag-surface'
import { applyWalletOrder, compareWallets, movedSpan, placeInOrder } from '@/lib/manual-order'
import {
  loadHoldingSort,
  nextHoldingSort,
  saveHoldingSort,
  sortHoldings,
  type HoldingSort,
  type HoldingSortKey,
  type HoldingSortVariant,
} from '@/lib/holding-sort'

// Renders a logo image when one is available, falling back to the asset's
// type-based Lucide icon on missing URL or broken image. Uses the type's
// bg color as a tinted placeholder; switches to a white card + border when
// showing a real logo so brand colors don't clash with our palette.
function AssetIcon({
  logoUrl,
  Icon,
  colorClass,
  bgClass,
  size = 20,
  tile = 'w-10 h-10',
}: {
  logoUrl: string | null | undefined
  Icon: React.ElementType
  colorClass: string
  bgClass: string
  size?: number
  tile?: string
}) {
  const [errored, setErrored] = useState(false)
  const showImage = !!logoUrl && !errored
  return (
    <div
      className={`${tile} rounded-lg flex items-center justify-center overflow-hidden shrink-0 ${
        showImage ? 'bg-white border border-border' : bgClass
      }`}
    >
      {showImage ? (
        <img
          src={logoUrl!}
          alt=""
          className="w-full h-full object-contain"
          onError={() => setErrored(true)}
        />
      ) : (
        <Icon size={size} className={colorClass} />
      )}
    </div>
  )
}

// Compact relative-time formatter ("2h ago" / "há 2h"). Used for the price
// preview "last updated" hint. Intl.RelativeTimeFormat handles the locale
// grammar so we don't hand-roll plurals. Falls back to absolute date only
// when the input is missing — otherwise always returns a relative string.
function formatRelativeTime(dateInput: string | null | undefined, locale: string): string | null {
  if (!dateInput) return null
  const then = new Date(dateInput).getTime()
  if (Number.isNaN(then)) return null
  const diffSec = (then - Date.now()) / 1000
  const absSec = Math.abs(diffSec)
  const rtf = new Intl.RelativeTimeFormat(locale, { numeric: 'auto' })
  if (absSec < 60) return rtf.format(Math.round(diffSec), 'second')
  if (absSec < 3600) return rtf.format(Math.round(diffSec / 60), 'minute')
  if (absSec < 86400) return rtf.format(Math.round(diffSec / 3600), 'hour')
  return rtf.format(Math.round(diffSec / 86400), 'day')
}

const ASSET_TYPE_CONFIG: Record<string, { icon: React.ElementType; color: string; bg: string }> = {
  real_estate: { icon: Home, color: 'text-blue-600', bg: 'bg-blue-100' },
  vehicle: { icon: Car, color: 'text-violet-600', bg: 'bg-violet-100' },
  valuable: { icon: Gem, color: 'text-amber-600', bg: 'bg-amber-100' },
  investment: { icon: TrendingUp, color: 'text-emerald-600', bg: 'bg-emerald-100' },
  stock: { icon: LineChart, color: 'text-sky-600', bg: 'bg-sky-100' },
  etf: { icon: Layers, color: 'text-teal-600', bg: 'bg-teal-100' },
  crypto: { icon: Bitcoin, color: 'text-orange-600', bg: 'bg-orange-100' },
  fund: { icon: PieChart, color: 'text-indigo-600', bg: 'bg-indigo-100' },
  other: { icon: Package, color: 'text-slate-600', bg: 'bg-slate-100' },
}

function getTypeConfig(type: string) {
  return ASSET_TYPE_CONFIG[type] ?? ASSET_TYPE_CONFIG['other']
}

const ASSET_TYPES = [
  'stock',
  'etf',
  'crypto',
  'fund',
  'real_estate',
  'vehicle',
  'valuable',
  'investment',
  'other',
] as const

// Map a yfinance `quoteType` to Securo's asset type. Lives here (not the
// backend) so if we ever swap the market-price provider the service stays
// clean — all provider-specific vocabulary is translated at the edge.
function assetTypeFromQuoteType(quoteType: string | null | undefined): string {
  switch ((quoteType || '').toUpperCase()) {
    case 'EQUITY':
      return 'stock'
    case 'ETF':
      return 'etf'
    case 'CRYPTOCURRENCY':
      return 'crypto'
    case 'MUTUALFUND':
    case 'INDEX':
      return 'fund'
    default:
      return 'investment'
  }
}
const VALUATION_METHODS = ['manual', 'growth_rule', 'market_price'] as const
const GROWTH_TYPES = ['percentage', 'absolute'] as const
const GROWTH_FREQUENCIES = ['daily', 'weekly', 'monthly', 'yearly'] as const

type DragHandleProps = ButtonHTMLAttributes<HTMLButtonElement> & {
  ref: (element: HTMLElement | null) => void
}

/**
 * How a sortable wallet or holding is picked up: the `handle` (keyboard, touch,
 * and its label for screen readers) and the `surface`, the row or header a
 * mouse can drag from anywhere but its text and menus.
 */
type DragParts = { handle: DragHandleProps; surface: DraggableSyntheticListeners }

/** A wallet or a holding, moved by the parts it hands its children. */
function Sortable({
  id,
  disabled,
  className,
  children,
}: {
  id: string
  disabled: boolean
  className: string
  children: (drag: DragParts) => ReactNode
}) {
  const { attributes, listeners, setNodeRef, setActivatorNodeRef, transform, transition, isDragging } = useSortable({
    id,
    disabled,
  })

  return (
    <div
      ref={setNodeRef}
      // Translate only: scaling would squash an item into its neighbour's height.
      style={{ transform: CSS.Translate.toString(transform), transition }}
      className={`${className} ${
        isDragging ? 'relative z-20 bg-background/90 opacity-75 shadow-xl ring-2 ring-primary/30' : ''
      }`}
    >
      {children({ handle: { ...attributes, ref: setActivatorNodeRef }, surface: listeners })}
    </div>
  )
}

// Column template shared by the holdings table header + rows so they align:
// Ativo · Quant. · Preço Médio · Preço Atual · Rentab. · Saldo · % · actions.
const HOLDINGS_GRID = 'minmax(0,2.4fr) 0.7fr 1.1fr 1fr 0.9fr 0.9fr 1.3fr 0.6fr 4.5rem'

// Holding types a market ticker can price. Providers tag exchange-traded
// positions with these (a synced CDB or pension stays the generic 'investment').
// One that sends no type (SimpleFIN) still sends the symbol, which counts too.
const LINKABLE_TICKER_TYPES = new Set(['stock', 'etf', 'crypto', 'fund'])

/** Whether archived holdings are shown, kept across visits (issue #1046). */
const SHOW_ARCHIVED_KEY = 'securo:assets:showArchived'

// Sold section: Ativo · Período · P. médio compra · P. médio venda · Investido · Recuperado · Resultado · actions.
const SOLD_GRID = 'minmax(0,2fr) 1.4fr 1fr 1fr 1fr 1fr 1fr 4.5rem'
/** Whether the sold section is open; it starts collapsed. */
const SHOW_SOLD_KEY = 'securo:assets:showSold'

// Surface the backend's actual error message (FastAPI puts it in
// response.data.detail) instead of a generic toast. Makes failures
// diagnosable — e.g. the oversell guard message, or a "Not Found" when a
// transaction endpoint is missing because the backend is older than the
// frontend (issue #315) — rather than a cryptic "Error".
// A trade a connected bank reported. Its sync rewrites it from the bank's
// data, so editing or deleting it here would be silently undone.
// A synced holding takes trades typed by hand only while the connection
// reports its units and none of its trades (#2683).
function takesHandTrades(asset: Asset): boolean {
  return asset.connection_id == null || (!!asset.has_provider_units && !asset.has_provider_trades)
}

// Whether saving an edit of this entry can succeed: on a synced holding, a
// split is closed to edits and a trade follows the rule for adding one.
function canEditTransaction(tx: AssetTransaction, holding: Asset | undefined): boolean {
  if (holding?.connection_id == null) return true
  return tx.kind !== 'split' && holding.valuation_method === 'market_price' && takesHandTrades(holding)
}

function isSyncedTransaction(tx: AssetTransaction, holding: Asset | undefined): boolean {
  return tx.source !== 'manual' && tx.source !== 'import' && (holding === undefined || holding.connection_id != null)
}

function SyncedTransactionBadge() {
  const { t } = useTranslation()
  return (
    <Badge
      variant="outline"
      className="text-[10px] px-1.5 py-0 shrink-0 text-muted-foreground"
      title={t('assets.txSyncedHint')}
    >
      {t('assets.sourceSync')}
    </Badge>
  )
}

/** What a rate-limited portfolio refresh already wrote before it stopped. */
interface RateLimitedRefresh {
  refreshed: number
  skipped: number
  rate_limited: number
}

/**
 * The refresh counters carried by a 429, or null when the request failed for
 * another reason. The service commits the prices it got before the provider
 * refused, so these counts are what the page must show and refetch.
 */
function rateLimitedRefresh(e: unknown): RateLimitedRefresh | null {
  const resp = (e as { response?: { data?: { detail?: unknown }; status?: number } })?.response
  if (resp?.status !== 429) return null
  const detail = resp.data?.detail
  const summary = (detail && typeof detail === 'object' ? detail : {}) as Partial<RateLimitedRefresh>
  return {
    refreshed: Number(summary.refreshed ?? 0),
    skipped: Number(summary.skipped ?? 0),
    rate_limited: Number(summary.rate_limited ?? 1),
  }
}

// Badge label and color per ledger kind. A split takes the indigo the value
// chart already uses for its mixed markers.
const TX_KIND_CONFIG: Record<AssetTransaction['kind'], { labelKey: string; tone: string }> = {
  buy: { labelKey: 'assets.txBuy', tone: 'text-emerald-600 border-emerald-200' },
  sell: { labelKey: 'assets.txSell', tone: 'text-rose-600 border-rose-200' },
  split: { labelKey: 'assets.txSplit', tone: 'text-indigo-600 border-indigo-200 dark:text-indigo-400' },
}

// "1 → 100" for a split entry; the ledger stores both numbers on every split.
// Unlike a trade's size, the ratio says nothing about the position, so the
// lists show it without the privacy mask.
function splitRatio(tx: AssetTransaction, locale: string): string {
  return formatSplitRatio(tx.old_units ?? 0, tx.new_units ?? 0, locale)
}

type AssetsTab = 'holdings' | 'transactions' | 'income' | 'performance'
const ASSETS_TABS: AssetsTab[] = ['holdings', 'transactions', 'income', 'performance']
const ASSETS_TAB_LABELS: Record<AssetsTab, string> = {
  holdings: 'assets.tabHoldings',
  transactions: 'assets.tabTransactions',
  income: 'assets.tabIncome',
  performance: 'assets.tabPerformance',
}
const ASSETS_TAB_STORAGE_KEY = 'securo.assetsTab'

function readInitialAssetsTab(): AssetsTab {
  const fromUrl = new URLSearchParams(window.location.search).get('tab')
  if (ASSETS_TABS.includes(fromUrl as AssetsTab)) return fromUrl as AssetsTab
  try {
    const stored = localStorage.getItem(ASSETS_TAB_STORAGE_KEY)
    if (ASSETS_TABS.includes(stored as AssetsTab)) return stored as AssetsTab
  } catch {
    // Storage unavailable: fall back to holdings.
  }
  return 'holdings'
}

type FormNumber = { value: number | null; invalid: boolean }

/** Decimal places the asset form keeps per field, the scale of its column:
 *  money to cents, a unit price and a growth rate to 6, a quantity to 8. */
const MONEY_PLACES = 2
const PRICE_PLACES = 6
const RATE_PLACES = 6
const UNITS_PLACES = 8

/**
 * A number typed in the asset form, read in the display format like the
 * transaction dialog's amount (#2518). The fields were browser number inputs,
 * which read "10,25" with the browser's separators, not the ones the screen
 * shows. Rounded half up to the field's scale; unreadable text is `invalid`.
 */
function readFormNumber(text: string, locale: string, places: number): FormNumber {
  if (text.trim() === '') return { value: null, invalid: false }
  const parsed = parseAmountInput(text, locale)
  const value = parsed == null ? null : roundHalfUp(parsed, places)
  return value == null ? { value: null, invalid: true } : { value, invalid: false }
}

/** A stored number written back into a form field in the display format. */
function formNumberText(value: number | null | undefined, locale: string, places: number): string {
  return value == null ? '' : formatAmountInput(value, locale, places)
}

/** A text field for one of the asset form's numbers, with its message when
 *  the text cannot be read. */
function FormNumberInput({
  id,
  value,
  onChange,
  reading,
  invalidText,
  disabled,
  placeholder,
  className,
  suffix,
}: {
  id: string
  value: string
  onChange: (value: string) => void
  reading: FormNumber
  invalidText: string
  disabled?: boolean
  placeholder?: string
  className?: string
  suffix?: ReactNode
}) {
  const errorId = `${id}-error`
  const input = (
    <Input
      id={id}
      type="text"
      inputMode="decimal"
      value={value}
      onChange={e => onChange(e.target.value)}
      placeholder={placeholder}
      disabled={disabled}
      className={className}
      aria-invalid={reading.invalid ? true : undefined}
      aria-describedby={reading.invalid ? errorId : undefined}
    />
  )
  return (
    <>
      {suffix ? <div className="relative">{input}{suffix}</div> : input}
      {reading.invalid && (
        <p id={errorId} role="alert" className="text-xs text-destructive">{invalidText}</p>
      )}
    </>
  )
}

/** A buy or sell's quantity, unit price and fee, read in the display format
 *  like the asset form (#2518): quantity to 8 places, unit price to 6, fee
 *  to cents. `invalid` when a field holds text that cannot be read. */
function readTradeNumbers(quantity: string, price: string, fee: string, locale: string) {
  const quantityReading = readFormNumber(quantity, locale, UNITS_PLACES)
  const priceReading = readFormNumber(price, locale, PRICE_PLACES)
  const feeReading = readFormNumber(fee, locale, MONEY_PLACES)
  return {
    quantityReading,
    priceReading,
    feeReading,
    invalid: quantityReading.invalid || priceReading.invalid || feeReading.invalid,
  }
}

/** The quantity, unit price and fee fields of a buy or sell. */
function TradeNumberFields({
  quantity,
  price,
  fee,
  onQuantityChange,
  onPriceChange,
  onFeeChange,
  readings,
  locale,
  disabled,
  date,
}: {
  quantity: string
  price: string
  fee: string
  onQuantityChange: (value: string) => void
  onPriceChange: (value: string) => void
  onFeeChange: (value: string) => void
  readings: ReturnType<typeof readTradeNumbers>
  locale: string
  disabled: boolean
  date: ReactNode
}) {
  const { t } = useTranslation()
  const id = useId()
  const invalidText = t('common.invalidAmount', { example: formatAmountInput(1234.56, locale, 2, 2) })
  return (
    <>
      <div className="grid grid-cols-2 gap-4">
        <div className="space-y-2">
          <Label htmlFor={`${id}-quantity`}>{t('assets.quantity')}</Label>
          <FormNumberInput
            id={`${id}-quantity`}
            value={quantity}
            onChange={onQuantityChange}
            reading={readings.quantityReading}
            invalidText={invalidText}
            disabled={disabled}
          />
        </div>
        <div className="space-y-2">
          <Label htmlFor={`${id}-price`}>{t('assets.unitPrice')}</Label>
          <FormNumberInput
            id={`${id}-price`}
            value={price}
            onChange={onPriceChange}
            reading={readings.priceReading}
            invalidText={invalidText}
            disabled={disabled}
          />
        </div>
      </div>
      <div className="grid grid-cols-2 gap-4">
        <div className="space-y-2">
          <Label htmlFor={`${id}-fee`}>{t('assets.fee')}</Label>
          <FormNumberInput
            id={`${id}-fee`}
            value={fee}
            onChange={onFeeChange}
            reading={readings.feeReading}
            invalidText={invalidText}
            disabled={disabled}
            placeholder={formatAmountInput(0, locale, 2, 2)}
          />
        </div>
        {date}
      </div>
    </>
  )
}

export default function AssetsPage() {
  const { t } = useTranslation()
  const compact = useMediaQuery('(width < 40rem)')
  const navigate = useNavigate()
  const locale = useDisplayLocale()
  // Until the number-format setting settles the locale is only a fallback, so
  // the form's numbers stay closed: "1.000" would read as 1 now and 1000 later.
  const localeSettled = useDisplayLocaleSettled()
  const dateLocale = useDateLocale()
  const { mask } = usePrivacyMode()
  const contributionPointsFormatter = useMemo(
    () =>
      new Intl.NumberFormat(locale, {
        minimumFractionDigits: 1,
        maximumFractionDigits: 1,
        signDisplay: 'exceptZero',
      }),
    [locale],
  )
  const contributionDetailPointsFormatter = useMemo(
    () =>
      new Intl.NumberFormat(locale, {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
        signDisplay: 'exceptZero',
      }),
    [locale],
  )
  const formatContributionPoints = (value: number, detail = false) =>
    mask(
      t('assets.performancePercentagePoints', {
        value: ltrAmount(
          (detail
            ? contributionDetailPointsFormatter
            : contributionPointsFormatter
          ).format(value),
        ),
      }),
    )
  const { user } = useAuth()
  const { canWrite, canManage, current: workspace } = useWorkspace()
  // The day the server keeps the books in, so the staleness badge agrees with
  // the dates it writes, not the browser's clock. Until that timezone is known
  // there is no day to compare against, so the badge waits for it instead of
  // guessing with the browser's.
  const effectiveTimezone = useEffectiveTimezone()
  const today = effectiveTimezone ? todayInTimezone(effectiveTimezone) : null
  const userCurrency = user?.preferences?.currency_display ?? 'USD'
  const queryClient = useQueryClient()

  const { data: supportedCurrencies } = useQuery({
    queryKey: ['currencies'],
    queryFn: currenciesApi.list,
    staleTime: Infinity,
  })

  // Reopen on the tab used last; `?tab=performance` links straight to one.
  const [activeTab, setActiveTabState] = useState<AssetsTab>(readInitialAssetsTab)
  const [portfolioRange, setPortfolioRange] = useState<PortfolioRangeKey>(loadPortfolioRange)
  const selectPortfolioRange = (next: PortfolioRangeKey) => {
    setPortfolioRange(next)
    savePortfolioRange(next)
  }
  // When Performance was last opened: an inventory read before that is not
  // trusted to prune a selection (see performanceInventory).
  const [performanceOpenedAt, setPerformanceOpenedAt] = useState(() => Date.now())
  const setActiveTab = (tab: AssetsTab) => {
    if (tab === 'performance' && activeTab !== 'performance') setPerformanceOpenedAt(Date.now())
    setActiveTabState(tab)
    try {
      localStorage.setItem(ASSETS_TAB_STORAGE_KEY, tab)
    } catch {
      // Storage unavailable: the tab just isn't remembered.
    }
  }
  // On a phone the tab bar can be wider than the screen: the open tab, picked,
  // remembered or linked to, is brought into view. Only the bar scrolls:
  // scrollIntoView would move the page too, and hide the bar under the header.
  const tabBarRef = useRef<HTMLDivElement>(null)
  useEffect(() => {
    const bar = tabBarRef.current
    const tab = bar?.querySelector('[aria-pressed="true"]')
    if (!bar || !tab) return
    const barRect = bar.getBoundingClientRect()
    const tabRect = tab.getBoundingClientRect()
    if (tabRect.left < barRect.left) bar.scrollLeft -= barRect.left - tabRect.left
    else if (tabRect.right > barRect.right) bar.scrollLeft += tabRect.right - barRect.right
  }, [activeTab])
  // A link to another tab while the page is open (the assistant can send
  // one, ADR 0073) switches to it; the first render already read it.
  // Keyed on the navigation, not the address: the same link opened again
  // brings its tab back after a tab was picked by hand.
  const location = useLocation()
  const firstNavigation = useRef(location.key)
  useEffect(() => {
    if (location.key === firstNavigation.current) return
    firstNavigation.current = location.key
    const linked = new URLSearchParams(location.search).get('tab')
    if (ASSETS_TABS.includes(linked as AssetsTab)) setActiveTab(linked as AssetsTab)
    // setActiveTab changes each render; what matters is the navigation.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [location.key])
  // Holding id for the lightweight "add transaction to this holding" dialog,
  // opened from the holdings table ("+ add buys") and the inline ledger.
  const [addTxAssetId, setAddTxAssetId] = useState<string | null>(null)
  const openAddTransaction = (id: string) => setAddTxAssetId(id)
  const [dialogOpen, setDialogOpen] = useState(false)
  const [editingAsset, setEditingAsset] = useState<Asset | null>(null)
  const [deletingId, setDeletingId] = useState<string | null>(null)
  const [pendingGrowthSave, setPendingGrowthSave] = useState<Record<string, unknown> | null>(null)
  const [expandedId, setExpandedId] = useState<string | null>(null)

  // Wallet (AssetGroup) dialog state
  const [walletDialogOpen, setWalletDialogOpen] = useState(false)
  const [editingWallet, setEditingWallet] = useState<AssetGroup | null>(null)
  const [walletFormName, setWalletFormName] = useState('')
  const [walletFormColor, setWalletFormColor] = useState('#0EA5E9')
  const [deletingWalletId, setDeletingWalletId] = useState<string | null>(null)
  // Collapsed wallet IDs — default is expanded (empty set), user can collapse manually
  const [collapsedWallets, setCollapsedWallets] = useCollapsedState('wallets')
  // Asset being moved to a wallet (null = no picker open)
  const [movingAsset, setMovingAsset] = useState<Asset | null>(null)
  const [linkingAsset, setLinkingAsset] = useState<Asset | null>(null)
  const [renamingAsset, setRenamingAsset] = useState<Asset | null>(null)
  const [renameValue, setRenameValue] = useState('')

  // Form state
  const [formName, setFormName] = useState('')
  const [formType, setFormType] = useState<string>('other')
  const [formCurrency, setFormCurrency] = useState(userCurrency)
  const [formGroupId, setFormGroupId] = useState<string>('')
  const [formMethod, setFormMethod] = useState<string>('manual')
  // Tracks "+ New wallet" clicked from inside the asset dialog so the
  // newly-created wallet auto-fills the picker on success.
  const pendingAssignWalletToFormRef = useRef(false)
  const [formPurchaseDate, setFormPurchaseDate] = useState<string>('')
  const [formPurchasePrice, setFormPurchasePrice] = useState('')
  const [formSellDate, setFormSellDate] = useState<string>('')
  const [formSellPrice, setFormSellPrice] = useState('')
  const [formCurrentValue, setFormCurrentValue] = useState('')
  const [formGrowthType, setFormGrowthType] = useState<string>('percentage')
  const [formGrowthRate, setFormGrowthRate] = useState('')
  const [formGrowthFrequency, setFormGrowthFrequency] = useState<string>('monthly')
  const [formGrowthStartDate, setFormGrowthStartDate] = useState<string>('')
  // Market-price form state
  const [formTickerQuery, setFormTickerQuery] = useState('')
  const [tickerMatches, setTickerMatches] = useState<MarketSymbolMatch[]>([])
  const [tickerSearchLoading, setTickerSearchLoading] = useState(false)
  const [selectedQuote, setSelectedQuote] = useState<MarketSymbolQuote | null>(null)
  const [formUnits, setFormUnits] = useState('')
  // Per-unit purchase price for the opening buy of a market-priced holding.
  // Defaults to the live quote (buying at market now) and is the SAME input
  // model as the buy/sell ledger — no total-purchase-price for tickers, so
  // "Add asset" and "Add transaction" stay consistent.
  const [formUnitPrice, setFormUnitPrice] = useState('')
  const [quoteLoading, setQuoteLoading] = useState(false)
  // Bumped by each quote request and by every form reset: a quote that
  // lands after the dialog was closed or reopened must not fill it.
  const quoteRequestRef = useRef(0)
  const formNumberIds = useId()
  // A dialog opened before the number format settled was filled in the
  // fallback format, with its number fields closed since: write the
  // prefilled numbers again in the locale the drafts are fixed to.
  const numberLocale = useDraftLocale(dialogOpen, locale, localeSettled, (fixed) => {
    if (editingAsset) fillAssetNumbers(editingAsset, fixed)
    else if (selectedQuote) setFormUnitPrice(formNumberText(selectedQuote.price, fixed, PRICE_PLACES))
  })
  // The quote lands after the request: it is written in the drafts' locale
  // then, not in the one of the render that asked for it.
  const numberLocaleRef = useRef(numberLocale)
  useEffect(() => {
    numberLocaleRef.current = numberLocale
  }, [numberLocale])
  const purchasePriceReading = readFormNumber(formPurchasePrice, numberLocale, MONEY_PLACES)
  const sellPriceReading = readFormNumber(formSellPrice, numberLocale, MONEY_PLACES)
  const currentValueReading = readFormNumber(formCurrentValue, numberLocale, MONEY_PLACES)
  const growthRateReading = readFormNumber(formGrowthRate, numberLocale, RATE_PLACES)
  const unitsReading = readFormNumber(formUnits, numberLocale, UNITS_PLACES)
  const unitPriceReading = readFormNumber(formUnitPrice, numberLocale, PRICE_PLACES)

  // Archived holdings are fetched only when the toggle asks for them (issue
  // #1046): an archived asset is off the page by default but never lost.
  const [showArchived, setShowArchived] = useState(() => localStorage.getItem(SHOW_ARCHIVED_KEY) === '1')
  const toggleArchived = (checked: boolean) => {
    setShowArchived(checked)
    localStorage.setItem(SHOW_ARCHIVED_KEY, checked ? '1' : '0')
  }
  const [showSold, setShowSold] = useState(() => {
    try { return localStorage.getItem(SHOW_SOLD_KEY) === '1' } catch { return false }
  })
  const toggleSold = (open: boolean) => {
    setShowSold(open)
    try { localStorage.setItem(SHOW_SOLD_KEY, open ? '1' : '0') } catch { /* storage unavailable */ }
  }
  // How the holdings are sorted, remembered in the browser. The wallets, the
  // ungrouped holdings and the archived ones share one sort; sold has its own.
  // `null` is the manual order.
  const [holdingSort, setHoldingSort] = useState<HoldingSort>(() => loadHoldingSort('holding'))
  const [soldSort, setSoldSort] = useState<HoldingSort>(() => loadHoldingSort('sold'))
  const toggleSort = (variant: HoldingSortVariant, key: HoldingSortKey) => {
    const next = nextHoldingSort(variant === 'sold' ? soldSort : holdingSort, key)
    if (variant === 'sold') setSoldSort(next)
    else setHoldingSort(next)
    saveHoldingSort(variant, next)
  }
  // The default list stays loaded underneath the archived one, so a failed
  // archived request leaves the page as it was instead of emptying it.
  const { data: defaultAssets, isLoading } = useQuery({
    queryKey: ['assets'],
    queryFn: () => assets.list(false),
  })
  const withArchived = useQuery({
    queryKey: ['assets', 'archived'],
    queryFn: () => assets.list(true),
    enabled: showArchived,
  })
  const archivedCountsQuery = useQuery({
    queryKey: ['assets', 'archived-count'],
    queryFn: () => assets.archivedCount(),
  })
  const archivedCounts = archivedCountsQuery.data
  const rawAssetsList = showArchived && withArchived.data ? withArchived.data : defaultAssets

  // Active Collection filter (issue #105): when a collection is active, scope
  // the Assets page to the assets in its wallets (asset_groups). A collection
  // with no wallets → no assets shown. "All accounts" (null) → show everything.
  const { activeWalletIds } = useCollectionFilter()
  const visibleArchivedCount =
    activeWalletIds === null
      ? (archivedCounts?.count ?? 0)
      : activeWalletIds.reduce((sum, id) => sum + (archivedCounts?.by_wallet[id] ?? 0), 0)
  // Fall back to showing archive access if the count query fails so a transient
  // error never locks the user out of archived holdings behind a false zero.
  const canShowArchived = visibleArchivedCount > 0 || archivedCountsQuery.isError
  const assetsList = useMemo(() => {
    if (!activeWalletIds) return rawAssetsList
    const allowed = new Set(activeWalletIds)
    return (rawAssetsList ?? []).filter((a) => a.group_id && allowed.has(a.group_id))
  }, [rawAssetsList, activeWalletIds])
  const fiscalYearStartMonth =
    (workspace?.tax_jurisdiction ?? '').toUpperCase() === 'IN' ? 4 : 1
  const performanceWindow = portfolioRangeWindow(
    portfolioRange,
    today ?? localDateString(),
    fiscalYearStartMonth,
  )

  const holdingsPerformance = useQuery({
    queryKey: [
      'assets',
      'holdings-performance',
      workspace?.id,
      portfolioRange,
      performanceWindow?.from,
      performanceWindow?.to,
      activeWalletIds ? [...activeWalletIds].sort() : null,
    ],
    queryFn: () =>
      assets.performance(
        [],
        portfolioRange === 'all' ? 'max' : portfolioRange,
        activeWalletIds,
        undefined,
        undefined,
        workspace?.id,
        'twr',
        true,
        performanceWindow?.from,
        performanceWindow?.to,
      ),
    enabled:
      activeTab === 'holdings' &&
      !!workspace &&
      (activeWalletIds == null || activeWalletIds.length > 0),
  })
  const holdingPerformanceById = useMemo(
    () =>
      new Map(
        (holdingsPerformance.data?.holdings ?? []).map((item) => [item.asset_id, item]),
      ),
    [holdingsPerformance.data],
  )

  const exchangeRatesNeedSetup = useExchangeRatesNeedSetup(assetsList, userCurrency)

  const { data: rawPortfolioData } = useQuery({
    queryKey: ['portfolio-trend'],
    queryFn: () => assets.portfolioTrend(),
  })
  // Net money put in, for the chart's Invested line. The `portfolio-trend`
  // prefix makes every existing refresh of the trend refresh this too. A
  // collection with no wallets asks for nothing.
  const walletKey = activeWalletIds ? [...activeWalletIds].sort() : null
  const { data: invested } = useQuery({
    queryKey: ['portfolio-trend', 'invested', walletKey],
    queryFn: () => assets.portfolioInvested(activeWalletIds),
    enabled: activeWalletIds == null || activeWalletIds.length > 0,
  })
  // Loans secured against a property show up in that property's detail.
  const { data: accountsList } = useQuery({
    queryKey: ['accounts'],
    queryFn: () => accountsApi.list(),
  })
  // Scope the portfolio chart + total to the active collection's wallets too.
  // Trend rows are keyed by asset id, so we keep only the in-collection asset
  // columns and recompute each row's `_total`.
  const portfolioData = useMemo(() => {
    if (!activeWalletIds || !rawPortfolioData) return rawPortfolioData
    const allowed = new Set(activeWalletIds)
    const keptAssets = rawPortfolioData.assets.filter((a) => a.group_id && allowed.has(a.group_id))
    const keptIds = new Set(keptAssets.map((a) => a.id))
    const trend = rawPortfolioData.trend.map((row) => {
      const next: Record<string, unknown> = { date: (row as { date: unknown }).date }
      let total = 0
      for (const [k, v] of Object.entries(row)) {
        if (k === 'date' || k === '_total') continue
        if (keptIds.has(k)) {
          next[k] = v
          total += Number(v) || 0
        }
      }
      next._total = total
      return next
    })
    const lastTotal = trend.length ? Number((trend[trend.length - 1] as { _total?: number })._total) || 0 : 0
    return { ...rawPortfolioData, assets: keptAssets, trend, total: lastTotal }
  }, [rawPortfolioData, activeWalletIds])

  // Publish a snapshot of what's on the Assets page so the global chat
  // (⌘J) can answer "what does this chart mean / what are these
  // wallets?" without needing the user to spell it out.
  // Archived holdings are on the page only to be found again; they stay out of
  // every total, like the wallets and the chart (issue #1046).
  const countedAssets = (assetsList ?? []).filter((a) => !a.is_archived)
  // Only what the toggle asked for: a response that lands after it is turned
  // back off cannot flash archived rows into the page or this summary.
  const archivedAssets = showArchived ? (assetsList ?? []).filter((a) => a.is_archived) : []
  // A failed archived request keeps the default list on screen; say so instead
  // of letting the page look like an empty portfolio.
  const archivedFailed = showArchived && withArchived.isError
  const totalValue = countedAssets.reduce(
    (acc: number, a: { current_value?: number | null }) => acc + Number(a.current_value || 0),
    0,
  )
  const byType: Record<string, number> = {}
  for (const a of countedAssets as Array<{ type?: string; current_value?: number | null }>) {
    if (!a.type) continue
    byType[a.type] = (byType[a.type] || 0) + Number(a.current_value || 0)
  }
  const portfolioTotal = (portfolioData as { total?: number } | undefined)?.total
  const assetsCtxKey = `${countedAssets.length}:${totalValue.toFixed(2)}:${portfolioTotal ?? ''}:${archivedAssets.length}`
  useRegisterPageChatContext(
    {
      path: '/assets',
      label: 'Assets',
      summary:
        `Portfolio overview page. ${countedAssets.length} assets totaling ` +
        `~${totalValue.toLocaleString('pt-BR', { style: 'currency', currency: 'BRL' })} ` +
        `(by current_value). The portfolio chart shows value over time grouped by wallet or asset.` +
        (archivedAssets.length > 0
          ? ` ${archivedAssets.length} archived holdings are listed apart and left out of every total.`
          : ''),
      totals_by_type: byType,
      asset_count: countedAssets.length,
      total_value: Number(totalValue.toFixed(2)),
      hint: 'For exact per-asset numbers, use the get_net_worth or list_assets tools.',
    },
    assetsCtxKey,
  )

  // `refetchQueries` (vs. `invalidateQueries`) forces an immediate refetch
  // regardless of stale-state heuristics. Our global staleTime of 5 min
  // combined with the dialog-close re-render was sometimes leaving the
  // asset list showing pre-edit data until the user manually reloaded.
  function refetchAssetViews() {
    queryClient.refetchQueries({ queryKey: ['assets'] })
    queryClient.refetchQueries({ queryKey: ['portfolio-trend'] })
    queryClient.refetchQueries({ queryKey: ['asset-trend'] })
    queryClient.refetchQueries({ queryKey: ['dashboard'] })
    queryClient.invalidateQueries({ queryKey: ['goals'] })
    queryClient.invalidateQueries({ queryKey: ['asset-performance'] })
    queryClient.invalidateQueries({ queryKey: ['assets', 'holdings-performance'] })
    // Days before a holding was added (ADR 0080) follow its trades and values.
    queryClient.invalidateQueries({ queryKey: ['price-history', 'gaps'] })
    // Received income names its holdings and follows their currency, sale and
    // archiving.
    queryClient.invalidateQueries({ queryKey: ['asset-incomes'] })
  }

  // A credit's chip and its link dialog name the holdings it pays out for: a
  // holding renamed, archived or deleted (with its payouts) changes them.
  function refreshPayoutChips() {
    queryClient.invalidateQueries({ queryKey: ['transactions'] })
    queryClient.invalidateQueries({ queryKey: ['asset-income-links'] })
  }

  const createMutation = useMutation({
    mutationFn: (data: Parameters<typeof assets.create>[0]) => assets.create(data),
    onSuccess: () => {
      refetchAssetViews()
      setDialogOpen(false)
      toast.success(t('assets.created'))
    },
    onError: (e) => toast.error(assetErrorMessage(e, t('common.error'))),
  })

  const updateMutation = useMutation({
    mutationFn: ({ id, _regenerateGrowth, ...data }: Partial<Asset> & { id: string; _regenerateGrowth?: boolean }) =>
      assets.update(id, data, { regenerateGrowth: _regenerateGrowth }),
    onSuccess: () => {
      refetchAssetViews()
      refreshPayoutChips()
      setDialogOpen(false)
      setEditingAsset(null)
      toast.success(t('assets.updated'))
    },
    onError: (e) => toast.error(assetErrorMessage(e, t('common.error'))),
  })

  // Takes back a sale the user confirmed on a synced holding: from here on the
  // bank decides again whether it is held.
  const undoSaleMutation = useMutation({
    mutationFn: (id: string) => assets.update(id, { sell_date: null, sell_price: null }),
    onSuccess: () => {
      refetchAssetViews()
      toast.success(t('assets.unconfirmedWithdrawal.undone'))
    },
    onError: (e) => toast.error(assetErrorMessage(e, t('common.error'))),
  })

  const deleteMutation = useMutation({
    mutationFn: (id: string) => assets.delete(id),
    onSuccess: () => {
      refetchAssetViews()
      refreshPayoutChips()
      setDeletingId(null)
      if (expandedId === deletingId) setExpandedId(null)
      toast.success(t('assets.deleted'))
    },
    onError: (e) => toast.error(assetErrorMessage(e, t('common.error'))),
  })

  const refreshPriceMutation = useMutation({
    mutationFn: (id: string) => assets.refreshPrice(id),
    onSuccess: (updated) => {
      // Sync the dialog's preview to the fresh quote so the user sees the
      // new price without closing the dialog (a refresh from a row's menu
      // leaves it alone). The list + chart refetch via our standard helper.
      if (dialogOpen && editingAsset?.id === updated.id) {
        setSelectedQuote({
          symbol: updated.ticker || '',
          name: updated.name,
          exchange: updated.ticker_exchange,
          currency: updated.currency,
          price: updated.last_price ?? 0,
          quote_type: null,
        })
        setEditingAsset(updated)
      }
      refetchAssetViews()
      toast.success(t('assets.priceRefreshed'))
    },
    onError: (e) => toast.error(assetErrorMessage(e, t('common.error'))),
  })

  // Portfolio-wide refresh (issue #778): one provider call for every
  // market-priced holding instead of opening each asset and refreshing it.
  const refreshAllPricesMutation = useMutation({
    // The workspace comes from the click, not from the context when the
    // request finally runs: a mutation paused while offline resumes later,
    // and the interceptor would then stamp whichever workspace is selected
    // by then (the app does not pin the mutation to online).
    mutationFn: (workspaceId: string | null) => assets.refreshPrices(workspaceId),
    onSuccess: (summary, requestedWorkspaceId) => {
      // The answer belongs to the workspace that asked. If the user moved to
      // another one while the provider was working, the counts are not this
      // page's to show, and its data is not what the refetch would touch.
      if (requestedWorkspaceId !== (workspace?.id ?? null)) return
      refetchAssetViews()
      if (summary.refreshed === 0 && summary.skipped === 0) {
        toast.info(t('assets.refreshAllPricesNone'))
        return
      }
      // Each count gets its own plural form, then the two halves are joined.
      toast.success(
        t('assets.refreshAllPricesDone', {
          updated: t('assets.refreshAllPricesUpdated', { count: summary.refreshed }),
          skipped: t('assets.refreshAllPricesNoQuote', { count: summary.skipped }),
        }),
      )
    },
    onError: (e, requestedWorkspaceId) => {
      const limited = rateLimitedRefresh(e)
      if (requestedWorkspaceId !== (workspace?.id ?? null)) return
      // A 429 here can come after some prices were written and committed, so
      // the list and the charts are refetched on this path too.
      if (limited) refetchAssetViews()
      toast.error(
        limited
          ? t('assets.refreshAllPricesRateLimited', {
              updated: t('assets.refreshAllPricesUpdated', { count: limited.refreshed }),
              skipped: t('assets.refreshAllPricesLeftOut', { count: limited.skipped }),
            })
          : assetErrorMessage(e, t('common.error')),
      )
    },
  })

  const splitSuggestions = useSplitSuggestions()
  const splitSuggestedIds = useMemo(
    () => new Set(splitSuggestions.map((suggestion) => suggestion.asset_id)),
    [splitSuggestions],
  )

  const { data: rawWalletsList } = useQuery({
    queryKey: ['asset-groups'],
    queryFn: () => assetGroups.list(),
  })
  const walletsList = useMemo(() => {
    if (!activeWalletIds) return rawWalletsList
    const allowed = new Set(activeWalletIds)
    return (rawWalletsList ?? []).filter((w) => allowed.has(w.id))
  }, [rawWalletsList, activeWalletIds])

  const createWalletMutation = useMutation({
    mutationFn: (data: { name: string; color: string }) =>
      assetGroups.create({ name: data.name, color: data.color, icon: 'wallet' }),
    onSuccess: (created) => {
      queryClient.refetchQueries({ queryKey: ['asset-groups'] })
      setWalletDialogOpen(false)
      setEditingWallet(null)
      if (pendingAssignWalletToFormRef.current) {
        setFormGroupId(created.id)
        pendingAssignWalletToFormRef.current = false
      }
      toast.success(t('assets.walletCreated'))
    },
    onError: (e) => toast.error(assetErrorMessage(e, t('common.error'))),
  })

  const updateWalletMutation = useMutation({
    mutationFn: ({ id, ...data }: { id: string; name: string; color: string }) =>
      assetGroups.update(id, { name: data.name, color: data.color }),
    onSuccess: () => {
      queryClient.refetchQueries({ queryKey: ['asset-groups'] })
      setWalletDialogOpen(false)
      setEditingWallet(null)
      toast.success(t('assets.walletUpdated'))
    },
    onError: (e) => toast.error(assetErrorMessage(e, t('common.error'))),
  })

  const deleteWalletMutation = useMutation({
    mutationFn: (id: string) => assetGroups.delete(id),
    onSuccess: () => {
      // Deleting a wallet un-groups its assets (backend sets group_id=null).
      queryClient.refetchQueries({ queryKey: ['asset-groups'] })
      queryClient.refetchQueries({ queryKey: ['assets'] })
      queryClient.refetchQueries({ queryKey: ['portfolio-trend'] })
      queryClient.invalidateQueries({ queryKey: ['asset-performance'] })
      // Days before a holding was added (ADR 0080) follow its trades and values.
      queryClient.invalidateQueries({ queryKey: ['price-history', 'gaps'] })
      // A collection's income is that of its wallets.
      queryClient.invalidateQueries({ queryKey: ['asset-incomes'] })
      setDeletingWalletId(null)
      toast.success(t('assets.walletDeleted'))
    },
    onError: (e) => toast.error(assetErrorMessage(e, t('common.error'))),
  })

  const reorderWalletsMutation = useMutation({
    mutationFn: (groupIds: string[]) => assetGroups.reorder(groupIds),
    onMutate: async (groupIds) => {
      await queryClient.cancelQueries({ queryKey: ['asset-groups'], exact: true })
      const previous = queryClient.getQueryData<AssetGroup[]>(['asset-groups'])
      if (previous) {
        queryClient.setQueryData(['asset-groups'], applyWalletOrder(previous, groupIds))
      }
      return { previous }
    },
    onError: (error, _groupIds, context) => {
      if (context?.previous) queryClient.setQueryData(['asset-groups'], context.previous)
      toast.error(assetErrorMessage(error, t('common.error')))
    },
    onSettled: () => queryClient.invalidateQueries({ queryKey: ['asset-groups'] }),
  })

  // The page reads one of two lists, so both take the new order.
  const holdingListKeys = [['assets'], ['assets', 'archived']]
  const reorderHoldingsMutation = useMutation({
    mutationFn: (assetIds: string[]) => assets.reorder(assetIds),
    onMutate: async (assetIds) => {
      const previous = await Promise.all(holdingListKeys.map(async (queryKey) => {
        await queryClient.cancelQueries({ queryKey, exact: true })
        const list = queryClient.getQueryData<Asset[]>(queryKey)
        if (list) queryClient.setQueryData(queryKey, placeInOrder(list, assetIds))
        return { queryKey, list }
      }))
      return { previous }
    },
    onError: (error, _assetIds, context) => {
      for (const { queryKey, list } of context?.previous ?? []) {
        if (list) queryClient.setQueryData(queryKey, list)
      }
      toast.error(assetErrorMessage(error, t('common.error')))
    },
    onSettled: () => queryClient.invalidateQueries({ queryKey: ['assets'] }),
  })

  const sortSensors = useSensors(
    // A few pixels of travel before a drag starts, so a click on the handle stays a click.
    useSensor(SurfacePointerSensor, { activationConstraint: { distance: 6 } }),
    useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates }),
  )

  const moveAssetMutation = useMutation({
    mutationFn: ({ id, groupId }: { id: string; groupId: string | null }) =>
      assets.update(id, { group_id: groupId } as Partial<Asset>),
    onSuccess: () => {
      queryClient.refetchQueries({ queryKey: ['assets'] })
      queryClient.refetchQueries({ queryKey: ['asset-groups'] })
      queryClient.refetchQueries({ queryKey: ['portfolio-trend'] })
      queryClient.invalidateQueries({ queryKey: ['asset-performance'] })
      // Days before a holding was added (ADR 0080) follow its trades and values.
      queryClient.invalidateQueries({ queryKey: ['price-history', 'gaps'] })
      // A collection's income is that of its wallets.
      queryClient.invalidateQueries({ queryKey: ['asset-incomes'] })
      setMovingAsset(null)
      toast.success(t('assets.moved'))
    },
    onError: (e) => toast.error(assetErrorMessage(e, t('common.error'))),
  })

  const renameAssetMutation = useMutation({
    mutationFn: ({ id, displayName }: { id: string; displayName: string | null }) =>
      assets.update(id, { display_name: displayName } as Partial<Asset>),
    onSuccess: () => {
      refetchAssetViews()
      setRenamingAsset(null)
      toast.success(t('assets.renamed'))
    },
    onError: (e) => toast.error(assetErrorMessage(e, t('common.error'))),
  })

  // Compute projected current value for growth_rule preview in the form
  const projectedGrowthValue = useMemo(() => {
    if (formMethod !== 'growth_rule') return null
    const baseAmount = purchasePriceReading.value
    const rate = growthRateReading.value
    if (!baseAmount || !rate || !formGrowthFrequency) return null

    const startDate = formGrowthStartDate || formPurchaseDate
    if (!startDate) return null

    const today = new Date()
    today.setHours(0, 0, 0, 0)
    let current = baseAmount
    let d = new Date(startDate + 'T00:00:00')

    let iterations = 0
    while (iterations < 10000) {
      // Same steps as the backend's _next_due_date: monthly clamps the day to
      // 28 and yearly clamps Feb 29 to Feb 28, so the preview matches what
      // gets saved.
      let next: Date
      if (formGrowthFrequency === 'daily') next = new Date(d.getFullYear(), d.getMonth(), d.getDate() + 1)
      else if (formGrowthFrequency === 'weekly') next = new Date(d.getFullYear(), d.getMonth(), d.getDate() + 7)
      else if (formGrowthFrequency === 'monthly') next = new Date(d.getFullYear(), d.getMonth() + 1, Math.min(d.getDate(), 28))
      else if (formGrowthFrequency === 'yearly') next = new Date(d.getFullYear() + 1, d.getMonth(), d.getMonth() === 1 ? Math.min(d.getDate(), 28) : d.getDate())
      else break
      if (next > today) break
      if (formGrowthType === 'percentage') {
        current = current * (1 + rate / 100)
      } else {
        current = current + rate
      }
      d = next
      iterations++
    }
    return Math.round(current * 100) / 100
  }, [formMethod, purchasePriceReading.value, growthRateReading.value, formGrowthType, formGrowthFrequency, formGrowthStartDate, formPurchaseDate])

  // A sale dated in the future leaves the holding active, and in the total, until that day.
  const activeAssets = useMemo(() => assetsList?.filter(a => !a.is_sold && !a.is_archived) ?? [], [assetsList])
  const soldAssets = assetsList?.filter(a => a.is_sold && !a.is_archived) ?? []
  // Realized result per currency, never converted; primary currency first.
  const soldTotals = (() => {
    const sums = new Map<string, number>()
    for (const a of soldAssets) {
      const amount = getAssetProfit(a)?.amount
      // In cents, so results that cancel out read +0.00 rather than -0.00.
      if (amount != null) sums.set(a.currency, (sums.get(a.currency) ?? 0) + Math.round(amount * 100))
    }
    return [...sums.entries()]
      .map(([currency, cents]): [string, number] => [currency, cents / 100])
      .sort(([a], [b]) => a === userCurrency ? -1 : b === userCurrency ? 1 : a.localeCompare(b))
  })()
  // Performance can measure a holding after it is sold, over the time it was held.
  const performanceHoldings = useMemo(() => assetsList?.filter(a => !a.is_archived) ?? [], [assetsList])
  // Denominator for the "% of portfolio" column: current holdings only, in the
  // user's primary currency, so the active rows add up to 100%. Assets with
  // no resolvable FX rate are left out of the denominator (their rows show
  // a dash) instead of being summed at a fake 1:1 rate (issue #574).
  const portfolioTotalPrimary = getPortfolioTotalPrimary(activeAssets, userCurrency)

  // Currencies of active assets that cannot be converted to the user's
  // display currency: shown in a page-level banner and kept out of totals.
  const unconvertedCurrencies = useMemo(() => {
    const currencies = new Set<string>()
    for (const a of activeAssets) {
      if (a.current_value != null && a.currency !== userCurrency && a.current_value_primary == null) {
        currencies.add(a.currency)
      }
    }
    return [...currencies].sort()
  }, [activeAssets, userCurrency])

  // Debounced ticker search. Runs only when the market-price method is
  // selected and the query is non-trivial — keeps the autocomplete snappy
  // without flooding the yfinance-backed endpoint.
  useEffect(() => {
    // Every path that leaves without issuing a request has to clear the
    // spinner: a search already on the wire had its `ignored` set by the
    // cleanup, so its `finally` never resets it. Clearing the input in the
    // middle of a search used to leave the loading label up forever.
    if (formMethod !== 'market_price') {
      setTickerSearchLoading(false)
      return
    }
    const q = formTickerQuery.trim()
    // Don't search if the field matches the already-selected quote — the
    // user just picked it and we'd spam the endpoint for no reason.
    if (selectedQuote && q === selectedQuote.symbol) {
      setTickerSearchLoading(false)
      return
    }
    if (q.length < 1) {
      setTickerMatches([])
      setTickerSearchLoading(false)
      return
    }
    // A request already on the wire when the query or the currency changes
    // must not answer for the new one: clearTimeout only stops the timer.
    let ignored = false
    setTickerSearchLoading(true)
    const handle = window.setTimeout(async () => {
      try {
        // The display currency lets the backend list the coin's pair in the
        // user's own currency first (issue #621).
        const results = await assets.marketSearch(q, 10, userCurrency)
        if (!ignored) setTickerMatches(results)
      } catch {
        if (!ignored) setTickerMatches([])
      } finally {
        if (!ignored) setTickerSearchLoading(false)
      }
    }, 300)
    return () => {
      ignored = true
      window.clearTimeout(handle)
    }
  }, [formMethod, formTickerQuery, selectedQuote, userCurrency])

  async function pickTickerMatch(match: MarketSymbolMatch) {
    setTickerMatches([])
    setFormTickerQuery(match.symbol)
    setQuoteLoading(true)
    const request = ++quoteRequestRef.current
    try {
      const quote = await assets.marketQuote(match.symbol)
      if (request !== quoteRequestRef.current) return
      setSelectedQuote(quote)
      // Prefill the unit price with the live quote — "buying at market now"
      // is the common case; the user overrides it with their real cost.
      // Trim float noise to the DB's 6-decimal scale (39.41999… → 39.42).
      setFormUnitPrice(formNumberText(quote.price, numberLocaleRef.current, PRICE_PLACES))
      // Auto-fill name/currency from the authoritative quote so the user
      // doesn't have to think about it — they can still edit name after.
      if (!formName || formName === (selectedQuote?.name ?? selectedQuote?.symbol ?? '')) {
        setFormName(quote.name || quote.symbol)
      }
      setFormCurrency(quote.currency)
      // Classify the asset from the quote type (EQUITY → stock, etc.) so
      // the Tipo dropdown lands on something meaningful by default. We
      // skip this when the user already picked a non-default type, so
      // manual overrides stick.
      const suggestedType = assetTypeFromQuoteType(quote.quote_type)
      if (formType === 'other' || formType === 'investment') {
        setFormType(suggestedType)
      }
    } catch {
      if (request !== quoteRequestRef.current) return
      toast.error(t('common.error'))
      setSelectedQuote(null)
    } finally {
      if (request === quoteRequestRef.current) setQuoteLoading(false)
    }
  }

  function resetMarketPriceForm() {
    quoteRequestRef.current += 1
    setFormTickerQuery('')
    setTickerMatches([])
    setSelectedQuote(null)
    setFormUnits('')
    setFormUnitPrice('')
    setQuoteLoading(false)
    setTickerSearchLoading(false)
  }

  // Every way out of the dialog (Cancel, Escape, the overlay) drops a quote
  // still on the wire, so its late error doesn't toast on the page.
  function setAssetDialogOpen(open: boolean) {
    if (!open) {
      quoteRequestRef.current += 1
      setQuoteLoading(false)
    }
    setDialogOpen(open)
  }


  function openCreate() {
    setEditingAsset(null)
    setFormName('')
    setFormType('other')
    setFormCurrency(userCurrency)
    setFormGroupId('')
    setFormMethod('manual')
    setFormPurchaseDate('')
    setFormPurchasePrice('')
    setFormSellDate('')
    setFormSellPrice('')
    setFormCurrentValue('')
    setFormGrowthType('percentage')
    setFormGrowthRate('')
    setFormGrowthFrequency('monthly')
    setFormGrowthStartDate('')
    resetMarketPriceForm()
    setDialogOpen(true)
  }

  function openEdit(asset: Asset) {
    setEditingAsset(asset)
    setFormName(asset.source === 'manual' ? asset.name : (asset.display_name ?? asset.name))
    setFormType(asset.type)
    setFormCurrency(asset.currency)
    setFormGroupId(asset.group_id ?? '')
    setFormMethod(asset.valuation_method)
    setFormPurchaseDate(asset.purchase_date ?? '')
    setFormSellDate(asset.sell_date ?? '')
    setFormCurrentValue('')
    setFormGrowthType(asset.growth_type ?? 'percentage')
    setFormGrowthFrequency(asset.growth_frequency ?? 'monthly')
    setFormGrowthStartDate(asset.growth_start_date ?? '')
    resetMarketPriceForm()
    if (asset.valuation_method === 'market_price' && asset.ticker) {
      setFormTickerQuery(asset.ticker)
      // Synthesize a quote from the cached fields so the preview shows
      // immediately — we skip a round-trip to yfinance on edit open.
      if (asset.last_price != null) {
        setSelectedQuote({
          symbol: asset.ticker,
          name: asset.name,
          exchange: asset.ticker_exchange,
          currency: asset.currency,
          price: asset.last_price,
          quote_type: null,
        })
      }
    }
    fillAssetNumbers(asset, locale)
    setDialogOpen(true)
  }

  /** The stored numbers of the asset being edited, written in `loc`. */
  function fillAssetNumbers(asset: Asset, loc: string) {
    setFormPurchasePrice(formNumberText(asset.purchase_price, loc, MONEY_PLACES))
    setFormSellPrice(formNumberText(asset.sell_price, loc, MONEY_PLACES))
    setFormGrowthRate(formNumberText(asset.growth_rate, loc, RATE_PLACES))
    if (asset.valuation_method === 'market_price' && asset.ticker) {
      setFormUnits(formNumberText(asset.units, loc, UNITS_PLACES))
    }
  }

  const invalidNumberText = t('common.invalidAmount', { example: formatAmountInput(1234.56, numberLocale, 2, 2) })
  // Only the fields the chosen method shows: a draft left in a hidden one
  // (typed before switching to Market price) must not hold Save with a
  // message nobody can see. buildPayload reads the same set.
  const isMarketForm = formMethod === 'market_price'
  const assetNumbersInvalid = !localeSettled
    || (!isMarketForm && (purchasePriceReading.invalid || sellPriceReading.invalid))
    || (!editingAsset && formMethod === 'manual' && currentValueReading.invalid)
    || (formMethod === 'growth_rule' && growthRateReading.invalid)
    || (isMarketForm && unitsReading.invalid)
    || (isMarketForm && !editingAsset && unitPriceReading.invalid)

  // Holdings driven by the transactions ledger: quantity, buy date and cost
  // basis come from the transactions, not from this form.
  const editingIsLedgerBacked = !!editingAsset
    && editingAsset.valuation_method === 'market_price'
    && (editingAsset.average_price != null || (editingAsset.transaction_count ?? 0) > 0)

  function buildPayload() {
    const isMarket = formMethod === 'market_price'
    const ledgerBacked = editingIsLedgerBacked
    const editsProviderLabel = !!editingAsset && editingAsset.source !== 'manual'
    const providerLabelChanged = editsProviderLabel
      && formName !== (editingAsset.display_name ?? editingAsset.name)
    const payload: Record<string, unknown> = {
      ...(!editingAsset || !editsProviderLabel
        ? { name: formName }
        : providerLabelChanged
          ? { display_name: formName }
          : {}),
      type: formType,
      currency: formCurrency,
      group_id: formGroupId || null,
      // Only a create picks how the value is kept: an edit cannot change it
      // (the buttons are disabled and the service drops the field), so sending
      // the stored value back would only let a row outside the accepted set
      // fail every later edit with a 422.
      ...(editingAsset ? {} : { valuation_method: formMethod }),
    }

    // A ledger-backed holding derives its buy date, quantity and cost basis
    // from its transactions, so an edit must not overwrite them.
    if (!ledgerBacked) {
      payload.purchase_date = formPurchaseDate || null
    }

    // Tickers have no total purchase price: the cost basis is derived from
    // the unit-price buy (and then the ledger). Only manual/growth assets
    // carry a total purchase price and sale info. On edit a ticker leaves
    // these fields untouched instead of clearing them.
    if (!isMarket) {
      payload.purchase_price = purchasePriceReading.value
      payload.sell_date = formSellDate || null
      payload.sell_price = sellPriceReading.value
    } else if (!editingAsset) {
      payload.purchase_price = null
      payload.sell_date = null
      payload.sell_price = null
    }

    if (formMethod === 'growth_rule') {
      payload.growth_type = formGrowthType
      payload.growth_rate = growthRateReading.value
      payload.growth_frequency = formGrowthFrequency
      payload.growth_start_date = formGrowthStartDate || null
    }

    if (isMarket) {
      payload.ticker = (selectedQuote?.symbol || formTickerQuery || '').toUpperCase()
      payload.ticker_exchange = selectedQuote?.exchange ?? null
      if (!ledgerBacked) {
        payload.units = unitsReading.value
      }
      // Opening buy price per unit (defaults to the live quote on the server
      // when omitted). Only meaningful on create.
      if (!editingAsset) {
        payload.unit_price = unitPriceReading.value
      }
    }


    if (!editingAsset && formMethod === 'manual' && currentValueReading.value != null) {
      payload.current_value = currentValueReading.value
    }

    return payload
  }

  function hasGrowthParamsChanged(): boolean {
    if (!editingAsset || editingAsset.valuation_method !== 'growth_rule') return false
    return (
      formGrowthType !== (editingAsset.growth_type ?? 'percentage') ||
      growthRateReading.value !== (editingAsset.growth_rate ?? null) ||
      formGrowthFrequency !== (editingAsset.growth_frequency ?? 'monthly') ||
      formGrowthStartDate !== (editingAsset.growth_start_date ?? '') ||
      purchasePriceReading.value !== (editingAsset.purchase_price ?? null) ||
      formPurchaseDate !== (editingAsset.purchase_date ?? '')
    )
  }

  function handleSave() {
    if (assetNumbersInvalid) return
    const payload = buildPayload()

    if (editingAsset) {
      // If growth params changed, ask confirmation before regenerating
      if (hasGrowthParamsChanged() && editingAsset.value_count > 0) {
        setPendingGrowthSave(payload)
        return
      }
      updateMutation.mutate({ id: editingAsset.id, ...payload } as Partial<Asset> & { id: string })
    } else {
      createMutation.mutate(payload as Parameters<typeof assets.create>[0])
    }
  }

  function confirmRegenerateGrowth() {
    if (!editingAsset || !pendingGrowthSave) return
    updateMutation.mutate(
      { id: editingAsset.id, ...pendingGrowthSave, _regenerateGrowth: true } as Partial<Asset> & { id: string },
    )
    setPendingGrowthSave(null)
  }

  // The row's actions, shared by its "⋯" button and its right-click menu.
  function holdingActions(asset: Asset, orderedRows?: Asset[]): AssetRowAction[] {
    if (!canWrite) return []
    const isMarketPriced = asset.valuation_method === 'market_price'
    // A bank connection owns the position (units) even once the holding is
    // priced from the market through a linked ticker.
    const isConnectionSynced = asset.connection_id != null
    const isProviderOwned = isConnectionSynced || (asset.source !== 'manual' && !isMarketPriced)
    const actions: AssetRowAction[] = [
      {
        key: 'edit',
        label: t('common.edit'),
        icon: Pencil,
        onSelect: () => openEdit(asset),
        disabled: isProviderOwned,
        hint: isProviderOwned ? t('assets.syncedReadOnly') : undefined,
      },
    ]
    if (isProviderOwned || asset.source !== 'manual' || asset.display_name != null) {
      actions.push({
        key: 'rename',
        label: t('assets.renameHolding'),
        icon: TextCursorInput,
        onSelect: () => {
          setRenamingAsset(asset)
          setRenameValue(asset.display_name ?? '')
        },
      })
    }
    if (asset.sale_can_be_undone) {
      actions.push({
        key: 'undo-sale',
        label: t('assets.unconfirmedWithdrawal.undo'),
        icon: Undo2,
        onSelect: () => undoSaleMutation.mutate(asset.id),
        disabled: undoSaleMutation.isPending,
      })
    }
    if (isConnectionSynced && !asset.is_sold && (LINKABLE_TICKER_TYPES.has(asset.type) || asset.ticker)) {
      actions.push({ key: 'link-ticker', label: t('assets.linkTicker'), icon: Link2, onSelect: () => setLinkingAsset(asset) })
    }
    if (isMarketPriced) {
      // On a bank-synced holding the trades typed here set its cost; the
      // connection keeps its units, so it needs some reported, and none of
      // its trades may come from the connection (#2683).
      if (takesHandTrades(asset)) {
        actions.push({ key: 'add-transaction', label: t('assets.addTransaction'), icon: Plus, onSelect: () => openAddTransaction(asset.id) })
      }
      // An unconfirmed withdrawal keeps its last value, whatever the quote.
      if (asset.ticker && !asset.is_sold && !asset.unconfirmed_withdrawal) {
        actions.push({
          key: 'refresh-price',
          label: t('assets.refreshPrice'),
          icon: RefreshCw,
          onSelect: () => refreshPriceMutation.mutate(asset.id),
          disabled: refreshPriceMutation.isPending,
        })
      }
    }
    if (orderedRows && orderedRows.length > 1) {
      const index = orderedRows.indexOf(asset)
      actions.push(
        {
          key: 'move-up',
          label: t('assets.moveUp'),
          icon: ChevronUp,
          onSelect: () => moveHolding(orderedRows, index, index - 1),
          disabled: index === 0 || reorderHoldingsMutation.isPending,
        },
        {
          key: 'move-down',
          label: t('assets.moveDown'),
          icon: ChevronDown,
          onSelect: () => moveHolding(orderedRows, index, index + 1),
          disabled: index === orderedRows.length - 1 || reorderHoldingsMutation.isPending,
        },
      )
    }
    actions.push(
      { key: 'move', label: t('assets.moveToWallet'), icon: FolderInput, onSelect: () => setMovingAsset(asset) },
      { key: 'delete', label: t('common.delete'), icon: Trash2, onSelect: () => setDeletingId(asset.id), destructive: true },
    )
    return actions
  }

  // Consolidated holdings table (issue #235). One row per holding (ticker),
  // Investidor10/Status Invest style: Ativo · Quant. · Preço Médio ·
  // Preço Atual · Rentabilidade · Saldo · % da carteira. Market-priced rows
  // are fully populated; holdings with no recorded cost show "—" for the
  // cost-based columns and offer a one-tap way to add their buys.
  function moveHolding(rows: Asset[], from: number, to: number) {
    const span = movedSpan(rows.map(row => row.id), from, to)
    if (span) reorderHoldingsMutation.mutate(span)
  }

  // `order` makes the row movable among `rows`, by its handle or its menu.
  function renderHoldingRow(
    asset: Asset,
    variant: 'holding' | 'sold' = 'holding',
    order?: { rows: Asset[]; drag: DragParts },
  ) {
    const config = getTypeConfig(asset.type)
    const Icon = config.icon
    const isExpanded = expandedId === asset.id
    const isSynced = asset.source !== 'manual'
    const isMarketPriced = asset.valuation_method === 'market_price'
    // A bank connection owns the position (units) even once the holding is
    // priced from the market through a linked ticker.
    const isConnectionSynced = asset.connection_id != null
    const isProviderOwned = isConnectionSynced || (isSynced && !isMarketPriced)
    const hasCost = asset.average_price != null && asset.total_invested != null
    const profit = getAssetProfit(asset)
    const showUnrealized =
      !asset.is_sold &&
      asset.gain_loss != null &&
      asset.realized_gain != null &&
      asset.realized_gain !== 0
    // The part of the total return the holding paid out, before tax. Not
    // "Income": a return of capital and a payout past its ex-date count too.
    const incomeLine = asset.payout_total ? (
      <span className="block text-[10px] text-muted-foreground" data-testid="holding-income">
        {t('assets.payouts')}{' '}
        <span dir="ltr">+{mask(formatCurrency(asset.payout_total, asset.currency, locale))}</span>
      </span>
    ) : null
    const periodPerformance = holdingPerformanceById.get(asset.id)
    // Foreign-currency asset the backend could not convert (no FX rate):
    // keep it out of primary-currency totals and flag it instead.
    const unconverted =
      !asset.is_sold &&
      asset.current_value != null &&
      asset.currency !== userCurrency &&
      asset.current_value_primary == null
    // Archived holdings sit outside the portfolio total, so a share of it
    // would be meaningless (issue #1046).
    const pctOfPortfolio = asset.is_sold || asset.is_archived ? null : getPortfolioShare(asset, portfolioTotalPrimary, userCurrency)
    // A synced holding's trades may still be on their way from the
    // connection, so it gets no warning, only the way to type its buys.
    const canAddBuys = isMarketPriced && !hasCost && !asset.is_sold && takesHandTrades(asset)
    const needsBuys = canAddBuys && !isConnectionSynced
    const needsExchangeRate = exchangeRatesNeedSetup && needsConversion(asset, userCurrency)
    // The API only fills the date while the provider's own figure is on
    // screen, so the row just asks how old it is.
    const staleValueDate =
      isSynced && today ? getStaleProviderValueDate(asset, today) : null

    const label = getAssetLabel(asset)
    const displayName = label.primary
    const actions = holdingActions(asset, order?.rows)

    return (
      <>
        <AssetRowContextMenu actions={actions}>
        <div
          {...order?.drag.surface}
          className="grid items-center gap-2 px-3 py-3 cursor-pointer hover:bg-muted/20 transition-colors text-sm"
          style={{ gridTemplateColumns: variant === 'sold' ? SOLD_GRID : HOLDINGS_GRID }}
          onClick={(e) => {
            // A control inside the row already used this click.
            if (e.defaultPrevented) return
            setExpandedId(isExpanded ? null : asset.id)
          }}
        >
          {/* Ativo */}
          <div className="flex items-center gap-2.5 min-w-0">
            {order && (
              <button
                {...order.drag.handle}
                type="button"
                // A click on the handle is not a click on the row.
                onClick={(e) => e.stopPropagation()}
                className="-mx-1 touch-none cursor-grab rounded-md p-1 text-muted-foreground/60 transition-colors hover:bg-muted hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring active:cursor-grabbing aria-disabled:cursor-default aria-disabled:opacity-30"
                aria-label={t('assets.reorder', { name: displayName })}
                title={t('assets.reorder', { name: displayName })}
              >
                <GripVertical size={14} />
              </button>
            )}
            <AssetIcon logoUrl={asset.logo_url} Icon={Icon} colorClass={config.color} bgClass={config.bg} size={16} tile="w-8 h-8" />
            <div className="min-w-0">
              <div className="flex flex-wrap items-center gap-1.5">
                <span className="font-semibold text-foreground truncate">{displayName}</span>
                {needsBuys && (
                  <Badge
                    variant="outline"
                    className="text-[9px] px-1 py-0 text-amber-600 border-amber-300 bg-amber-50 dark:bg-amber-950/30 gap-0.5 shrink-0"
                    title={t('assets.noPriceWarning')}
                  >
                    <AlertTriangle size={9} />
                    {t('assets.noPriceBadge')}
                  </Badge>
                )}
                {unconverted && (
                  <Badge
                    variant="outline"
                    className="text-[9px] px-1 py-0 text-amber-600 border-amber-300 bg-amber-50 dark:bg-amber-950/30 gap-0.5 shrink-0"
                    title={t('assets.noFxRateTitle')}
                  >
                    <AlertTriangle size={9} />
                    {t('assets.noFxRate')}
                  </Badge>
                )}
                {asset.unconfirmed_withdrawal && (
                  <Hint label={t('assets.unconfirmedWithdrawal.badgeHint')}>
                    <Badge
                      variant="outline"
                      className="text-[9px] px-1 py-0 bg-muted inline-block max-w-full whitespace-normal rounded-lg text-start leading-tight"
                    >
                      {t('assets.unconfirmedWithdrawal.badge')}
                    </Badge>
                  </Hint>
                )}
                {/* The badge above already says why the value stopped. */}
                {staleValueDate && !asset.unconfirmed_withdrawal && (
                  <Badge
                    variant="outline"
                    className="text-[9px] px-1 py-0 text-amber-600 border-amber-300 bg-amber-50 dark:bg-amber-950/30 gap-0.5 shrink-0"
                    title={t('assets.providerValueStaleTitle')}
                  >
                    <AlertTriangle size={9} />
                    {t('assets.providerValueStale', {
                      date: new Date(staleValueDate + 'T00:00:00').toLocaleDateString(dateLocale),
                    })}
                  </Badge>
                )}
                {splitSuggestedIds.has(asset.id) && (
                  <Hint label={t('assets.splitSuggestion.badgeHint')}>
                    <Badge
                      variant="outline"
                      className="text-[9px] px-1 py-0 text-amber-800 border-amber-400 bg-amber-50 dark:text-amber-200 dark:border-amber-700 dark:bg-amber-950/60 inline-block max-w-full whitespace-normal rounded-lg text-start leading-tight"
                    >
                      <AlertTriangle size={9} className="me-0.5 inline-block align-text-bottom" />
                      {t('assets.splitSuggestion.badge')}
                    </Badge>
                  </Hint>
                )}
                {asset.is_sold && variant !== 'sold' && (
                  <Badge variant="outline" className="text-[9px] px-1 py-0 text-rose-600 border-rose-200">{t('assets.sold')}</Badge>
                )}
                {(isProviderOwned || (isMarketPriced && asset.stalled_quote)) && (
                  <span className="inline-flex shrink-0 items-center gap-1">
                    {isProviderOwned && (
                      <Badge variant="outline" className="text-[9px] px-1 py-0 text-sky-600 border-sky-200">{t('assets.synced')}</Badge>
                    )}
                    {isMarketPriced && !asset.is_sold && (
                      <StalledQuoteHint asset={asset} locale={locale} dateLocale={dateLocale} mask={mask} />
                    )}
                  </span>
                )}
              </div>
              <span className="text-[11px] text-muted-foreground truncate block">{label.secondary ?? t(`assets.type${asset.type.replace(/_([a-z])/g, (_, c: string) => c.toUpperCase()).replace(/^./, c => c.toUpperCase())}`)}</span>
            </div>
          </div>
          {variant === 'sold' ? (
            <>
              {/* Período */}
              <div className="tabular-nums">
                {asset.purchase_date ? <span className="block">{new Date(asset.purchase_date + 'T00:00:00').toLocaleDateString(dateLocale)}</span> : <span className="block text-muted-foreground">—</span>}
                {asset.sell_date && (
                  <span className="block text-[11px] text-muted-foreground">→ {new Date(asset.sell_date + 'T00:00:00').toLocaleDateString(dateLocale)}</span>
                )}
              </div>
              {[asset.average_buy_price, asset.average_sell_price, asset.sold_cost, asset.sale_proceeds].map((value, i) => (
                <div key={i} className="text-end tabular-nums">
                  {value != null ? mask(formatCurrency(value, asset.currency, locale)) : <span className="text-muted-foreground">—</span>}
                </div>
              ))}
              {/* Resultado */}
              <div className="text-end tabular-nums">
                {profit ? (
                  <span className={profit.amount >= 0 ? 'text-emerald-600' : 'text-rose-500'}>
                    <span className="block">
                      <span dir="ltr">{profit.amount >= 0 ? '+' : ''}{mask(formatCurrency(profit.amount, asset.currency, locale))}</span>
                    </span>
                    {profit.percentage != null && (
                      <span className="block text-[10px]">
                        {mask(formatPercent(profit.percentage, locale, { signed: true }))}
                      </span>
                    )}
                    {incomeLine}
                  </span>
                ) : <span className="text-muted-foreground">—</span>}
              </div>
            </>
          ) : (
            <>
          {/* Quant. */}
          <div className="text-end tabular-nums text-muted-foreground">
            {asset.units != null ? mask(formatUnits(asset.units, locale)) : '—'}
          </div>
          {/* Preço Médio */}
          <div className="text-end tabular-nums">
            {asset.average_price != null ? mask(formatCurrency(asset.average_price, asset.currency, locale)) : (
              canAddBuys && canWrite ? (
                <button
                  onClick={(e) => { e.stopPropagation(); openAddTransaction(asset.id) }}
                  className="text-[11px] font-medium text-primary hover:underline"
                >
                  + {t('assets.addBuys')}
                </button>
              ) : <span className="text-muted-foreground">—</span>
            )}
          </div>
          {/* Preço Atual */}
          <div className="text-end tabular-nums text-muted-foreground">
            {asset.last_price != null ? mask(formatCurrency(asset.last_price, asset.currency, locale)) : '—'}
          </div>
          {/* Rentabilidade */}
          <div className="text-end tabular-nums">
            {profit ? (
              <span className={profit.amount >= 0 ? 'text-emerald-600' : 'text-rose-500'}>
                <span className="block">
                  <span dir="ltr">{profit.amount >= 0 ? '+' : ''}{mask(formatCurrency(profit.amount, asset.currency, locale))}</span>
                </span>
                {profit.percentage != null && (
                  <span className="block text-[10px]">
                    {mask(formatPercent(profit.percentage, locale, { signed: true }))}
                  </span>
                )}
                {incomeLine}
                {showUnrealized && (
                  <span
                    className="block text-[9px] text-muted-foreground"
                    data-testid="holding-unrealized"
                  >
                    {t('assets.unrealized')}{' '}
                    <span dir="ltr">
                      {asset.gain_loss! >= 0 ? '+' : ''}
                      {mask(formatCurrency(asset.gain_loss!, asset.currency, locale))}
                    </span>
                  </span>
                )}
              </span>
            ) : <span className="text-muted-foreground">—</span>}
          </div>
          {/* Period return, cash-flow adjusted */}
          <div className="text-end tabular-nums">
            {periodPerformance?.period_return_pct != null ? (
              <span
                className={
                  periodPerformance.period_return_pct >= 0
                    ? 'text-emerald-600'
                    : 'text-rose-500'
                }
              >
                {periodPerformance.coverage_reason !== 'period_start' && (
                    <span className="block text-[10px] font-medium text-muted-foreground">
                      {t(
                        periodPerformance.coverage_reason === 'since_added'
                          ? 'assets.performanceSinceAdded'
                          : 'assets.performancePartialHistory',
                      )}
                    </span>
                  )}
                <span className="block">
                  {mask(formatPercent(periodPerformance.period_return_pct, locale, { signed: true }))}
                </span>
                {periodPerformance.contribution_pct != null && (
                  <span
                    className="block text-[10px] text-muted-foreground"
                    title={t('assets.performanceContribution')}
                  >
                    {formatContributionPoints(periodPerformance.contribution_pct)}
                  </span>
                )}
              </span>
            ) : (
              <span className="text-muted-foreground">—</span>
            )}
          </div>
          {/* Saldo */}
          <div className="text-end tabular-nums">
            {asset.current_value != null ? (
              <>
                <span className="inline-flex items-center justify-end gap-1">
                  <span className="font-semibold text-foreground">{mask(formatCurrency(asset.current_value, asset.currency, locale))}</span>
                  {needsExchangeRate && <ExchangeRateSetupIcon from={asset.currency} to={userCurrency} isAdmin={Boolean(user?.is_superuser)} />}
                </span>
                {asset.current_value_primary != null && asset.currency !== userCurrency && (
                  <span className="block text-[10px] text-muted-foreground">{mask(formatCurrency(asset.current_value_primary, userCurrency, locale))}</span>
                )}
                {unconverted && (
                  <span className="block text-[10px] text-amber-600 dark:text-amber-400">{t('assets.noFxRate')}</span>
                )}
              </>
            ) : <span className="text-muted-foreground">—</span>}
          </div>
          {/* % carteira */}
          <div className="text-end tabular-nums text-muted-foreground">
            {pctOfPortfolio != null ? mask(formatPercent(pctOfPortfolio, locale)) : '—'}
          </div>
            </>
          )}
          {/* actions */}
          <div className="flex items-center justify-end gap-0.5">
            {actions.length > 0 && <AssetRowMenuButton label={`${t('common.more')}: ${displayName}`} actions={actions} />}
            {isExpanded ? <ChevronUp size={15} className="text-muted-foreground" /> : <ChevronDown size={15} className="text-muted-foreground" />}
          </div>
        </div>
        </AssetRowContextMenu>

        {isExpanded && (
          // The row is 720px wide and scrolls sideways on a phone; the
          // detail stays pinned to the visible part of the card instead.
          <div data-testid="asset-detail-panel" className="sticky start-0 w-[100cqw]">
          {LOAN_COLLATERAL_TYPES.includes(asset.type) && (
            <PropertyEquitySummary
              asset={asset}
              loans={accountsList ?? []}
              currency={userCurrency}
              locale={locale}
              mask={mask}
            />
          )}
          <WithdrawalNotice asset={asset} canWrite={canWrite} onChanged={refetchAssetViews} />
          {isMarketPriced && (
            <SplitSuggestionNotice
              asset={asset}
              canWrite={canWrite}
              locale={locale}
              dateLocale={dateLocale}
              mask={mask}
              onChanged={refetchAssetViews}
            />
          )}
          {isMarketPriced ? (
            <>
              {/* Value-evolution chart on top, then the buy/sell ledger. */}
              <AssetDetail assetId={asset.id} currency={asset.currency} locale={locale} dateLocale={dateLocale} purchasePrice={asset.purchase_price} purchaseDate={asset.purchase_date} valuationMethod={asset.valuation_method} transactionCount={asset.transaction_count ?? 0} canWrite={canWrite} chartOnly periodPerformance={periodPerformance} formatContributionPoints={formatContributionPoints} />
              <HoldingLedger
                asset={asset}
                locale={locale}
                dateLocale={dateLocale}
                mask={mask}
                canWrite={canWrite && takesHandTrades(asset)}
                onAdd={() => openAddTransaction(asset.id)}
                onChanged={refetchAssetViews}
              />
            </>
          ) : (
            <AssetDetail assetId={asset.id} currency={asset.currency} locale={locale} dateLocale={dateLocale} purchasePrice={asset.purchase_price} purchaseDate={asset.purchase_date} valuationMethod={asset.valuation_method} transactionCount={asset.transaction_count ?? 0} canWrite={canWrite} periodPerformance={periodPerformance} formatContributionPoints={formatContributionPoints} />
          )}
          {/* Payouts move no units, so a synced holding takes them too (#2457). */}
          <AssetIncomeSection asset={asset} canWrite={canWrite} mask={mask} />
          </div>
        )}
      </>
    )
  }

  // Column header for a holdings section — same grid template as the rows.
  // Each column sorts the rows of its table: numbers and dates start
  // descending, the asset column ascending, and a third click returns to the
  // manual order.
  function renderHoldingsHeader(variant: HoldingSortVariant = 'holding') {
    const sort = variant === 'sold' ? soldSort : holdingSort
    const columns: { key: HoldingSortKey | null; label: string; end: boolean }[] = variant === 'sold'
      ? [
          { key: 'asset', label: t('assets.colAsset'), end: false },
          { key: 'dates', label: t('assets.colDates'), end: false },
          { key: 'avgBuy', label: t('assets.colAvgBuyPrice'), end: true },
          { key: 'avgSell', label: t('assets.colAvgSellPrice'), end: true },
          { key: 'invested', label: t('assets.colInvested'), end: true },
          { key: 'proceeds', label: t('assets.colProceeds'), end: true },
          { key: 'result', label: t('assets.colResult'), end: true },
        ]
      : [
          { key: 'asset', label: t('assets.colAsset'), end: false },
          { key: 'quantity', label: t('assets.colQuantity'), end: true },
          { key: 'avgPrice', label: t('assets.colAvgPrice'), end: true },
          { key: 'currentPrice', label: t('assets.colCurrentPrice'), end: true },
          { key: 'return', label: t('assets.colTotalReturn'), end: true },
          // Comes from the period performance, not from the row: not sortable.
          { key: null, label: t('assets.colPeriodReturn'), end: true },
          { key: 'balance', label: t('assets.colBalance'), end: true },
          { key: 'portfolioPct', label: t('assets.colPortfolioPct'), end: true },
        ]
    // Only the header is a table: the rows below are not, so it is one that
    // has a header row and names the list the columns belong to.
    return (
      <div role="table" aria-label={variant === 'sold' ? t('assets.soldAssets') : t('assets.tabHoldings')}>
        <div
          role="row"
          className="grid items-center gap-2 px-3 py-2 text-[10px] font-semibold text-muted-foreground uppercase tracking-wider border-b border-border"
          style={{ gridTemplateColumns: variant === 'sold' ? SOLD_GRID : HOLDINGS_GRID }}
        >
          {columns.map(({ key, label, end }) => {
            if (key === null) {
              return <div key={label} role="columnheader" className={end ? 'text-end' : undefined}>{label}</div>
            }
            const active = sort?.key === key
            return (
              <div
                key={key}
                role="columnheader"
                aria-sort={active ? (sort.direction === 'asc' ? 'ascending' : 'descending') : 'none'}
                className={end ? 'text-end' : undefined}
              >
                <button
                  type="button"
                  onClick={() => toggleSort(variant, key)}
                  className="inline-flex cursor-pointer items-center gap-1 uppercase tracking-wider transition-colors hover:text-foreground"
                >
                  {label}
                  {active && (sort.direction === 'asc' ? <ArrowUp size={12} aria-hidden="true" /> : <ArrowDown size={12} aria-hidden="true" />)}
                  {active && <span className="sr-only">{t(sort.direction === 'asc' ? 'transactions.sortAsc' : 'transactions.sortDesc')}</span>}
                </button>
              </div>
            )
          })}
          <div role="columnheader" aria-label={t('common.more')} />
        </div>
      </div>
    )
  }

  // Wrap a set of holding rows in a horizontally-scrollable table shell so the
  // columns stay aligned (and usable on narrow screens).
  // `orderable` lets someone who can write move the rows of one wallet.
  function renderHoldingsTable(
    rows: Asset[],
    variant: HoldingSortVariant = 'holding',
    { orderable = false }: { orderable?: boolean } = {},
  ) {
    const rowClass = 'border-b border-border last:border-b-0'
    // A sorted table shows its rows in that order, so moving them by hand
    // (drag, Move up / Move down) waits until the sort is cleared.
    const sort = variant === 'sold' ? soldSort : holdingSort
    if (sort) {
      rows = sortHoldings(rows, sort, { currency: userCurrency, totalPrimary: portfolioTotalPrimary }, locale)
    }
    const body = orderable && !sort && canWrite && rows.length > 1 ? (
      <DndContext
        sensors={sortSensors}
        collisionDetection={closestCenter}
        onDragEnd={({ active, over }: DragEndEvent) => {
          if (!over) return
          moveHolding(rows, rows.findIndex(row => row.id === active.id), rows.findIndex(row => row.id === over.id))
        }}
      >
        <SortableContext items={rows.map(row => row.id)} strategy={verticalListSortingStrategy}>
          {rows.map((row) => (
            <Sortable key={row.id} id={row.id} disabled={reorderHoldingsMutation.isPending} className={rowClass}>
              {(drag) => renderHoldingRow(row, variant, { rows, drag })}
            </Sortable>
          ))}
        </SortableContext>
      </DndContext>
    ) : (
      rows.map((row) => <div key={row.id} className={rowClass}>{renderHoldingRow(row, variant)}</div>)
    )
    return (
      // A container, so an opened holding's detail can take the card's
      // visible width (100cqw) instead of the 720px the columns need.
      <div className="@container rounded-xl border border-border bg-card shadow-sm overflow-x-auto">
        <div className="min-w-[720px]">
          {renderHoldingsHeader(variant)}
          {body}
        </div>
      </div>
    )
  }

  // Bucket active assets by group_id so each wallet renders with its
  // total and collapse toggle. Un-grouped actives go under a synthetic
  // bucket rendered at the end.
  const assetsByGroup = useMemo(() => {
    const map = new Map<string | null, Asset[]>()
    for (const a of activeAssets) {
      const key = a.group_id ?? null
      if (!map.has(key)) map.set(key, [])
      map.get(key)!.push(a)
    }
    return map
  }, [activeAssets])

  const sortedWallets = useMemo(() => {
    return (walletsList ?? []).slice().sort(compareWallets)
  }, [walletsList])

  // Performance tells a deleted wallet or holding (dropped from a saved or
  // remembered selection) from one the collection hides or that is archived
  // (kept), so it needs the whole workspace, archived holdings included.
  // Both reads name the workspace, in the key and on the request: another tab
  // switching workspace changes the shared default, and an inventory from the
  // wrong workspace would prune this one's remembered selection. Each opening
  // of Performance is its own read (the opening time is in the key): a copy
  // cached earlier, or a request still running from the last visit, can miss
  // a wallet or holding created meanwhile and would drop it from the selection.
  const inventoryWorkspaceId = workspace?.id ?? null
  const inventoryAssetsQuery = useQuery({
    queryKey: ['assets', 'including-archived', inventoryWorkspaceId, performanceOpenedAt],
    queryFn: () => assets.list(true, inventoryWorkspaceId),
    enabled: activeTab === 'performance' && !!inventoryWorkspaceId,
  })
  const inventoryWalletsQuery = useQuery({
    queryKey: ['asset-groups', 'inventory', inventoryWorkspaceId, performanceOpenedAt],
    queryFn: () => assetGroups.list(inventoryWorkspaceId),
    enabled: activeTab === 'performance' && !!inventoryWorkspaceId,
  })
  const inventoryAssets = inventoryAssetsQuery.data
  const inventoryWallets = inventoryWalletsQuery.data
  const performanceInventory = useMemo(
    () =>
      inventoryAssets && inventoryWallets
        ? {
            walletIds: inventoryWallets.map((wallet) => wallet.id),
            assetIds: inventoryAssets.map((asset) => asset.id),
          }
        : null,
    [inventoryAssets, inventoryWallets],
  )
  const inventoryError = inventoryAssetsQuery.isError || inventoryWalletsQuery.isError
  const retryInventory = () => {
    if (inventoryAssetsQuery.isError) void inventoryAssetsQuery.refetch()
    if (inventoryWalletsQuery.isError) void inventoryWalletsQuery.refetch()
  }

  const ungroupedAssets = assetsByGroup.get(null) ?? []

  function toggleWalletCollapse(id: string) {
    setCollapsedWallets(prev => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }

  function openCreateWallet() {
    setEditingWallet(null)
    setWalletFormName('')
    setWalletFormColor('#0EA5E9')
    setWalletDialogOpen(true)
  }

  function openEditWallet(wallet: AssetGroup) {
    setEditingWallet(wallet)
    setWalletFormName(wallet.name)
    setWalletFormColor(wallet.color)
    setWalletDialogOpen(true)
  }

  function handleSaveWallet() {
    const name = walletFormName.trim()
    if (!name) return
    if (editingWallet) {
      updateWalletMutation.mutate({ id: editingWallet.id, name, color: walletFormColor })
    } else {
      createWalletMutation.mutate({ name, color: walletFormColor })
    }
  }

  function moveWallet(from: number, to: number) {
    const span = movedSpan(sortedWallets.map(wallet => wallet.id), from, to)
    if (span) reorderWalletsMutation.mutate(span)
  }

  function handleWalletDragEnd({ active, over }: DragEndEvent) {
    if (!over) return
    moveWallet(
      sortedWallets.findIndex(wallet => wallet.id === active.id),
      sortedWallets.findIndex(wallet => wallet.id === over.id),
    )
  }

  function renderWalletSection(
    wallet: AssetGroup,
    walletAssets: Asset[],
    walletIndex: number,
    drag: DragParts,
  ) {
    const isCollapsed = collapsedWallets.has(wallet.id)
    const isSynced = wallet.source !== 'manual'
    // Sum in the user's primary currency. Fall back to the wallet's own
    // rollup if the per-asset sum is empty (rollup already excludes
    // unconvertible assets, so it agrees with this one).
    const total =
      walletAssets.reduce((s, a) => s + (getAssetValuePrimary(a, userCurrency) ?? 0), 0) ||
      wallet.current_value_primary ||
      0
    // Native values of assets the backend could not convert (no FX rate),
    // grouped by currency and listed below the total. They are deliberately
    // NOT added to the number above: that would mix unconverted currencies
    // (issue #574).
    const unconvertedSums = new Map<string, number>()
    for (const a of walletAssets) {
      if (getAssetValuePrimary(a, userCurrency) == null && a.current_value != null && a.currency !== userCurrency) {
        unconvertedSums.set(a.currency, (unconvertedSums.get(a.currency) ?? 0) + Number(a.current_value))
      }
    }

    // Only show the institution as a subtitle when it's actually
    // additional information — if the user hasn't renamed the wallet,
    // name and institution are identical and the subtitle would be
    // redundant noise.
    const showInstitutionSubtitle =
      !!wallet.institution_name && wallet.institution_name !== wallet.name

    return (
      <>
        <div {...drag.surface} className="flex items-center gap-3 px-1">
          {canWrite && sortedWallets.length > 1 && (
            <button
              {...drag.handle}
              // Marked aria-disabled by the sortable while saving, never `disabled`:
              // that would drop keyboard focus right after a drop.
              type="button"
              className="-me-1 touch-none cursor-grab rounded-md p-1 text-muted-foreground/60 transition-colors hover:bg-muted hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring active:cursor-grabbing aria-disabled:cursor-default aria-disabled:opacity-30"
              aria-label={t('assets.reorder', { name: wallet.name })}
              title={t('assets.reorder', { name: wallet.name })}
            >
              <GripVertical size={15} />
            </button>
          )}
          <button
            onClick={() => toggleWalletCollapse(wallet.id)}
            className="flex items-center gap-2 flex-1 min-w-0 group"
          >
            {isCollapsed ? (
              <ChevronRight size={14} className="text-muted-foreground" />
            ) : (
              <ChevronDown size={14} className="text-muted-foreground" />
            )}
            <div
              className="w-6 h-6 rounded-md flex items-center justify-center shrink-0"
              style={{ backgroundColor: `${wallet.color}20` }}
            >
              <Wallet size={13} style={{ color: wallet.color }} />
            </div>
            <div className="flex flex-col items-start min-w-0 flex-1">
              <div className="flex items-center gap-2 min-w-0 w-full">
                <span className="text-sm font-semibold text-foreground truncate">{wallet.name}</span>
                <span className="text-xs text-muted-foreground shrink-0">
                  · {walletAssets.length} {t('assets.itemsCount')}
                </span>
              </div>
              {showInstitutionSubtitle && (
                <span className="text-[11px] text-muted-foreground truncate flex items-center gap-1">
                  <RefreshCw size={9} />
                  {t('assets.syncedFrom', { source: wallet.institution_name })}
                </span>
              )}
            </div>
          </button>
          <div className="flex flex-col items-end shrink-0">
            <span className="text-sm font-bold tabular-nums text-foreground">
              {mask(formatCurrency(total, userCurrency, locale))}
            </span>
            {[...unconvertedSums.entries()].map(([currency, amount]) => (
              <span key={currency} className="text-[10px] text-amber-600 dark:text-amber-400 tabular-nums">
                + {mask(formatCurrency(amount, currency, locale))} {currency} · {t('assets.noFxRate')}
              </span>
            ))}
          </div>
          {canWrite && (
            <DropdownMenu>
              <DropdownMenuTrigger asChild>
                <button
                  type="button"
                  className="rounded-lg p-1 text-muted-foreground transition-colors hover:bg-muted hover:text-foreground"
                  aria-label={`${t('common.more')}: ${wallet.name}`}
                  title={t('common.more')}
                >
                  <EllipsisVertical size={14} />
                </button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="end" className="w-44">
                {sortedWallets.length > 1 && (
                  <>
                    <DropdownMenuItem
                      disabled={walletIndex === 0 || reorderWalletsMutation.isPending}
                      onSelect={() => moveWallet(walletIndex, walletIndex - 1)}
                    >
                      <ChevronUp />
                      {t('assets.moveUp')}
                    </DropdownMenuItem>
                    <DropdownMenuItem
                      disabled={walletIndex === sortedWallets.length - 1 || reorderWalletsMutation.isPending}
                      onSelect={() => moveWallet(walletIndex, walletIndex + 1)}
                    >
                      <ChevronDown />
                      {t('assets.moveDown')}
                    </DropdownMenuItem>
                    <DropdownMenuSeparator />
                  </>
                )}
                <DropdownMenuItem onSelect={() => openEditWallet(wallet)}>
                  <Pencil />
                  {t('assets.editWallet')}
                </DropdownMenuItem>
                {!isSynced && (
                  <DropdownMenuItem variant="destructive" onSelect={() => setDeletingWalletId(wallet.id)}>
                    <Trash2 />
                    {t('assets.deleteWallet')}
                  </DropdownMenuItem>
                )}
              </DropdownMenuContent>
            </DropdownMenu>
          )}
        </div>
        {!isCollapsed && walletAssets.length > 0 && (
          <div className="ps-4">
            {renderHoldingsTable(walletAssets, 'holding', { orderable: true })}
          </div>
        )}
        {!isCollapsed && walletAssets.length === 0 && (
          <div className="ps-4 py-3 text-xs text-muted-foreground italic">
            {t('assets.emptyWallet')}
          </div>
        )}
      </>
    )
  }

  return (
    <div className="space-y-6">
      <PageHeader
        section={<span className="hidden sm:inline">{t('assets.title')}</span>}
        title={t('assets.title')}
        action={
          canWrite && compact ? (
            <div className="flex items-center gap-2">
              <Button onClick={openCreate} className="min-h-11 gap-1.5">
                <Plus size={16} />
                {t('assets.addAsset')}
              </Button>
              <DropdownMenu>
                <DropdownMenuTrigger asChild>
                  <Button
                    variant="outline"
                    size="icon"
                    className="size-11"
                    aria-label={t('invoices.moreActions')}
                  >
                    <EllipsisVertical size={16} />
                  </Button>
                </DropdownMenuTrigger>
                <DropdownMenuContent align="end">
                  <DropdownMenuItem className="min-h-11" onSelect={openCreateWallet}>
                    <Wallet size={16} />
                    {t('assets.newWallet')}
                  </DropdownMenuItem>
                  <DropdownMenuItem className="min-h-11" onSelect={() => navigate('/import?tab=investments')}>
                    <Upload size={16} />
                    {t('assetImport.action')}
                  </DropdownMenuItem>
                  <DropdownMenuItem
                    className="min-h-11"
                    onSelect={() => refreshAllPricesMutation.mutate(workspace?.id ?? null)}
                    disabled={refreshAllPricesMutation.isPending}
                  >
                    <RefreshCw size={16} />
                    {t('assets.refreshAllPrices')}
                  </DropdownMenuItem>
                </DropdownMenuContent>
              </DropdownMenu>
            </div>
          ) : canWrite ? (
            <div className="flex flex-wrap items-center gap-2">
              <Button
                onClick={() => refreshAllPricesMutation.mutate(workspace?.id ?? null)}
                variant="outline"
                className="gap-1.5"
                disabled={refreshAllPricesMutation.isPending}
                title={t('assets.refreshAllPrices')}
              >
                <RefreshCw
                  size={16}
                  className={refreshAllPricesMutation.isPending ? 'animate-spin' : ''}
                />
                {t('assets.refreshAllPrices')}
              </Button>
              <Button onClick={() => navigate('/import?tab=investments')} variant="outline" className="gap-1.5">
                <Upload size={16} />
                {t('assetImport.action')}
              </Button>
              <Button onClick={openCreateWallet} variant="outline" className="gap-1.5">
                <Wallet size={16} />
                {t('assets.newWallet')}
              </Button>
              <Button onClick={openCreate} className="gap-1.5">
                <Plus size={16} />
                {t('assets.addAsset')}
              </Button>
            </div>
          ) : undefined
        }
      />

      {/* Holdings (consolidated by ticker) vs. the buy/sell ledger (#235) */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        {/* One row in every language: on a phone it fills the width, and labels
            that don't fit scroll by swipe, as on Reports and Notifications. */}
        <div
          ref={tabBarRef}
          className="w-full overflow-x-auto rounded-lg border border-border bg-muted/40 [scrollbar-width:none] [&::-webkit-scrollbar]:hidden sm:w-auto sm:max-w-full"
          data-testid="assets-tab-bar"
        >
          <div className="flex w-max min-w-full items-center p-0.5 sm:gap-1">
            {ASSETS_TABS.map((tab) => (
              <button
                key={tab}
                onClick={() => setActiveTab(tab)}
                aria-pressed={activeTab === tab}
                className={`inline-flex min-h-11 min-w-11 grow shrink-0 items-center justify-center gap-1.5 whitespace-nowrap rounded-md px-2 py-1.5 text-xs font-medium transition-colors focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-ring sm:min-h-0 sm:min-w-0 sm:grow-0 sm:px-3 ${activeTab === tab ? 'bg-card text-foreground shadow-sm' : 'text-muted-foreground hover:text-foreground'}`}
              >
                {tab === 'performance' && <Activity size={14} className="hidden sm:block" />}
                {t(ASSETS_TAB_LABELS[tab])}
              </button>
            ))}
          </div>
        </div>
        {/* Archived holdings never enter performance or income, and the toggle is only
            shown when archived holdings exist (or while already on so it can be
            turned back off). */}
        {activeTab !== 'performance' && activeTab !== 'income' && (canShowArchived || showArchived) && (
          <label className="flex items-center gap-2 text-xs text-muted-foreground">
            <input
              type="checkbox"
              checked={showArchived}
              onChange={(e) => toggleArchived(e.target.checked)}
              className="h-3.5 w-3.5 rounded border-border accent-primary"
            />
            {t('assets.showArchived')}
          </label>
        )}
      </div>

      {activeTab === 'holdings' && holdingsPerformance.isError && (
        <div
          role="alert"
          className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-sm text-amber-800 dark:border-amber-900/50 dark:bg-amber-950/30 dark:text-amber-200"
        >
          <span>{t('assets.performanceLoadError')}</span>
          <Button
            size="sm"
            variant="outline"
            onClick={() => holdingsPerformance.refetch()}
            disabled={holdingsPerformance.isFetching}
          >
            {t('common.retry')}
          </Button>
        </div>
      )}

      {activeTab === 'transactions' ? (
        <AssetTransactionsTab
          holdings={assetsList ?? []}
          wallets={sortedWallets}
          locale={locale}
          dateLocale={dateLocale}
          mask={mask}
          canWrite={canWrite}
          onChanged={refetchAssetViews}
        />
      ) : activeTab === 'income' && workspace ? (
        <AssetIncomeTab
          key={workspace.id}
          workspaceId={workspace.id}
          assetGroupIds={activeWalletIds}
          currency={userCurrency}
          range={portfolioRange}
          onRangeChange={selectPortfolioRange}
          startDate={incomeStartDate(portfolioRange, today ?? localDateString(), fiscalYearStartMonth)}
          canWrite={canWrite}
        />
      ) : activeTab === 'performance' && workspace ? (
        <PortfolioPerformance
          key={workspace.id}
          workspaceId={workspace.id}
          assetGroupIds={activeWalletIds}
          holdings={performanceHoldings}
          wallets={sortedWallets}
          inventory={performanceInventory}
          inventoryError={inventoryError}
          onRetryInventory={retryInventory}
          locale={locale}
          dateLocale={dateLocale}
          mask={mask}
          canWrite={canWrite}
          canManage={canManage}
          period={portfolioRange === 'all' ? 'max' : portfolioRange}
          onPeriodChange={(next) => selectPortfolioRange(next === 'max' ? 'all' : next)}
          requestedStartDate={performanceWindow?.from}
          requestedEndDate={performanceWindow?.to}
        />
      ) : (
      <>
      {/* Assets that have no resolvable FX rate are left out of the totals
          below; explain that so the numbers do not look wrong (issue #574).
          One warning only: when no rate provider is configured, the same
          box says so and offers the way to set it up. */}
      {(unconvertedCurrencies.length > 0 || exchangeRatesNeedSetup) && (
        <div role="status" className="flex items-start gap-2 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2.5 text-xs text-amber-800 dark:border-amber-900/50 dark:bg-amber-950/30 dark:text-amber-200">
          <AlertTriangle size={14} className="mt-0.5 shrink-0" aria-hidden="true" />
          <div className="flex min-w-0 flex-1 flex-col gap-1 sm:flex-row sm:items-start sm:justify-between sm:gap-3">
            <span>
              {unconvertedCurrencies.length > 0
                ? t('assets.fxRateMissing', { currencies: unconvertedCurrencies.join(', ') })
                : t('assets.exchangeRateSetupWarning')}
            </span>
            {exchangeRatesNeedSetup && <ExchangeRateSetupAction isAdmin={Boolean(user?.is_superuser)} />}
          </div>
        </div>
      )}

      {/* Portfolio Chart */}
      {portfolioData && portfolioData.trend.length > 0 && (
        <PortfolioChart
          data={portfolioData}
          invested={invested}
          wallets={sortedWallets}
          currency={userCurrency}
          locale={locale}
          dateLocale={dateLocale}
          mask={mask}
          today={today ?? localDateString()}
          fyStartMonth={(workspace?.tax_jurisdiction ?? '').toUpperCase() === 'IN' ? 4 : 1}
          rangeKey={portfolioRange}
          onRangeChange={selectPortfolioRange}
        />
      )}

      {isLoading ? (
        <div className="space-y-3">
          {Array.from({ length: 3 }).map((_, i) => <Skeleton key={i} className="h-16 rounded-xl" />)}
        </div>
      ) : (
        <div className="space-y-6">
          {/* Wallets (active assets grouped) */}
          {(sortedWallets.length > 0 || ungroupedAssets.length > 0) && (
            <div className="space-y-4">
              <DndContext sensors={sortSensors} collisionDetection={closestCenter} onDragEnd={handleWalletDragEnd}>
                <SortableContext items={sortedWallets.map(w => w.id)} strategy={verticalListSortingStrategy}>
                  {sortedWallets.map((w, index) => (
                    <Sortable
                      key={w.id}
                      id={w.id}
                      // The header drags without the handle, so it must not for a
                      // viewer or a single wallet.
                      disabled={!canWrite || sortedWallets.length < 2 || reorderWalletsMutation.isPending}
                      className="space-y-2 rounded-xl"
                    >
                      {(drag) => renderWalletSection(w, assetsByGroup.get(w.id) ?? [], index, drag)}
                    </Sortable>
                  ))}
                </SortableContext>
              </DndContext>

              {ungroupedAssets.length > 0 && (
                <div className="space-y-2">
                  <h3 className="text-xs font-semibold text-muted-foreground uppercase tracking-wider px-1">
                    {sortedWallets.length > 0 ? t('assets.ungrouped') : t('assets.activeAssets')}
                  </h3>
                  {renderHoldingsTable(ungroupedAssets, 'holding', { orderable: true })}
                </div>
              )}
            </div>
          )}

          {/* Sold Assets */}
          {soldAssets.length > 0 && (
            <div className="space-y-2">
              <h3>
              <button
                type="button"
                onClick={() => toggleSold(!showSold)}
                aria-expanded={showSold}
                className="flex w-full items-center gap-2 px-1 text-start"
              >
                {showSold ? <ChevronDown size={14} className="text-muted-foreground" /> : <ChevronRight size={14} className="text-muted-foreground" />}
                <span className="text-xs font-semibold text-muted-foreground uppercase tracking-wider">
                  {t('assets.soldAssets')}
                </span>
                <span className="text-xs text-muted-foreground">· {soldAssets.length} {t('assets.itemsCount')}</span>
                {soldTotals.length > 0 && (
                  <span className="ms-auto flex flex-wrap justify-end gap-x-2 text-xs tabular-nums" title={t('assets.soldTotalsTitle')}>
                    <span className="text-muted-foreground">{t('assets.colResult')}</span>
                    {soldTotals.map(([currency, amount]) => (
                      <span key={currency} dir="ltr" className={amount >= 0 ? 'text-emerald-600' : 'text-rose-500'}>
                        {amount >= 0 ? '+' : ''}{mask(formatCurrency(amount, currency, locale))}
                      </span>
                    ))}
                  </span>
                )}
              </button>
              </h3>
              {showSold && renderHoldingsTable(soldAssets, 'sold')}
            </div>
          )}

          {archivedFailed && (
            <div role="status" className="flex items-center gap-2 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2.5 text-xs text-amber-800 dark:border-amber-900/50 dark:bg-amber-950/30 dark:text-amber-200">
              <AlertTriangle size={14} className="shrink-0" aria-hidden="true" />
              <span className="flex-1">{t('assets.archivedLoadFailed')}</span>
              <button
                onClick={() => void withArchived.refetch()}
                className="rounded-md border border-current px-2.5 py-1 font-medium"
              >
                {t('common.retry')}
              </button>
            </div>
          )}

          {/* Archived holdings: kept apart from wallets, totals and the
              portfolio share, and dimmed so they read as inactive. */}
          {archivedAssets.length > 0 && (
            <div className="space-y-2 opacity-60">
              <h3 className="text-xs font-semibold text-muted-foreground uppercase tracking-wider px-1">
                {t('assets.archivedAssets')}
              </h3>
              <p className="px-1 text-xs text-muted-foreground">{t('assets.archivedNotCounted')}</p>
              {renderHoldingsTable(archivedAssets)}
            </div>
          )}

          {activeAssets.length === 0 && soldAssets.length === 0 && archivedAssets.length === 0 && !archivedFailed && (
            <div className="bg-card rounded-xl border border-border shadow-sm overflow-hidden text-center py-16 text-muted-foreground">
              <Package size={32} className="mx-auto mb-2 opacity-50" />
              <p>{t('assets.noAssets')}</p>
              {/* A portfolio that is entirely archived reads as empty here
                  (issue #1046), so the way to it starts from this box. */}
              {!showArchived && canShowArchived && (
                <button
                  onClick={() => toggleArchived(true)}
                  className="mt-3 rounded-md border border-border px-3 py-1.5 text-xs font-medium text-foreground hover:bg-muted"
                >
                  {t('assets.showArchived')}
                </button>
              )}
            </div>
          )}
        </div>
      )}
      </>
      )}

      {/* Create/Edit Dialog */}
      <Dialog open={dialogOpen} onOpenChange={setAssetDialogOpen}>
        <DialogContent className="max-w-lg max-h-[90vh] overflow-y-auto">
          <DialogHeader>
            <DialogTitle>{editingAsset ? t('assets.editAsset') : t('assets.addAsset')}</DialogTitle>
          </DialogHeader>
          <div className="space-y-4 min-w-0">
            {/* Name */}
            <div className="space-y-2">
              <Label htmlFor="asset-name">{t('assets.name')}</Label>
              <Input id="asset-name" value={formName} onChange={e => setFormName(e.target.value)} />
            </div>

            {/* Wallet picker — lets users place the asset in a specific
                wallet at creation time instead of dropping it in
                "Ungrouped" and moving it after (issue #138). */}
            <div className="space-y-2">
              <div className="flex items-center justify-between">
                <Label>{t('assets.wallet')}</Label>
                <button
                  type="button"
                  className="text-xs font-medium text-primary hover:underline disabled:opacity-50 disabled:no-underline"
                  disabled={createWalletMutation.isPending}
                  onClick={() => {
                    pendingAssignWalletToFormRef.current = true
                    openCreateWallet()
                  }}
                >
                  + {t('assets.newWallet')}
                </button>
              </div>
              <select
                className="bg-card border border-border focus:outline-none focus:ring-2 focus:ring-primary px-3 py-2 rounded-lg text-foreground text-sm w-full"
                value={formGroupId}
                onChange={e => setFormGroupId(e.target.value)}
              >
                <option value="">{t('assets.noWallet')}</option>
                {sortedWallets.map(w => (
                  <option key={w.id} value={w.id}>{w.name}</option>
                ))}
              </select>
            </div>

            {/* Type + Currency */}
            <div className="grid grid-cols-2 gap-4">
              <div className="space-y-2">
                <Label>{t('assets.type')}</Label>
                <select
                  className="bg-card border border-border focus:outline-none focus:ring-2 focus:ring-primary px-3 py-2 rounded-lg text-foreground text-sm w-full"
                  value={formType}
                  onChange={e => setFormType(e.target.value)}
                >
                  {ASSET_TYPES.map(at => (
                    <option key={at} value={at}>
                      {t(`assets.type${at.replace(/_([a-z])/g, (_, c: string) => c.toUpperCase()).replace(/^./, c => c.toUpperCase())}`)}
                    </option>
                  ))}
                </select>
              </div>
              <div className="space-y-2">
                <Label>{t('assets.currency')}</Label>
                <select
                  className="bg-card border border-border focus:outline-none focus:ring-2 focus:ring-primary px-3 py-2 rounded-lg text-foreground text-sm w-full disabled:opacity-60 disabled:cursor-not-allowed"
                  value={formCurrency}
                  disabled={formMethod === 'market_price'}
                  onChange={e => setFormCurrency(e.target.value)}
                >
                  {(supportedCurrencies ?? [{ code: userCurrency, symbol: userCurrency, name: userCurrency, flag: '' }]).map((c) => (
                    <option key={c.code} value={c.code}>{c.flag} {c.name}</option>
                  ))}
                </select>
              </div>
            </div>

            {/* Valuation Method — locked on edit */}
            <div className="space-y-2">
              <Label>{t('assets.valuationMethod')}</Label>
              <div className="grid gap-2 grid-cols-3">
                {VALUATION_METHODS.map(m => (
                  <button
                    key={m}
                    type="button"
                    disabled={!!editingAsset}
                    className={`px-3 py-2.5 rounded-lg text-sm font-medium border transition-all ${
                      formMethod === m
                        ? 'border-primary bg-primary/10 text-primary shadow-sm'
                        : 'border-border text-muted-foreground hover:border-primary/50 hover:bg-muted/50'
                    } ${editingAsset ? 'opacity-50 cursor-not-allowed' : ''}`}
                    onClick={() => {
                      if (editingAsset || m === formMethod) return
                      // A quote still on the wire belongs to the old method.
                      quoteRequestRef.current += 1
                      setQuoteLoading(false)
                      setFormMethod(m)
                    }}
                  >
                    {m === 'market_price'
                      ? t('assets.marketPrice')
                      : m === 'growth_rule'
                        ? t('assets.growthRule')
                        : t('assets.manual')}
                  </button>
                ))}
              </div>
            </div>

            {/* Market Price (yfinance) — ticker search + quantity */}
            {formMethod === 'market_price' && (
              <div className="space-y-3 p-3.5 rounded-xl border border-primary/20 bg-primary/5">
                <div className="space-y-2">
                  <Label>{t('assets.ticker')}</Label>
                  <div className="relative">
                    <Input
                      placeholder={t('assets.tickerPlaceholder')}
                      value={formTickerQuery}
                      disabled={!!editingAsset}
                      onChange={e => {
                        setFormTickerQuery(e.target.value)
                        // A quote still on the wire was asked for the old
                        // text: drop it.
                        quoteRequestRef.current += 1
                        setQuoteLoading(false)
                        // Clear the quote so we don't keep the old preview
                        // while the user is editing the symbol — prevents
                        // a stale price from being saved accidentally.
                        if (selectedQuote && e.target.value.toUpperCase() !== selectedQuote.symbol) {
                          setSelectedQuote(null)
                        }
                      }}
                    />
                    {tickerMatches.length > 0 && !editingAsset && (
                      <div className="absolute z-20 mt-1 w-full max-h-60 overflow-y-auto rounded-lg border border-border bg-popover shadow-lg">
                        {tickerMatches.map(match => {
                          // Tesouro bonds carry an internal TD:* symbol — show
                          // the readable name instead of the hash for those.
                          const isBond = match.symbol.startsWith('TD:')
                          return (
                          <button
                            key={`${match.symbol}-${match.exchange ?? ''}`}
                            type="button"
                            onClick={() => pickTickerMatch(match)}
                            className="flex flex-col w-full text-start px-3 py-2 hover:bg-muted transition-colors"
                          >
                            <div className="flex items-center justify-between gap-2">
                              <span className="font-semibold text-sm truncate">{isBond ? (match.name ?? match.symbol) : match.symbol}</span>
                              {match.exchange && (
                                <span className="text-xs text-muted-foreground shrink-0">{match.exchange}</span>
                              )}
                            </div>
                            {match.name && !isBond && (
                              <span className="text-xs text-muted-foreground truncate">{match.name}</span>
                            )}
                          </button>
                          )
                        })}
                      </div>
                    )}
                    {tickerSearchLoading && (
                      <span className="absolute end-3 top-1/2 -translate-y-1/2 text-xs text-muted-foreground pointer-events-none">
                        {t('common.loading')}
                      </span>
                    )}
                  </div>
                </div>

                {selectedQuote && (
                  <div className="rounded-lg border border-border bg-card p-3 text-sm">
                    <div className="flex items-center justify-between">
                      <div className="flex flex-col min-w-0">
                        <span className="font-semibold truncate">{selectedQuote.symbol.startsWith('TD:') ? (selectedQuote.name ?? selectedQuote.symbol) : selectedQuote.symbol}</span>
                        {selectedQuote.name && !selectedQuote.symbol.startsWith('TD:') && (
                          <span className="text-xs text-muted-foreground truncate">{selectedQuote.name}</span>
                        )}
                        {/* Staleness hint — only meaningful when editing an
                            existing asset (last_price_at is set). Hidden
                            during create because the quote is inline-live. */}
                        {editingAsset?.last_price_at && (
                          <span className="text-[10px] text-muted-foreground mt-0.5">
                            {t('assets.lastUpdated', { when: formatRelativeTime(editingAsset.last_price_at, dateLocale) })}
                          </span>
                        )}
                      </div>
                      <div className="flex items-center gap-2 shrink-0">
                        <div className="text-end">
                          <div className="text-base font-bold tabular-nums">
                            {formatCurrency(selectedQuote.price, selectedQuote.currency, locale)}
                          </div>
                          {selectedQuote.exchange && (
                            <div className="text-[10px] text-muted-foreground uppercase tracking-wide">
                              {selectedQuote.exchange}
                            </div>
                          )}
                        </div>
                        {/* Manual refresh — only on edit. Daily cron handles
                            the rest; this button is the escape hatch when a
                            user wants a fresh quote right now. */}
                        {editingAsset && (
                          <button
                            type="button"
                            onClick={() => refreshPriceMutation.mutate(editingAsset.id)}
                            disabled={refreshPriceMutation.isPending}
                            title={t('assets.refreshPrice')}
                            className="p-1.5 rounded-md text-muted-foreground hover:text-primary hover:bg-primary/10 transition-colors disabled:opacity-40 disabled:cursor-not-allowed"
                          >
                            <RefreshCw
                              size={14}
                              className={refreshPriceMutation.isPending ? 'animate-spin' : ''}
                            />
                          </button>
                        )}
                      </div>
                    </div>
                  </div>
                )}

                {!editingAsset ? (
                  <div className="grid grid-cols-2 gap-3">
                    <div className="space-y-2">
                      <Label htmlFor={`${formNumberIds}-units`}>{t('assets.quantity')}</Label>
                      <FormNumberInput
                        id={`${formNumberIds}-units`}
                        value={formUnits}
                        onChange={setFormUnits}
                        reading={unitsReading}
                        invalidText={invalidNumberText}
                        disabled={!localeSettled}
                        placeholder="10"
                      />
                    </div>
                    <div className="space-y-2">
                      <Label htmlFor={`${formNumberIds}-unit-price`}>{t('assets.unitPrice')}</Label>
                      <FormNumberInput
                        id={`${formNumberIds}-unit-price`}
                        value={formUnitPrice}
                        onChange={setFormUnitPrice}
                        reading={unitPriceReading}
                        invalidText={invalidNumberText}
                        disabled={!localeSettled}
                        placeholder={formNumberText(selectedQuote?.price ?? 0, numberLocale, selectedQuote ? PRICE_PLACES : MONEY_PLACES)}
                      />
                    </div>
                  </div>
                ) : (
                  <div className="space-y-2">
                    <Label htmlFor={`${formNumberIds}-units`}>{t('assets.quantity')}</Label>
                    <FormNumberInput
                      id={`${formNumberIds}-units`}
                      value={formUnits}
                      onChange={setFormUnits}
                      reading={unitsReading}
                      invalidText={invalidNumberText}
                      disabled={editingIsLedgerBacked || !localeSettled}
                      placeholder="10"
                    />
                  </div>
                )}

                {/* Buy total — same qty × unit price model as the ledger, so
                    the value matches the Add-transaction dialog exactly. */}
                {!editingAsset && unitsReading.value != null && unitsReading.value > 0 && (selectedQuote || unitPriceReading.value != null) && (
                  <div className="flex items-center justify-between p-3 rounded-lg border border-primary/30 bg-primary/10">
                    <span className="text-xs font-medium text-primary/80">
                      {t('assets.txTotal')}
                    </span>
                    <span className="text-lg font-bold tabular-nums text-primary">
                      {formatCurrency(
                        (unitPriceReading.value ?? selectedQuote?.price ?? 0) * unitsReading.value,
                        selectedQuote?.currency || formCurrency,
                        locale,
                      )}
                    </span>
                  </div>
                )}

                {quoteLoading && (
                  <div className="text-xs text-muted-foreground">{t('common.loading')}</div>
                )}
              </div>
            )}


            {/* Growth Rule Settings */}
            {formMethod === 'growth_rule' && (
              <div className="space-y-3 p-3.5 rounded-xl border border-primary/20 bg-primary/5">
                <div className="grid grid-cols-2 gap-4">
                  <div className="space-y-2">
                    <Label>{t('assets.growthType')}</Label>
                    <select
                      className="bg-card border border-border focus:outline-none focus:ring-2 focus:ring-primary px-3 py-2 rounded-lg text-foreground text-sm w-full"
                      value={formGrowthType}
                      onChange={e => setFormGrowthType(e.target.value)}
                    >
                      {GROWTH_TYPES.map(gt => (
                        <option key={gt} value={gt}>{t(`assets.${gt}`)}</option>
                      ))}
                    </select>
                  </div>
                  <div className="space-y-2">
                    <Label htmlFor={`${formNumberIds}-growth-rate`}>{t('assets.growthRate')}</Label>
                    <FormNumberInput
                      id={`${formNumberIds}-growth-rate`}
                      value={formGrowthRate}
                      onChange={setFormGrowthRate}
                      reading={growthRateReading}
                      invalidText={invalidNumberText}
                      disabled={!localeSettled}
                      className={formGrowthType === 'percentage' ? 'pe-8' : ''}
                      suffix={formGrowthType === 'percentage' && (
                        <span className="absolute end-3 top-1/2 -translate-y-1/2 text-sm text-muted-foreground pointer-events-none">%</span>
                      )}
                    />
                  </div>
                </div>
                <div className="grid grid-cols-2 gap-4">
                  <div className="space-y-2">
                    <Label>{t('assets.growthFrequency')}</Label>
                    <select
                      className="bg-card border border-border focus:outline-none focus:ring-2 focus:ring-primary px-3 py-2 rounded-lg text-foreground text-sm w-full"
                      value={formGrowthFrequency}
                      onChange={e => setFormGrowthFrequency(e.target.value)}
                    >
                      {GROWTH_FREQUENCIES.map(gf => (
                        <option key={gf} value={gf}>{t(`assets.${gf}`)}</option>
                      ))}
                    </select>
                  </div>
                  <div className="space-y-2">
                    <Label>{t('assets.growthStartDate')}</Label>
                    <DatePickerInput value={formGrowthStartDate} onChange={setFormGrowthStartDate} />
                  </div>
                </div>
              </div>
            )}

            {/* Purchase Info. For tickers the cost comes from the unit-price
                buy above, so we only ask for the purchase (buy) date here and
                hide the total-price field. Manual assets keep both. */}
            <div className="grid grid-cols-2 gap-4">
              <div className="space-y-2">
                <Label>{t('assets.purchaseDate')}</Label>
                <DatePickerInput value={formPurchaseDate} onChange={setFormPurchaseDate} disabled={editingIsLedgerBacked} />
              </div>
              {formMethod !== 'market_price' && (
                <div className="space-y-2">
                  <Label htmlFor={`${formNumberIds}-purchase-price`}>{t('assets.purchasePrice')}</Label>
                  <FormNumberInput
                    id={`${formNumberIds}-purchase-price`}
                    value={formPurchasePrice}
                    onChange={setFormPurchasePrice}
                    reading={purchasePriceReading}
                    invalidText={invalidNumberText}
                    disabled={!localeSettled}
                    placeholder={formatAmountInput(0, numberLocale, 2, 2)}
                  />
                </div>
              )}
            </div>

            {/* Sell Info — manual assets only. Tickers record sells through the
                buy/sell ledger, not the create form. */}
            {formMethod !== 'market_price' && (
              <div className="grid grid-cols-2 gap-4">
                <div className="space-y-2">
                  <Label>{t('assets.sellDate')}</Label>
                  <DatePickerInput value={formSellDate} onChange={setFormSellDate} />
                </div>
                <div className="space-y-2">
                  <Label htmlFor={`${formNumberIds}-sell-price`}>{t('assets.sellPrice')}</Label>
                  <FormNumberInput
                    id={`${formNumberIds}-sell-price`}
                    value={formSellPrice}
                    onChange={setFormSellPrice}
                    reading={sellPriceReading}
                    invalidText={invalidNumberText}
                    disabled={!localeSettled}
                    placeholder={formatAmountInput(0, numberLocale, 2, 2)}
                  />
                </div>
              </div>
            )}

            {/* Current Value — manual only */}
            {!editingAsset && formMethod === 'manual' && (
              <div className="space-y-2">
                <Label htmlFor={`${formNumberIds}-current-value`}>{t('assets.currentValue')}</Label>
                <FormNumberInput
                  id={`${formNumberIds}-current-value`}
                  value={formCurrentValue}
                  onChange={setFormCurrentValue}
                  reading={currentValueReading}
                  invalidText={invalidNumberText}
                  disabled={!localeSettled}
                  placeholder={formatAmountInput(0, numberLocale, 2, 2)}
                />
              </div>
            )}

            {/* Projected Value — growth rule preview */}
            {formMethod === 'growth_rule' && projectedGrowthValue != null && (() => {
              const base = purchasePriceReading.value || 0
              const isLoss = projectedGrowthValue < base
              const diff = projectedGrowthValue - base
              return (
                <div className={`flex items-center justify-between p-3.5 rounded-xl border ${isLoss ? 'bg-rose-50 dark:bg-rose-950/30 border-rose-200 dark:border-rose-800' : 'bg-emerald-50 dark:bg-emerald-950/30 border-emerald-200 dark:border-emerald-800'}`}>
                  <div>
                    <span className="text-xs font-medium text-muted-foreground">{t('assets.currentValue')}</span>
                    {base > 0 && (
                      <p className={`text-[11px] tabular-nums font-medium mt-0.5 ${isLoss ? 'text-rose-500' : 'text-emerald-600'}`}>
                        <span dir="ltr">{diff >= 0 ? '+' : ''}{formatCurrency(diff, formCurrency, locale)}</span>
                      </p>
                    )}
                  </div>
                  <span className={`text-xl font-bold tabular-nums ${isLoss ? 'text-rose-600' : 'text-emerald-600'}`}>
                    {formatCurrency(projectedGrowthValue, formCurrency, locale)}
                  </span>
                </div>
              )
            })()}
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setAssetDialogOpen(false)}>
              {t('common.cancel')}
            </Button>
            <Button
              onClick={handleSave}
              disabled={
                !formName
                || createMutation.isPending
                || updateMutation.isPending
                || assetNumbersInvalid
                // Market-price guard: must have a resolved ticker + quantity.
                || (formMethod === 'market_price'
                  && !editingAsset
                  && (!selectedQuote || unitsReading.value == null || unitsReading.value <= 0))
              }
            >
              {t('common.save')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Regenerate Growth Confirmation */}
      <Dialog open={!!pendingGrowthSave} onOpenChange={() => setPendingGrowthSave(null)}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t('assets.confirmRegenerateTitle')}</DialogTitle>
          </DialogHeader>
          <p className="text-sm text-muted-foreground">{t('assets.confirmRegenerate')}</p>
          <DialogFooter>
            <Button variant="outline" onClick={() => setPendingGrowthSave(null)}>
              {t('common.cancel')}
            </Button>
            <Button
              onClick={confirmRegenerateGrowth}
              disabled={updateMutation.isPending}
            >
              {t('assets.regenerate')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Delete Confirmation */}
      <Dialog open={!!deletingId} onOpenChange={() => setDeletingId(null)}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t('assets.confirmDeleteTitle')}</DialogTitle>
          </DialogHeader>
          <p className="text-sm text-muted-foreground">{t('assets.confirmDelete')}</p>
          {assetsList?.find(a => a.id === deletingId)?.connection_id && (
            <p className="text-sm text-amber-600 dark:text-amber-400">
              {t(
                assetsList.find(a => a.id === deletingId)?.external_id?.startsWith('reserved:')
                  ? 'assets.confirmDeleteReserve'
                  : 'assets.confirmDeleteSynced',
              )}
            </p>
          )}
          <DialogFooter>
            <Button variant="outline" onClick={() => setDeletingId(null)}>
              {t('common.cancel')}
            </Button>
            <Button
              variant="destructive"
              onClick={() => deletingId && deleteMutation.mutate(deletingId)}
              disabled={deleteMutation.isPending}
            >
              {t('common.delete')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Wallet Create/Edit Dialog */}
      <Dialog open={walletDialogOpen} onOpenChange={setWalletDialogOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>
              {editingWallet ? t('assets.editWallet') : t('assets.newWallet')}
            </DialogTitle>
          </DialogHeader>
          <div className="space-y-4">
            <div className="space-y-2">
              <Label>{t('assets.walletName')}</Label>
              <Input
                value={walletFormName}
                onChange={e => setWalletFormName(e.target.value)}
                placeholder={t('assets.walletNamePlaceholder')}
                autoFocus
              />
              {editingWallet?.institution_name && editingWallet.source !== 'manual' && (
                <p className="text-[11px] text-muted-foreground flex items-center gap-1">
                  <RefreshCw size={10} />
                  {t('assets.syncedFromHint', { source: editingWallet.institution_name })}
                </p>
              )}
            </div>
            <div className="space-y-2">
              <Label>{t('assets.walletColor')}</Label>
              <Input
                type="color"
                value={walletFormColor}
                onChange={e => setWalletFormColor(e.target.value)}
                className="h-9 w-20 px-1 py-1"
              />
            </div>
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setWalletDialogOpen(false)}>
              {t('common.cancel')}
            </Button>
            <Button
              onClick={handleSaveWallet}
              disabled={!walletFormName.trim() || createWalletMutation.isPending || updateWalletMutation.isPending}
            >
              {t('common.save')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Delete Wallet Confirmation */}
      <Dialog open={!!deletingWalletId} onOpenChange={() => setDeletingWalletId(null)}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t('assets.confirmDeleteWalletTitle')}</DialogTitle>
          </DialogHeader>
          <p className="text-sm text-muted-foreground">{t('assets.confirmDeleteWallet')}</p>
          <DialogFooter>
            <Button variant="outline" onClick={() => setDeletingWalletId(null)}>
              {t('common.cancel')}
            </Button>
            <Button
              variant="destructive"
              onClick={() => deletingWalletId && deleteWalletMutation.mutate(deletingWalletId)}
              disabled={deleteWalletMutation.isPending}
            >
              {t('common.delete')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Move Asset to Wallet Picker */}
      <LinkTickerDialog asset={linkingAsset} onClose={() => setLinkingAsset(null)} />

      <Dialog open={!!movingAsset} onOpenChange={() => setMovingAsset(null)}>
        <DialogContent className="max-w-md">
          <DialogHeader>
            <DialogTitle>{t('assets.moveToWallet')}</DialogTitle>
          </DialogHeader>
          <div className="space-y-1 max-h-80 overflow-y-auto">
            <button
              onClick={() => movingAsset && moveAssetMutation.mutate({ id: movingAsset.id, groupId: null })}
              disabled={!movingAsset?.group_id || moveAssetMutation.isPending}
              className="w-full flex items-center gap-3 px-3 py-2.5 rounded-lg hover:bg-muted disabled:opacity-50 disabled:cursor-not-allowed transition-colors text-start"
            >
              <div className="w-6 h-6 rounded-md flex items-center justify-center bg-muted">
                <Package size={13} className="text-muted-foreground" />
              </div>
              <span className="text-sm text-foreground">{t('assets.noWallet')}</span>
            </button>
            {sortedWallets.map(w => (
              <button
                key={w.id}
                onClick={() => movingAsset && moveAssetMutation.mutate({ id: movingAsset.id, groupId: w.id })}
                disabled={movingAsset?.group_id === w.id || moveAssetMutation.isPending}
                className="w-full flex items-center gap-3 px-3 py-2.5 rounded-lg hover:bg-muted disabled:opacity-50 disabled:cursor-not-allowed transition-colors text-start"
              >
                <div
                  className="w-6 h-6 rounded-md flex items-center justify-center"
                  style={{ backgroundColor: `${w.color}20` }}
                >
                  <Wallet size={13} style={{ color: w.color }} />
                </div>
                <span className="text-sm text-foreground flex-1 truncate">{w.name}</span>
                <span className="text-xs text-muted-foreground">{w.asset_count}</span>
              </button>
            ))}
            {sortedWallets.length === 0 && (
              <p className="text-xs text-muted-foreground italic px-3 py-2">
                {t('assets.noWalletsHint')}
              </p>
            )}
          </div>
        </DialogContent>
      </Dialog>

      <Dialog
        open={!!renamingAsset}
        onOpenChange={(open) => {
          if (!open && !renameAssetMutation.isPending) setRenamingAsset(null)
        }}
      >
        <DialogContent className="sm:max-w-md" showCloseButton={!renameAssetMutation.isPending}>
          <DialogHeader>
            <DialogTitle>{t('assets.renameHolding')}</DialogTitle>
          </DialogHeader>
          <div className="space-y-3">
            <p className="text-sm text-muted-foreground">
              {t('assets.renameHoldingDescription')}
            </p>
            <div className="space-y-2">
              <Label htmlFor="asset-display-name">{t('assets.displayName')}</Label>
              <Input
                id="asset-display-name"
                value={renameValue}
                maxLength={255}
                autoFocus
                placeholder={renamingAsset?.name}
                onChange={(event) => setRenameValue(event.target.value)}
              />
              <p className="text-xs text-muted-foreground">
                {t('assets.renameHoldingHint', { name: renamingAsset?.name ?? '' })}
              </p>
            </div>
          </div>
          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              onClick={() => setRenamingAsset(null)}
              disabled={renameAssetMutation.isPending}
            >
              {t('common.cancel')}
            </Button>
            <Button
              type="button"
              disabled={renameAssetMutation.isPending}
              onClick={() => renamingAsset && renameAssetMutation.mutate({
                id: renamingAsset.id,
                displayName: renameValue.trim() || null,
              })}
            >
              {t('common.save')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Add a buy/sell to an existing holding (from the holdings table /
          inline ledger). Brand-new tickers go through Add Asset / the
          Transactions tab. */}
      <AddHoldingTransactionDialog
        assetId={addTxAssetId}
        holding={(assetsList ?? []).find((a) => a.id === addTxAssetId) ?? null}
        locale={locale}
        onClose={() => setAddTxAssetId(null)}
        onChanged={refetchAssetViews}
      />
    </div>
  )
}

function PortfolioChart({ data, invested, wallets, currency, locale: loc, dateLocale: dateLoc, mask, today, fyStartMonth, rangeKey, onRangeChange }: {
  data: { assets: { id: string; name: string; display_name: string | null; type: string; group_id: string | null }[]; trend: Record<string, unknown>[]; total: number }
  invested?: PortfolioInvestedPoint[]
  wallets: AssetGroup[]
  currency: string
  locale: string
  dateLocale: string
  mask: (v: string) => string
  today: string
  fyStartMonth: number
  rangeKey: PortfolioRangeKey
  onRangeChange: (next: PortfolioRangeKey) => void
}) {
  const { t } = useTranslation()
  // Default to the single Total area with the Invested line: the simple view.
  // Wallet mode is next (with many synced CDBs the asset view turns into a
  // cluttered rainbow legend). Stacked is the default drawing style for those,
  // while users can switch to true lines to compare each wallet/asset's own
  // value instead of the running cumulative total.
  const [mode, setMode] = useState<'total' | 'wallet' | 'asset'>('total')
  const [drawMode, setDrawMode] = useState<'stacked' | 'lines'>('stacked')
  const isStacked = mode === 'total' || drawMode === 'stacked'
  const activeWindow = useMemo(
    () => portfolioRangeWindow(rangeKey, today, fyStartMonth),
    [rangeKey, today, fyStartMonth],
  )
  const hasInvested = (invested?.length ?? 0) > 0

  const formatCompact = (v: number) => formatCompactNumber(v, loc)

  // Compute the series list and rewrite trend rows based on the selected
  // mode. Wallet mode rolls all assets sharing a group_id into a single
  // series (using the wallet's own color); ungrouped assets keep their
  // individual lines so nothing disappears from the chart.
  const { series, displayTrend } = useMemo(() => {
    if (mode === 'total') {
      const s = [{
        key: 'total_all',
        name: t('assets.total'),
        color: CHART_COLORS[0],
        sourceAssetIds: data.assets.map(a => a.id),
      }]
      const rows = data.trend.map(row => {
        let sum = 0
        for (const aid of s[0].sourceAssetIds) sum += (row[aid] as number) ?? 0
        return { date: row.date, _total: row._total, total_all: sum } as Record<string, unknown>
      })
      return { series: s, displayTrend: rows }
    }
    if (mode === 'asset') {
      const s = data.assets.map((a, i) => ({
        key: a.id,
        name: getAssetDisplayName(a),
        color: CHART_COLORS[i % CHART_COLORS.length],
        sourceAssetIds: [a.id],
      }))
      return { series: s, displayTrend: data.trend }
    }

    const walletById = new Map<string, AssetGroup>()
    for (const w of wallets) walletById.set(w.id, w)

    const groupBuckets = new Map<string, string[]>()
    const ungroupedAssetIds: string[] = []
    for (const a of data.assets) {
      if (a.group_id) {
        if (!groupBuckets.has(a.group_id)) groupBuckets.set(a.group_id, [])
        groupBuckets.get(a.group_id)!.push(a.id)
      } else {
        ungroupedAssetIds.push(a.id)
      }
    }

    // Preserve wallet display order. Falls back to insertion order for
    // wallets that show up in the data but aren't in the wallets list
    // (e.g. race conditions between queries).
    const orderedGroupIds = [
      ...wallets.map(w => w.id).filter(id => groupBuckets.has(id)),
      ...Array.from(groupBuckets.keys()).filter(id => !walletById.has(id)),
    ]

    const s: { key: string; name: string; color: string; sourceAssetIds: string[] }[] = []
    let fallbackColorIdx = 0
    for (const gid of orderedGroupIds) {
      const wallet = walletById.get(gid)
      const assetIds = groupBuckets.get(gid)!
      s.push({
        key: `w_${gid}`,
        name: wallet?.name ?? t('assets.ungrouped'),
        color: wallet?.color ?? CHART_COLORS[fallbackColorIdx++ % CHART_COLORS.length],
        sourceAssetIds: assetIds,
      })
    }
    for (const aid of ungroupedAssetIds) {
      const asset = data.assets.find(a => a.id === aid)
      s.push({
        key: aid,
        name: asset ? getAssetDisplayName(asset) : aid,
        color: CHART_COLORS[fallbackColorIdx++ % CHART_COLORS.length],
        sourceAssetIds: [aid],
      })
    }

    const newTrend = data.trend.map(row => {
      const newRow: Record<string, unknown> = { date: row.date, _total: row._total }
      for (const entry of s) {
        let sum = 0
        for (const aid of entry.sourceAssetIds) {
          sum += (row[aid] as number) ?? 0
        }
        newRow[entry.key] = sum
      }
      return newRow
    })

    return { series: s, displayTrend: newTrend }
  }, [mode, data, wallets, t])
  const filteredTrend = useMemo(
    () =>
      withInvested(
        filterPortfolioTrend(
          displayTrend as Array<Record<string, unknown> & { date: string }>,
          activeWindow,
        ),
        invested ?? [],
      ) as Array<Record<string, unknown> & { date: string }>,
    [displayTrend, invested, activeWindow],
  )
  const chartData = useMemo(
    () =>
      filteredTrend.map(
        (row): Record<string, unknown> & { date: string; time: number } => ({
          ...row,
          time: dateToTimestamp(row.date),
        }),
      ),
    [filteredTrend],
  )
  const startTime = chartData[0]?.time ?? 0
  const endTime = chartData[chartData.length - 1]?.time ?? 0
  const isSinglePoint = chartData.length === 1
  const shortSpan = isSinglePoint || (chartData.length >= 2 && isShortSpan(startTime, endTime))
  const xDomain: [number | 'dataMin', number | 'dataMax'] = isSinglePoint
    ? [startTime - 86_400_000, startTime + 86_400_000]
    : ['dataMin', 'dataMax']
  const xTicks = useMemo(
    () =>
      isSinglePoint
        ? [startTime]
        : chartData.length >= 2
          ? timeAxisTicks(startTime, endTime)
          : undefined,
    [isSinglePoint, chartData.length, startTime, endTime],
  )
  const sortedSeries = useMemo(() => {
    const lastRow = filteredTrend[filteredTrend.length - 1] ?? displayTrend[displayTrend.length - 1]
    if (!lastRow) return series
    return [...series].sort((a, b) => {
      const av = Math.abs((lastRow[a.key] as number) ?? 0)
      const bv = Math.abs((lastRow[b.key] as number) ?? 0)
      return bv - av || a.name.localeCompare(b.name)
    })
  }, [series, filteredTrend, displayTrend])
  const displayedTotal = filteredTrend.length > 0
    ? Number(filteredTrend[filteredTrend.length - 1]._total ?? 0)
    : activeWindow
      ? 0
      : data.total
  const displayedInvested = filteredTrend.length > 0
    ? Number(filteredTrend[filteredTrend.length - 1]._invested ?? 0)
    : activeWindow
      ? 0
      : (hasInvested ? invested![invested!.length - 1].amount : 0)
  const gain = Math.round((displayedTotal - displayedInvested) * 100) / 100 || 0
  const showInvestedLine = isStacked && hasInvested

  return (
    <div className="border border-border rounded-xl bg-card shadow-sm p-5">
      <div className="flex flex-col gap-3 mb-4 sm:flex-row sm:items-start sm:justify-between">
        <div className="space-y-2 min-w-0">
          <h3 className="text-sm font-semibold text-foreground">{t('assets.portfolioValue')}</h3>
          <div className="flex flex-wrap items-center gap-2">
            <div role="group" aria-label={t('assets.chartGroupMode')} className="inline-flex items-center rounded-lg border border-border p-0.5 bg-muted/40">
              <button
                type="button"
                aria-pressed={mode === 'total'}
                onClick={() => setMode('total')}
                className={`px-2.5 py-1 rounded-md text-[11px] font-medium transition-colors ${mode === 'total' ? 'bg-card text-foreground shadow-sm' : 'text-muted-foreground hover:text-foreground'}`}
              >
                {t('assets.total')}
              </button>
              <button
                type="button"
                aria-pressed={mode === 'wallet'}
                onClick={() => setMode('wallet')}
                className={`px-2.5 py-1 rounded-md text-[11px] font-medium transition-colors ${mode === 'wallet' ? 'bg-card text-foreground shadow-sm' : 'text-muted-foreground hover:text-foreground'}`}
              >
                {t('assets.chartByWallet')}
              </button>
              <button
                type="button"
                aria-pressed={mode === 'asset'}
                onClick={() => setMode('asset')}
                className={`px-2.5 py-1 rounded-md text-[11px] font-medium transition-colors ${mode === 'asset' ? 'bg-card text-foreground shadow-sm' : 'text-muted-foreground hover:text-foreground'}`}
              >
                {t('assets.chartByAsset')}
              </button>
            </div>
            {mode !== 'total' && (
              <div role="group" aria-label={t('assets.chartDrawMode')} className="inline-flex items-center rounded-lg border border-border p-0.5 bg-muted/40">
                <button
                  type="button"
                  aria-pressed={drawMode === 'stacked'}
                  onClick={() => setDrawMode('stacked')}
                  className={`px-2.5 py-1 rounded-md text-[11px] font-medium transition-colors ${drawMode === 'stacked' ? 'bg-card text-foreground shadow-sm' : 'text-muted-foreground hover:text-foreground'}`}
                >
                  {t('assets.chartStacked')}
                </button>
                <button
                  type="button"
                  aria-pressed={drawMode === 'lines'}
                  onClick={() => setDrawMode('lines')}
                  className={`px-2.5 py-1 rounded-md text-[11px] font-medium transition-colors ${drawMode === 'lines' ? 'bg-card text-foreground shadow-sm' : 'text-muted-foreground hover:text-foreground'}`}
                >
                  {t('assets.chartLines')}
                </button>
              </div>
            )}
            <div
              role="group"
              aria-label={t('assets.chartPeriod')}
              data-testid="assets-range-bar"
              className="inline-flex max-w-full items-center overflow-x-auto rounded-lg border border-border p-0.5 bg-muted/40"
            >
              {PORTFOLIO_RANGE_OPTIONS.map((opt) => (
                <button
                  key={opt.key}
                  type="button"
                  aria-pressed={rangeKey === opt.key}
                onClick={() => onRangeChange(opt.key)}
                  className={`shrink-0 whitespace-nowrap px-2.5 py-1 rounded-md text-[11px] font-medium transition-colors outline-none focus-visible:ring-2 focus-visible:ring-ring ${
                    rangeKey === opt.key
                      ? 'bg-card text-foreground shadow-sm'
                      : 'text-muted-foreground hover:text-foreground'
                  }`}
                >
                  {t(opt.labelKey)}
                </button>
              ))}
            </div>
          </div>
        </div>
        <div className="text-start sm:text-end shrink-0">
          <span className="text-xs text-muted-foreground">{t('assets.total')}</span>
          <p className="text-lg font-bold tabular-nums text-foreground" data-testid="portfolio-chart-total">
            {mask(formatCurrency(displayedTotal, currency, loc))}
          </p>
          {hasInvested && (
            <div className="mt-1 space-y-0.5 text-[11px] tabular-nums">
              <p className="text-muted-foreground">
                {t('assets.chartInvested')}{' '}
                <span className="font-medium text-foreground">{mask(formatCurrency(displayedInvested, currency, loc))}</span>
              </p>
              <p className="text-muted-foreground">
                {t('assets.gainLoss')}{' '}
                <span dir="ltr" className={`font-medium ${gain >= 0 ? 'text-emerald-600' : 'text-rose-500'}`}>
                  {gain >= 0 ? '+' : ''}{mask(formatCurrency(gain, currency, loc))}
                </span>
              </p>
            </div>
          )}
        </div>
      </div>
      {filteredTrend.length === 0 ? (
        <div className="h-56 flex items-center justify-center text-sm text-muted-foreground">
          {t('reports.noData')}
        </div>
      ) : (
      <div className="h-56">
        <ResponsiveContainer width="100%" height="100%">
          <AreaChart data={chartData} margin={{ top: 4, right: 12, left: 0, bottom: 0 }}>
            <defs>
              {isStacked && sortedSeries.map(s => (
                <linearGradient key={s.key} id={`portfolio-grad-${s.key}`} x1="0" y1="0" x2="0" y2="1">
                  <stop offset="0%" stopColor={s.color} stopOpacity={0.5} />
                  <stop offset="100%" stopColor={s.color} stopOpacity={0.1} />
                </linearGradient>
              ))}
            </defs>
            <CartesianGrid strokeDasharray="3 3" vertical={false} stroke="var(--border)" strokeOpacity={0.5} />
            <XAxis
              dataKey="time"
              type="number"
              scale="time"
              domain={xDomain}
              ticks={xTicks}
              tick={{ fontSize: 10, fill: 'var(--muted-foreground)' }}
              axisLine={false}
              tickLine={false}
              tickMargin={8}
              minTickGap={8}
              tickFormatter={(value: number) =>
                new Date(value).toLocaleDateString(dateLoc, {
                  timeZone: 'UTC',
                  ...(shortSpan
                    ? { day: 'numeric', month: 'short' }
                    : { month: 'short', year: '2-digit' }),
                })
              }
            />
            <YAxis
              tick={{ fontSize: 10, fill: 'var(--muted-foreground)' }}
              axisLine={false}
              tickLine={false}
              width={56}
              tickFormatter={(v: number) => mask(formatCompact(v))}
            />
            <RechartsTooltip
              content={({ active, payload }) => {
                if (!active || !payload?.length) return null
                const row = payload[0]?.payload as (Record<string, unknown> & { date: string; time: number }) | undefined
                if (!row) return null
                const dateTotal = (row._total as number) ?? 0
                const dateInvested = (row._invested as number) ?? 0
                const items = (mode === 'total' ? [] : sortedSeries)
                  .map(s => {
                    const val = (row[s.key] as number) ?? 0
                    return { key: s.key, name: s.name, value: val, color: s.color }
                  })
                  .filter(item => item.value !== 0)
                if (items.length === 0 && mode !== 'total' && !showInvestedLine) return null
                return (
                  <div style={{ background: 'var(--card)', color: 'var(--foreground)', border: '1px solid var(--border)', borderRadius: '0.75rem', fontSize: '12px', boxShadow: '0 4px 12px rgba(0,0,0,0.08)', padding: '10px 12px' }}>
                    <p style={{ fontWeight: 600, marginBottom: 6 }}>
                      {new Date(row.date + 'T00:00:00').toLocaleDateString(dateLoc, { day: 'numeric', month: 'long', year: 'numeric' })}
                    </p>
                    {items.map(item => (
                      <div key={item.key} style={{ display: 'flex', justifyContent: 'space-between', gap: 16, marginBottom: 2 }}>
                        <span style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                          <span style={{ width: 8, height: 8, borderRadius: '50%', backgroundColor: item.color, display: 'inline-block' }} />
                          {item.name}
                        </span>
                        <span style={{ fontWeight: 500, fontVariantNumeric: 'tabular-nums' }}>{mask(formatCurrency(item.value, currency, loc))}</span>
                      </div>
                    ))}
                    <div style={{ borderTop: items.length > 0 ? '1px solid var(--border)' : undefined, marginTop: items.length > 0 ? 6 : 0, paddingTop: items.length > 0 ? 6 : 0, display: 'flex', justifyContent: 'space-between', fontWeight: 700 }}>
                      <span>{t('assets.total')}</span>
                      <span style={{ fontVariantNumeric: 'tabular-nums' }}>{mask(formatCurrency(dateTotal, currency, loc))}</span>
                    </div>
                    {showInvestedLine && (
                      <div style={{ display: 'flex', justifyContent: 'space-between', gap: 16, marginTop: 2 }}>
                        <span>{t('assets.chartInvested')}</span>
                        <span style={{ fontWeight: 500, fontVariantNumeric: 'tabular-nums' }}>{mask(formatCurrency(dateInvested, currency, loc))}</span>
                      </div>
                    )}
                  </div>
                )
              }}
            />
            {/* Stacked mode shows cumulative bands; line mode plots each series' own value.
                The trend has a point only where a value changed and holds it until
                the next one, so the bands step like the invested line instead of
                curving through months with no change. */}
            {sortedSeries.map(s => (
              <Area
                key={s.key}
                type="stepAfter"
                dataKey={s.key}
                stackId={isStacked ? 'portfolio' : undefined}
                stroke={s.color}
                strokeWidth={isStacked ? 1 : 2}
                fill={isStacked ? `url(#portfolio-grad-${s.key})` : 'none'}
                dot={false}
                activeDot={{ r: 3, strokeWidth: 1.5, fill: 'var(--card)' }}
              />
            ))}
            {/* Hidden total for tooltip. Kept out of the chart in line mode so the
                Y axis scales to the largest single series instead of the portfolio
                total, which would otherwise squash every line against the baseline. */}
            <Area dataKey="_total" stroke="none" fill="none" dot={false} activeDot={false} hide={!isStacked} />
            {showInvestedLine && (
              <Line
                type="stepAfter"
                dataKey="_invested"
                stroke="var(--muted-foreground)"
                strokeWidth={1.5}
                strokeDasharray="4 4"
                dot={false}
                activeDot={false}
              />
            )}
          </AreaChart>
        </ResponsiveContainer>
      </div>
      )}
      {/* Legend */}
      {filteredTrend.length > 0 && (
        <div className="flex flex-wrap gap-x-4 gap-y-1 mt-3 px-1">
          {sortedSeries.map(s => (
            <div key={s.key} className="flex items-center gap-1.5">
              <div className="w-2.5 h-2.5 rounded-full" style={{ backgroundColor: s.color }} />
              <span className="text-[11px] text-muted-foreground">{s.name}</span>
            </div>
          ))}
          {showInvestedLine && (
            <div className="flex items-center gap-1.5" title={t('assets.chartInvestedHint')}>
              <svg width="14" height="4" aria-hidden="true">
                <line x1="0" y1="2" x2="14" y2="2" stroke="var(--muted-foreground)" strokeWidth="1.5" strokeDasharray="4 3" />
              </svg>
              <span className="text-[11px] text-muted-foreground">{t('assets.chartInvested')}</span>
            </div>
          )}
        </div>
      )}
    </div>
  )
}

// Marker drawn on the value chart where a buy (green) or sell (red) happened.
// A day with both, or with only a split, gets the mixed indigo. Recharts calls
// this per data point; non-trade points render an empty group.
function renderAssetTradeDot(props: {
  cx?: number; cy?: number; index?: number; payload?: { trades?: AssetTransaction[] }
}) {
  const { cx, cy, index, payload } = props
  const trades = payload?.trades
  if (cx == null || cy == null || !trades || trades.length === 0) {
    return <g key={`td-${index}`} />
  }
  const hasBuy = trades.some(t => t.kind === 'buy')
  const hasSell = trades.some(t => t.kind === 'sell')
  const color = hasSell && !hasBuy ? '#F43F5E' : hasBuy && !hasSell ? '#10B981' : '#6366F1'
  return (
    <circle key={`td-${index}`} cx={cx} cy={cy} r={4} fill={color} stroke="var(--card)" strokeWidth={1.5} />
  )
}

// Money the trades after `after` and up to `upTo` put into a holding (bought,
// fees included) and took out of it (sold, net of fees). A value counts the
// trades made on its own date, as sync and the trade ledger write it.
function tradeCash(trades: AssetTransaction[] | undefined, after: string, upTo: string) {
  let bought = 0
  let sold = 0
  for (const tx of trades ?? []) {
    if (tx.date <= after || tx.date > upTo) continue
    if (tx.kind === 'buy') bought += tx.quantity * tx.price + tx.fee
    else if (tx.kind === 'sell') sold += tx.quantity * tx.price - tx.fee
  }
  return { bought, sold }
}

// Where a holding with trades starts: its first buy's date and what that
// day's trades put in. Null before the trades load or without a buy.
function openingPurchase(trades: AssetTransaction[] | undefined): { date: string; amount: number } | null {
  const buys = (trades ?? []).filter(tx => tx.kind === 'buy')
  if (buys.length === 0) return null
  const date = buys.reduce((first, tx) => (tx.date < first ? tx.date : first), buys[0].date)
  const day = tradeCash(trades, '', date)
  const amount = day.bought - day.sold
  return amount > 0 ? { date, amount } : null
}

function AssetDetail({ assetId, currency, locale: loc, dateLocale: dateLoc, purchasePrice, purchaseDate, valuationMethod, transactionCount = 0, canWrite, chartOnly = false, periodPerformance, formatContributionPoints }: {
  assetId: string; currency: string; locale: string; dateLocale: string
  purchasePrice: number | null; purchaseDate: string | null
  valuationMethod: string
  // A holding with trades takes its cost from them: there is no single
  // purchase to show, and a day's trades move money in or out of its value.
  transactionCount?: number
  canWrite: boolean
  // When true, render only the value-evolution chart (used above the ledger
  // for market-priced holdings) — no manual value form / value-history list.
  chartOnly?: boolean
  periodPerformance?: HoldingPerformance
  formatContributionPoints: (value: number, detail?: boolean) => string
}) {
  const { t } = useTranslation()
  const { mask } = usePrivacyMode()
  const queryClient = useQueryClient()

  const [valueAmount, setValueAmount] = useState('')
  const [valueDate, setValueDate] = useState(localDateString)

  const { data: values, isLoading: valuesLoading } = useQuery({
    queryKey: ['asset-values', assetId],
    queryFn: () => assets.values(assetId),
  })

  const { data: trend } = useQuery({
    queryKey: ['asset-trend', assetId],
    queryFn: () => assets.valueTrend(assetId),
  })

  const hasTrades = transactionCount > 0

  // Buy/sell markers on the value chart (shares the ledger's query cache).
  // Without these, a jump in the line could be either a price move or a
  // quantity change — the markers label "you bought/sold here".
  const tradesQuery = useQuery({
    queryKey: ['asset-transactions', assetId],
    queryFn: () => assets.transactions(assetId),
    enabled: valuationMethod === 'market_price' || hasTrades,
  })
  const assetTrades = tradesQuery.data
  // A holding with trades has no history to show without them: its opening
  // row and every change on a trade day come from them.
  const tradesPending = hasTrades && tradesQuery.isPending
  const tradesFailed = hasTrades && tradesQuery.isError

  // Build full trend: purchase point + stored values
  const trendWithPurchase = useMemo(() => {
    if (!trend) return []
    let result = [...trend]

    // Prepend the purchase point if it predates the first value. With trades,
    // purchase_price is the cost of every buy dated at the first one, so the
    // line opens from what the first buys cost instead.
    const opening = hasTrades
      ? openingPurchase(assetTrades)
      : purchasePrice && purchaseDate ? { date: purchaseDate, amount: purchasePrice } : null
    if (opening && (result.length === 0 || opening.date < result[0].date)) {
      result = [opening, ...result]
    }

    return result
  }, [trend, purchasePrice, purchaseDate, hasTrades, assetTrades])

  const chartData = useMemo(() => {
    const pts = trendWithPurchase.map(p => ({ ...p, trades: [] as AssetTransaction[] }))
    if (!assetTrades || pts.length === 0) return pts
    for (const tx of assetTrades) {
      const txTime = new Date(tx.date + 'T00:00:00').getTime()
      let best = 0
      let bestDiff = Infinity
      for (let i = 0; i < pts.length; i++) {
        const diff = Math.abs(new Date(pts[i].date + 'T00:00:00').getTime() - txTime)
        if (diff < bestDiff) { bestDiff = diff; best = i }
      }
      pts[best].trades.push(tx)
    }
    return pts
  }, [trendWithPurchase, assetTrades])
  // The axis spans only the data's own range, so its ticks can sit close
  // together; the step keeps their labels apart.
  const valueTickStep = useMemo(
    () => compactTickStep(chartData.map(p => Number(p.amount))),
    [chartData],
  )

  // Build value history with purchase as the initial entry: the first day's
  // buys for a holding with trades, else purchase_price.
  const valuesWithPurchase = useMemo(() => {
    if (!values) return []
    const opening = hasTrades
      ? openingPurchase(assetTrades)
      : purchasePrice && purchaseDate ? { date: purchaseDate, amount: purchasePrice } : null
    if (!opening) return values
    if (hasTrades ? values.some(v => v.date <= opening.date) : values.some(v => v.date === opening.date && v.amount === opening.amount)) {
      return values
    }
    const purchaseEntry: AssetValue = {
      id: 'purchase',
      asset_id: assetId,
      amount: opening.amount,
      date: opening.date,
      source: 'purchase',
    }
    return [...values, purchaseEntry]
  }, [values, purchasePrice, purchaseDate, hasTrades, assetTrades, assetId])

  const addValueMutation = useMutation({
    mutationFn: ({ assetId: id, ...data }: { assetId: string; amount: number; date: string }) =>
      assets.addValue(id, data),
    onSuccess: () => {
      queryClient.refetchQueries({ queryKey: ['assets'] })
      queryClient.refetchQueries({ queryKey: ['asset-values', assetId] })
      queryClient.refetchQueries({ queryKey: ['asset-trend', assetId] })
      queryClient.refetchQueries({ queryKey: ['portfolio-trend'] })
      queryClient.refetchQueries({ queryKey: ['dashboard'] })
      queryClient.invalidateQueries({ queryKey: ['asset-performance'] })
      // Days before a holding was added (ADR 0080) follow its trades and values.
      queryClient.invalidateQueries({ queryKey: ['price-history', 'gaps'] })
      setValueAmount('')
      toast.success(t('assets.valueAdded'))
    },
    onError: (e) => toast.error(assetErrorMessage(e, t('common.error'))),
  })

  const deleteValueMutation = useMutation({
    mutationFn: (valueId: string) => assets.deleteValue(valueId),
    onSuccess: () => {
      queryClient.refetchQueries({ queryKey: ['assets'] })
      queryClient.refetchQueries({ queryKey: ['asset-values', assetId] })
      queryClient.refetchQueries({ queryKey: ['asset-trend', assetId] })
      queryClient.refetchQueries({ queryKey: ['portfolio-trend'] })
      queryClient.refetchQueries({ queryKey: ['dashboard'] })
      queryClient.invalidateQueries({ queryKey: ['asset-performance'] })
      // Days before a holding was added (ADR 0080) follow its trades and values.
      queryClient.invalidateQueries({ queryKey: ['price-history', 'gaps'] })
      toast.success(t('assets.valueDeleted'))
    },
    onError: (e) => toast.error(assetErrorMessage(e, t('common.error'))),
  })

  // Determine chart color based on trend direction
  const trendIsPositive = trendWithPurchase.length >= 2
    ? trendWithPurchase[trendWithPurchase.length - 1].amount >= trendWithPurchase[0].amount
    : true
  const chartColor = trendIsPositive ? '#10B981' : '#F43F5E'

  // The chart starts from the trades too: wait for them like the history.
  const hasChart = !tradesPending && !tradesFailed && trendWithPurchase.length > 1
  const tradesFailedNotice = (
    <div role="status" className="flex items-center gap-2 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2.5 text-xs text-amber-800 dark:border-amber-900/50 dark:bg-amber-950/30 dark:text-amber-200">
      <AlertTriangle size={14} className="shrink-0" aria-hidden="true" />
      <span className="flex-1">{t('assets.valueHistoryTradesFailed')}</span>
      <button
        onClick={() => void tradesQuery.refetch()}
        className="rounded-md border border-current px-2.5 py-1 font-medium"
      >
        {t('common.retry')}
      </button>
    </div>
  )

  // In chart-only mode (market-priced holdings, paired with the ledger) the
  // chart is the whole view: say when it can't be drawn for want of the
  // trades, otherwise show nothing until the series has two points.
  // One tree in every state, so the filled-in values notice (and a fill
  // dialog open from it) stays mounted while the chart loads or fails; in
  // chart-only mode the box hides when it has nothing in it.
  return (
    <div className="border-t border-border px-5 py-5 space-y-5 bg-muted/5 empty:hidden">
      {chartOnly && tradesFailed && tradesFailedNotice}
      {periodPerformance && (
        <div className="grid gap-3 rounded-lg border border-border bg-card p-3 text-sm sm:grid-cols-3">
          <div>
            <p className="flex items-center gap-1 text-[11px] text-muted-foreground">
              {t('assets.colPeriodReturn')}
              <InfoTip label={t('assets.performanceIncludesIncome')}>
                <button
                  type="button"
                  aria-label={t('assets.performanceIncludesIncome')}
                  className={cn('inline-flex rounded-sm transition-colors hover:text-foreground', INFO_TIP_TAP_AREA)}
                >
                  <HelpCircle size={12} aria-hidden="true" />
                </button>
              </InfoTip>
            </p>
            <p className={`mt-1 font-semibold tabular-nums ${periodPerformance.period_return_pct == null ? 'text-muted-foreground' : periodPerformance.period_return_pct >= 0 ? 'text-emerald-600' : 'text-rose-500'}`}>
              {periodPerformance.period_return_pct == null
                ? '—'
                : mask(formatPercent(periodPerformance.period_return_pct, loc, { signed: true }))}
            </p>
          </div>
          <div>
            <p className="text-[11px] text-muted-foreground">{t('assets.performanceContribution')}</p>
            <p className="mt-1 font-semibold tabular-nums">
              {periodPerformance.contribution_pct == null
                ? '—'
                : formatContributionPoints(periodPerformance.contribution_pct, true)}
            </p>
          </div>
          <div>
            <p className="text-[11px] text-muted-foreground">{t('assets.colPortfolioPct')}</p>
            <p className="mt-1 font-semibold tabular-nums">
              {periodPerformance.weight_end_pct == null
                ? '—'
                : mask(formatPercent(periodPerformance.weight_end_pct, loc))}
            </p>
          </div>
        </div>
      )}
      {/* Value Trend Chart */}
      {hasChart && (
        <div>
          <p className="text-[11px] font-semibold text-muted-foreground uppercase tracking-wider mb-3">{t('assets.valueTrend')}</p>
          <div className="h-44 -mx-1">
            <ResponsiveContainer width="100%" height="100%">
              <AreaChart data={chartData} margin={{ top: 4, right: 12, left: 0, bottom: 0 }}>
                <defs>
                  <linearGradient id={`gradient-${assetId}`} x1="0" y1="0" x2="0" y2="1">
                    <stop offset="0%" stopColor={chartColor} stopOpacity={0.2} />
                    <stop offset="100%" stopColor={chartColor} stopOpacity={0} />
                  </linearGradient>
                </defs>
                <CartesianGrid strokeDasharray="3 3" vertical={false} stroke="var(--border)" strokeOpacity={0.5} />
                <XAxis
                  dataKey="date"
                  tick={{ fontSize: 10, fill: 'var(--muted-foreground)' }}
                  axisLine={false}
                  tickLine={false}
                  tickFormatter={dateTickFormatter(chartData.map(p => String(p.date)), dateLoc)}
                />
                <YAxis
                  tick={{ fontSize: 10, fill: 'var(--muted-foreground)' }}
                  axisLine={false}
                  tickLine={false}
                  width={56}
                  domain={['dataMin', 'dataMax']}
                  tickFormatter={(v: number) => mask(formatCompactNumber(v, loc, valueTickStep))}
                />
                <RechartsTooltip
                  content={({ active, payload, label }) => {
                    if (!active || !payload?.length) return null
                    const pt = payload[0].payload as { amount?: number; trades?: AssetTransaction[] }
                    return (
                      <div style={{ background: 'var(--card)', color: 'var(--foreground)', border: '1px solid var(--border)', borderRadius: '0.75rem', fontSize: '12px', boxShadow: '0 4px 12px rgba(0,0,0,0.08)', padding: '8px 10px' }}>
                        <p style={{ fontWeight: 600, marginBottom: 4 }}>
                          {new Date(String(label) + 'T00:00:00').toLocaleDateString(dateLoc, { day: 'numeric', month: 'long', year: 'numeric' })}
                        </p>
                        <div style={{ fontVariantNumeric: 'tabular-nums' }}>{mask(formatCurrency(pt.amount ?? 0, currency, loc))}</div>
                        {pt.trades?.map((tx) => tx.kind === 'split' ? (
                          <div key={tx.id} style={{ marginTop: 3, fontSize: 11, fontWeight: 500, color: '#6366F1' }}>
                            {t('assets.txSplit')} {splitRatio(tx, loc)}
                          </div>
                        ) : (
                          <div key={tx.id} style={{ marginTop: 3, fontSize: 11, fontWeight: 500, color: tx.kind === 'buy' ? '#10B981' : '#F43F5E' }}>
                            {tx.kind === 'buy' ? t('assets.txBuy') : t('assets.txSell')} {mask(formatUnits(tx.quantity, loc))} × {mask(formatCurrency(tx.price, currency, loc))}
                          </div>
                        ))}
                      </div>
                    )
                  }}
                />
                <Area
                  type="monotone"
                  dataKey="amount"
                  stroke={chartColor}
                  strokeWidth={2}
                  fill={`url(#gradient-${assetId})`}
                  dot={renderAssetTradeDot}
                  activeDot={{ r: 4, strokeWidth: 2, fill: 'var(--card)', stroke: chartColor }}
                />
              </AreaChart>
            </ResponsiveContainer>
          </div>
        </div>
      )}

      {/* Days before the holding was added, filled in from market history or its rate (ADR 0080, ADR 0113). */}
      <HoldingPriceHistory assetId={assetId} canWrite={canWrite} dateLocale={dateLoc} />

      {/* Add Value Form — only for manual assets */}
      {/* Stacked on a phone, each field the card's width; one line from sm up. */}
      {!chartOnly && valuationMethod === 'manual' && canWrite && <div data-testid="asset-add-value-form" className="flex flex-col gap-2 sm:flex-row sm:items-end">
        <div className="sm:flex-1">
          <Label className="text-[11px] text-muted-foreground">{t('assets.amount')}</Label>
          <Input
            type="number"
            step="any"
            value={valueAmount}
            onChange={e => setValueAmount(e.target.value)}
            placeholder="0.00"
            className="h-8 text-sm"
          />
        </div>
        <div className="sm:w-36">
          <Label className="text-[11px] text-muted-foreground">{t('assets.date')}</Label>
          <DatePickerInput value={valueDate} onChange={setValueDate} />
        </div>
        <Button
          size="sm"
          className="h-8 px-3 text-xs"
          disabled={!valueAmount || addValueMutation.isPending}
          onClick={() => {
            if (valueAmount) {
              addValueMutation.mutate({
                assetId,
                amount: parseFloat(valueAmount),
                date: valueDate,
              })
            }
          }}
        >
          <Plus size={14} className="me-1" />
          {t('assets.addValue')}
        </Button>
      </div>}

      {/* Value History */}
      {!chartOnly && <div>
        <p className="text-[11px] font-semibold text-muted-foreground uppercase tracking-wider mb-2">{t('assets.valueHistory')}</p>
        {tradesFailed ? (
          tradesFailedNotice
        ) : valuesLoading || tradesPending ? (
          <Skeleton className="h-20 w-full rounded-lg" />
        ) : valuesWithPurchase.length > 0 ? (
          <div className="rounded-lg border border-border overflow-hidden divide-y divide-border">
            {valuesWithPurchase.map((v: AssetValue, idx: number) => {
              const isPurchase = v.source === 'purchase'
              // Calculate change from previous entry (next in array since sorted desc)
              const prev = valuesWithPurchase[idx + 1]
              // The oldest value counts the trades up to its own day: a value
              // stored on the first buy's date (filled in from market history,
              // or entered) still reads as that purchase. The opening purchase
              // row is that buy already.
              const { bought, sold } = prev
                ? tradeCash(assetTrades, prev.date, v.date)
                : isPurchase ? { bought: 0, sold: 0 } : tradeCash(assetTrades, '', v.date)
              const change = prev ? v.amount - prev.amount - bought + sold : null
              const changePct = prev && prev.amount !== 0 ? (change! / prev.amount) * 100 : null

              return (
                // Two lines on a phone (amounts, then badges and date); one
                // line from sm up.
                <div key={v.id} data-testid="asset-value-row" className={`flex flex-col gap-1 sm:flex-row sm:items-center sm:justify-between py-2 px-3 transition-colors ${isPurchase ? 'bg-primary/5' : 'hover:bg-muted/30'}`}>
                  <div className="flex flex-wrap items-center gap-x-3 gap-y-0.5 sm:flex-nowrap min-w-0">
                    <span className="text-sm tabular-nums font-semibold text-foreground break-all sm:break-normal">
                      {mask(formatCurrency(v.amount, currency, loc))}
                    </span>
                    {change != null && (
                      <span className={`text-[11px] tabular-nums font-medium ${change >= 0 ? 'text-emerald-600' : 'text-rose-500'}`}>
                        <span dir="ltr">{change >= 0 ? '+' : ''}{mask(formatCurrency(change, currency, loc))}</span>
                        {/* "+" at zero too, like the amount next to it. A flat day on a
                            negative value divides to -0: `|| 0` makes it 0, or
                            it would read "+-0.00%". */}
                        {changePct != null && ` (${mask(`${changePct >= 0 ? '+' : ''}${formatPercent(changePct || 0, loc)}`)})`}
                      </span>
                    )}
                    {bought > 0 && (
                      <span className="text-[11px] text-muted-foreground">
                        {t('assets.valueHistoryBought', { amount: mask(formatCurrency(bought, currency, loc)) })}
                      </span>
                    )}
                    {sold > 0 && (
                      <span className="text-[11px] text-muted-foreground">
                        {t('assets.valueHistorySold', { amount: mask(formatCurrency(sold, currency, loc)) })}
                      </span>
                    )}
                  </div>
                  <div className="flex flex-wrap items-center gap-2 sm:flex-nowrap shrink-0">
                    {!isPurchase && bought > 0 && (
                      <Badge variant="default" className="text-[10px] px-1.5 py-0 bg-primary/15 text-primary border-primary/30">
                        {t('assets.sourcePurchase')}
                      </Badge>
                    )}
                    {sold > 0 && (
                      <Badge variant="outline" className="text-[10px] px-1.5 py-0">
                        {t('assets.sourceSale')}
                      </Badge>
                    )}
                    <Badge variant={isPurchase ? 'default' : 'outline'} className={`text-[10px] px-1.5 py-0 ${isPurchase ? 'bg-primary/15 text-primary border-primary/30' : ''}`}>
                      {t(`assets.source${v.source.charAt(0).toUpperCase() + v.source.slice(1)}`)}
                    </Badge>
                    <span className="text-[11px] text-muted-foreground tabular-nums">
                      {new Date(v.date + 'T00:00:00').toLocaleDateString(dateLoc)}
                    </span>
                    {valuationMethod === 'manual' && (v.source === 'manual' || v.source === 'cost') && canWrite && (
                      <button
                        onClick={() => deleteValueMutation.mutate(v.id)}
                        className="p-1 rounded text-muted-foreground/40 hover:text-rose-600 transition-colors"
                        disabled={deleteValueMutation.isPending}
                        title={t('common.delete')}
                      >
                        <Trash2 size={12} />
                      </button>
                    )}
                  </div>
                </div>
              )
            })}
          </div>
        ) : (
          <p className="text-xs text-muted-foreground py-3 text-center">{t('dashboard.noData')}</p>
        )}
      </div>}
    </div>
  )
}

// Transactions tab (issue #235): the buy/sell ledger behind the consolidated
// holdings. Lists every transaction across the portfolio and lets users add a
// buy (to a new or existing ticker), record a sell, or edit/delete entries.
// Each mutation recomputes the affected holding's preço médio server-side.
function AssetTransactionsTab({
  holdings,
  wallets,
  locale,
  dateLocale,
  mask,
  canWrite,
  onChanged,
}: {
  holdings: Asset[]
  wallets: AssetGroup[]
  locale: string
  dateLocale: string
  mask: (v: string) => string
  canWrite: boolean
  onChanged: () => void
}) {
  const { t } = useTranslation()
  const queryClient = useQueryClient()

  const { data: txs, isLoading } = useQuery({
    queryKey: ['asset-transactions'],
    queryFn: () => assets.allTransactions(),
  })
  // A trade of an archived holding is listed even while Show archived is off, so its holding comes from the archived list.
  const { data: archivedHoldings } = useQuery({
    queryKey: ['assets', 'archived'],
    queryFn: () => assets.list(true),
    enabled: (txs ?? []).some((tx) => !holdings.some((h) => h.id === tx.asset_id)),
  })
  const holdingOf = (tx: AssetTransaction) =>
    holdings.find((h) => h.id === tx.asset_id) ?? archivedHoldings?.find((h) => h.id === tx.asset_id)

  // Bank-synced holdings are left out: their position comes from the
  // connection, so buys and sells can't be recorded against them by hand.
  const marketHoldings = useMemo(
    () => holdings.filter((h) => h.valuation_method === 'market_price' && !h.is_sold && h.connection_id == null),
    [holdings],
  )
  // Market holdings that exist but have no recorded buys → flagged in amber so
  // the user knows their average price / return can't be computed yet.
  const holdingsWithoutCost = useMemo(
    () => marketHoldings.filter((h) => h.average_price == null && h.units != null),
    [marketHoldings],
  )

  const [dialogOpen, setDialogOpen] = useState(false)
  const [editingTx, setEditingTx] = useState<AssetTransaction | null>(null)
  const [deletingId, setDeletingId] = useState<string | null>(null)

  // Form state
  const [formKind, setFormKind] = useState<'buy' | 'sell' | 'split'>('buy')
  const [formHolding, setFormHolding] = useState<string>('__new__')
  const [formTicker, setFormTicker] = useState('')
  const [formGroupId, setFormGroupId] = useState<string>('')
  const [formQuantity, setFormQuantity] = useState('')
  const [formPrice, setFormPrice] = useState('')
  const [formFee, setFormFee] = useState('')
  const [formOldUnits, setFormOldUnits] = useState('')
  const [formNewUnits, setFormNewUnits] = useState('')
  const [formDate, setFormDate] = useState<string>(localDateString)
  const localeSettled = useDisplayLocaleSettled()

  // The stored price keeps up to 12 decimals, more than the field shows: an
  // edit that leaves the price as it was prefilled sends the stored one back
  // instead of its rounding.
  const [storedPrice, setStoredPrice] = useState<{ text: string; value: number } | null>(null)

  function fillTradeNumbers(tx: AssetTransaction, loc: string) {
    const priceText = formNumberText(tx.price, loc, PRICE_PLACES)
    setFormQuantity(formNumberText(tx.quantity, loc, UNITS_PLACES))
    setFormPrice(priceText)
    setStoredPrice({ text: priceText, value: tx.price })
    setFormFee(tx.fee ? formNumberText(tx.fee, loc, MONEY_PLACES) : '')
  }

  // An edit opened before the number format settled was written in the
  // fallback format: write it again in the locale the drafts are fixed to.
  const numberLocale = useDraftLocale(dialogOpen, locale, localeSettled, (fixed) => {
    if (editingTx && editingTx.kind !== 'split') fillTradeNumbers(editingTx, fixed)
  })
  const trade = readTradeNumbers(formQuantity, formPrice, formFee, numberLocale)

  function afterChange() {
    queryClient.refetchQueries({ queryKey: ['asset-transactions'] })
    onChanged()
  }

  const saveMutation = useMutation({
    mutationFn: async () => {
      if (formKind === 'split') {
        // The save button stays disabled until the ratio parses.
        const ratio = parseSplitUnits(formOldUnits, formNewUnits)!
        const split = { old_units: ratio.oldUnits, new_units: ratio.newUnits, date: formDate }
        return editingTx
          ? assets.updateTransaction(editingTx.id, split)
          : assets.addTransaction(formHolding, { kind: 'split', ...split })
      }
      // The save button stays disabled until quantity and price read.
      const quantity = trade.quantityReading.value!
      const price = tradePrice!
      const fee = trade.feeReading.value ?? 0
      if (editingTx) {
        return assets.updateTransaction(editingTx.id, {
          kind: formKind,
          quantity,
          price,
          fee,
          date: formDate,
        })
      }
      if (formHolding === '__new__') {
        return assets.buy({
          ticker: formTicker.trim().toUpperCase(),
          quantity,
          price,
          fee,
          date: formDate,
          group_id: formGroupId || null,
        })
      }
      return assets.addTransaction(formHolding, { kind: formKind, quantity, price, fee, date: formDate })
    },
    onSuccess: () => {
      afterChange()
      setDialogOpen(false)
      setEditingTx(null)
      toast.success(t('assets.txSaved'))
    },
    onError: (e) => toast.error(assetErrorMessage(e, t('common.error'))),
  })

  const deleteMutation = useMutation({
    mutationFn: (id: string) => assets.deleteTransaction(id),
    onSuccess: () => {
      afterChange()
      setDeletingId(null)
      toast.success(t('assets.txDeleted'))
    },
    onError: (e) => toast.error(assetErrorMessage(e, t('common.error'))),
  })

  function openAdd() {
    setEditingTx(null)
    setFormKind('buy')
    setFormHolding(marketHoldings.length > 0 ? marketHoldings[0].id : '__new__')
    setFormTicker('')
    setFormGroupId('')
    setFormQuantity('')
    setFormPrice('')
    setFormFee('')
    setFormOldUnits('')
    setFormNewUnits('')
    setFormDate(localDateString())
    setDialogOpen(true)
  }

  function openEdit(tx: AssetTransaction) {
    setEditingTx(tx)
    setFormKind(tx.kind)
    setFormHolding(tx.asset_id)
    fillTradeNumbers(tx, locale)
    setFormOldUnits(`${tx.old_units ?? ''}`)
    setFormNewUnits(`${tx.new_units ?? ''}`)
    setFormDate(tx.date)
    setDialogOpen(true)
  }

  function openAddForHolding(holdingId: string) {
    setEditingTx(null)
    setFormKind('buy')
    setFormHolding(holdingId)
    setFormTicker('')
    setFormGroupId('')
    setFormQuantity('')
    setFormPrice('')
    setFormFee('')
    setFormOldUnits('')
    setFormNewUnits('')
    setFormDate(localDateString())
    setDialogOpen(true)
  }

  const isNewTicker = !editingTx && formHolding === '__new__'
  // Warn before a sell that exceeds the held quantity (no shorting). Only on a
  // fresh sell into an existing holding; edits are validated server-side.
  const selectedHolding = marketHoldings.find((h) => h.id === formHolding)
  const selectedHeldUnits = selectedHolding?.units ?? 0
  const tradeQuantity = trade.quantityReading.value
  const tradePrice =
    editingTx && storedPrice?.text === formPrice ? storedPrice.value : trade.priceReading.value
  const oversell =
    !editingTx && !isNewTicker && formKind === 'sell' && tradeQuantity != null && tradeQuantity > selectedHeldUnits
  // A split can only be added to a holding that can take one. Editing keeps the
  // kind the entry was saved with.
  const splitAllowed = !editingTx && !isNewTicker && !!selectedHolding && canRecordSplit(selectedHolding)
  const canSave =
    formKind === 'split'
      ? parseSplitUnits(formOldUnits, formNewUnits) !== null && !saveMutation.isPending
      : localeSettled &&
        !trade.invalid &&
        tradeQuantity != null &&
        tradeQuantity > 0 &&
        tradePrice != null &&
        (isNewTicker ? !!formTicker.trim() : true) &&
        !oversell &&
        !saveMutation.isPending

  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between">
        <p className="text-xs text-muted-foreground">{t('assets.txTabHint')}</p>
        {canWrite && (
          <Button onClick={openAdd} className="gap-1.5">
            <Plus size={16} />
            {t('assets.addTransaction')}
          </Button>
        )}
      </div>

      {/* Holdings with no recorded buys — flagged in amber so the user knows
          the average price / return is missing until they add their purchases. */}
      {holdingsWithoutCost.length > 0 && (
        <div className="space-y-1.5">
          {holdingsWithoutCost.map((h) => (
            <div
              key={h.id}
              className="flex items-center gap-3 px-4 py-2.5 rounded-lg border border-amber-300 bg-amber-50 dark:border-amber-800 dark:bg-amber-950/20"
            >
              <AlertTriangle size={16} className="text-amber-500 shrink-0" />
              <div className="flex-1 min-w-0">
                <p className="text-sm font-medium text-amber-900 dark:text-amber-200 truncate">
                  {getAssetLabel(h).primary}
                </p>
                <p className="text-[11px] text-amber-700 dark:text-amber-300/80">
                  {t('assets.noPriceWarning')}
                </p>
              </div>
              {canWrite && (
                <Button
                  size="sm"
                  variant="outline"
                  className="h-7 px-2.5 text-xs border-amber-400 text-amber-700 hover:bg-amber-100 dark:text-amber-300 dark:hover:bg-amber-900/40 shrink-0"
                  onClick={() => openAddForHolding(h.id)}
                >
                  {t('assets.addBuys')}
                </Button>
              )}
            </div>
          ))}
        </div>
      )}

      {isLoading ? (
        <div className="space-y-2">
          {Array.from({ length: 4 }).map((_, i) => <Skeleton key={i} className="h-12 rounded-lg" />)}
        </div>
      ) : (txs ?? []).length === 0 ? (
        holdingsWithoutCost.length === 0 ? (
          <div className="bg-card rounded-xl border border-border shadow-sm overflow-hidden text-center py-16 text-muted-foreground">
            <TrendingUp size={32} className="mx-auto mb-2 opacity-50" />
            <p>{t('assets.noTransactions')}</p>
          </div>
        ) : null
      ) : (
        <div className="rounded-xl border border-border overflow-hidden divide-y divide-border">
          {(txs ?? []).map((tx) => {
            const total = tx.quantity * tx.price
            const cur = tx.currency ?? 'USD'
            return (
              <div key={tx.id} className="flex items-center gap-3 px-4 py-3 hover:bg-muted/20 transition-colors">
                <Badge
                  variant="outline"
                  className={`text-[10px] px-1.5 py-0 shrink-0 ${TX_KIND_CONFIG[tx.kind].tone}`}
                >
                  {t(TX_KIND_CONFIG[tx.kind].labelKey)}
                </Badge>
                <div className="flex-1 min-w-0">
                  <p className="text-sm font-medium text-foreground truncate">
                    {tx.ticker || tx.asset_name}
                  </p>
                  <p className="text-[11px] text-muted-foreground tabular-nums">
                    {new Date(tx.date + 'T00:00:00').toLocaleDateString(dateLocale)} ·{' '}
                    {tx.kind === 'split'
                      ? splitRatio(tx, locale)
                      : <>{mask(formatUnits(tx.quantity, locale))} × {mask(formatCurrency(tx.price, cur, locale))}</>}
                  </p>
                </div>
                {tx.kind !== 'split' && (
                  <div className="text-end shrink-0">
                    <p className="text-sm font-semibold tabular-nums text-foreground">
                      {mask(formatCurrency(total, cur, locale))}
                    </p>
                    {tx.fee > 0 && (
                      <p className="text-[10px] text-muted-foreground tabular-nums">
                        {t('assets.txFee')} {mask(formatCurrency(tx.fee, cur, locale))}
                      </p>
                    )}
                  </div>
                )}
                {isSyncedTransaction(tx, holdingOf(tx)) && <SyncedTransactionBadge />}
                {canWrite && !isSyncedTransaction(tx, holdingOf(tx)) && (
                  <div className="flex items-center gap-1 shrink-0">
                    {canEditTransaction(tx, holdingOf(tx)) && (
                      <button
                        onClick={() => openEdit(tx)}
                        title={t('common.edit')}
                        className="p-1.5 rounded-lg text-muted-foreground hover:text-foreground hover:bg-muted transition-colors"
                      >
                        <Pencil size={14} />
                      </button>
                    )}
                    <button
                      onClick={() => setDeletingId(tx.id)}
                      title={t('common.delete')}
                      className="p-1.5 rounded-lg text-muted-foreground hover:text-rose-600 hover:bg-rose-50 transition-colors"
                    >
                      <Trash2 size={14} />
                    </button>
                  </div>
                )}
              </div>
            )
          })}
        </div>
      )}

      {/* Add / Edit transaction dialog */}
      <Dialog open={dialogOpen} onOpenChange={setDialogOpen}>
        <DialogContent className="max-w-md">
          <DialogHeader>
            <DialogTitle>{editingTx ? t('assets.editTransaction') : t('assets.addTransaction')}</DialogTitle>
          </DialogHeader>
          <div className="space-y-4">
            {/* Holding picker — only when adding (kind is locked on edit too) */}
            {!editingTx && (
              <div className="space-y-2">
                <Label>{t('assets.holding')}</Label>
                <select
                  className="bg-card border border-border focus:outline-none focus:ring-2 focus:ring-primary px-3 py-2 rounded-lg text-foreground text-sm w-full"
                  value={formHolding}
                  onChange={(e) => {
                    setFormHolding(e.target.value)
                    // A split only fits a holding that can take one.
                    const next = marketHoldings.find((h) => h.id === e.target.value)
                    if (e.target.value === '__new__' || (formKind === 'split' && !(next && canRecordSplit(next)))) {
                      setFormKind('buy')
                    }
                  }}
                >
                  <option value="__new__">{t('assets.newTicker')}</option>
                  {marketHoldings.map((h) => (
                    <option key={h.id} value={h.id}>
                      {h.ticker || getAssetDisplayName(h)}
                    </option>
                  ))}
                </select>
              </div>
            )}

            {isNewTicker && (
              <div className="grid grid-cols-2 gap-4">
                <div className="space-y-2">
                  <Label>{t('assets.ticker')}</Label>
                  <Input
                    value={formTicker}
                    onChange={(e) => setFormTicker(e.target.value)}
                    placeholder={t('assets.tickerPlaceholder')}
                  />
                </div>
                <div className="space-y-2">
                  <Label>{t('assets.wallet')}</Label>
                  <select
                    className="bg-card border border-border focus:outline-none focus:ring-2 focus:ring-primary px-3 py-2 rounded-lg text-foreground text-sm w-full"
                    value={formGroupId}
                    onChange={(e) => setFormGroupId(e.target.value)}
                  >
                    <option value="">{t('assets.noWallet')}</option>
                    {wallets.map((w) => (
                      <option key={w.id} value={w.id}>{w.name}</option>
                    ))}
                  </select>
                </div>
              </div>
            )}

            {/* Buy/Sell toggle — only for existing holdings (can't sell a new ticker).
                Split joins it when the holding can take one; an existing split
                keeps its type, since it can't become a trade. */}
            {!isNewTicker && editingTx?.kind !== 'split' && (
              <div className="space-y-2">
                <Label>{t('assets.txType')}</Label>
                <div className={`grid gap-2 ${splitAllowed ? 'grid-cols-3' : 'grid-cols-2'}`}>
                  {(['buy', 'sell', 'split'] as const).filter((k) => k !== 'split' || splitAllowed).map((k) => (
                    <button
                      key={k}
                      type="button"
                      className={`px-3 py-2 rounded-lg text-sm font-medium border transition-all ${formKind === k ? 'border-primary bg-primary/10 text-primary' : 'border-border text-muted-foreground hover:border-primary/50'}`}
                      onClick={() => setFormKind(k)}
                    >
                      {t(TX_KIND_CONFIG[k].labelKey)}
                    </button>
                  ))}
                </div>
              </div>
            )}

            {formKind === 'split' ? (
              <>
                <SplitFields
                  oldUnits={formOldUnits}
                  newUnits={formNewUnits}
                  onOldUnitsChange={setFormOldUnits}
                  onNewUnitsChange={setFormNewUnits}
                />
                <div className="space-y-2">
                  <Label>{t('assets.date')}</Label>
                  <DatePickerInput value={formDate} onChange={setFormDate} />
                </div>
              </>
            ) : (
              <>
                <TradeNumberFields
                  quantity={formQuantity}
                  price={formPrice}
                  fee={formFee}
                  onQuantityChange={setFormQuantity}
                  onPriceChange={setFormPrice}
                  onFeeChange={setFormFee}
                  readings={trade}
                  locale={numberLocale}
                  disabled={!localeSettled}
                  date={
                    <div className="space-y-2">
                      <Label>{t('assets.date')}</Label>
                      <DatePickerInput value={formDate} onChange={setFormDate} />
                    </div>
                  }
                />

                {oversell && (
                  <p className="flex items-center gap-1.5 text-xs text-amber-600 dark:text-amber-400">
                    <AlertTriangle size={13} className="shrink-0" />
                    {t('assets.oversellWarning', { available: formatUnits(selectedHeldUnits, locale) })}
                  </p>
                )}
                {tradeQuantity != null && tradePrice != null && tradeQuantity > 0 && (
                  <div className="flex items-center justify-between p-3 rounded-lg border border-border bg-muted/30">
                    <span className="text-xs font-medium text-muted-foreground">{t('assets.txTotal')}</span>
                    <span className="text-sm font-bold tabular-nums text-foreground">
                      {formatTransactionTotal(
                        tradeQuantity * tradePrice + (trade.feeReading.value ?? 0) * (formKind === 'buy' ? 1 : -1),
                        getTransactionTotalCurrency(holdings, formHolding, editingTx),
                        locale,
                      )}
                    </span>
                  </div>
                )}
              </>
            )}
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setDialogOpen(false)}>{t('common.cancel')}</Button>
            <Button onClick={() => saveMutation.mutate()} disabled={!canSave}>{t('common.save')}</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Delete confirmation */}
      <Dialog open={!!deletingId} onOpenChange={() => setDeletingId(null)}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t('assets.confirmDeleteTxTitle')}</DialogTitle>
          </DialogHeader>
          <p className="text-sm text-muted-foreground">{t('assets.confirmDeleteTx')}</p>
          <DialogFooter>
            <Button variant="outline" onClick={() => setDeletingId(null)}>{t('common.cancel')}</Button>
            <Button variant="destructive" onClick={() => deletingId && deleteMutation.mutate(deletingId)} disabled={deleteMutation.isPending}>
              {t('common.delete')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  )
}

// Inline buy/sell ledger shown when a holding row is expanded (the
// "Lançamentos" of the reference). Lists the holding's transactions and
// offers a one-tap add — the consolidated row above is recomputed server-side.
export function HoldingLedger({
  asset,
  locale,
  dateLocale,
  mask,
  canWrite,
  onAdd,
  onChanged,
}: {
  asset: Asset
  locale: string
  dateLocale: string
  mask: (v: string) => string
  canWrite: boolean
  onAdd: () => void
  onChanged: () => void
}) {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const { data: txs, isLoading } = useQuery({
    queryKey: ['asset-transactions', asset.id],
    queryFn: () => assets.transactions(asset.id),
  })

  const deleteMutation = useMutation({
    mutationFn: (id: string) => assets.deleteTransaction(id),
    onSuccess: () => {
      queryClient.refetchQueries({ queryKey: ['asset-transactions', asset.id] })
      queryClient.refetchQueries({ queryKey: ['asset-transactions'] })
      onChanged()
      toast.success(t('assets.txDeleted'))
    },
    onError: (e) => toast.error(assetErrorMessage(e, t('common.error'))),
  })

  return (
    <div className="border-t border-border bg-muted/10 px-4 py-4 space-y-3">
      <div className="flex items-center justify-between">
        <p className="text-[11px] font-semibold text-muted-foreground uppercase tracking-wider">
          {t('assets.ledgerTitle')}
        </p>
        {canWrite && (
          <Button size="sm" variant="outline" className="h-7 px-2 text-xs gap-1" onClick={onAdd}>
            <Plus size={13} />
            {t('assets.addTransaction')}
          </Button>
        )}
      </div>
      {isLoading ? (
        <Skeleton className="h-16 w-full rounded-lg" />
      ) : (txs ?? []).length === 0 ? (
        <p className="text-xs text-muted-foreground py-2">{t('assets.noLedgerYet')}</p>
      ) : (
        <div className="rounded-lg border border-border overflow-hidden divide-y divide-border bg-card">
          {(txs ?? []).map((tx) => (
            <div key={tx.id} className="flex items-center gap-3 px-3 py-2">
              <Badge
                variant="outline"
                className={`text-[9px] px-1 py-0 shrink-0 ${TX_KIND_CONFIG[tx.kind].tone}`}
              >
                {t(TX_KIND_CONFIG[tx.kind].labelKey)}
              </Badge>
              <span className="text-[11px] text-muted-foreground tabular-nums flex-1">
                {new Date(tx.date + 'T00:00:00').toLocaleDateString(dateLocale)} ·{' '}
                {tx.kind === 'split'
                  ? splitRatio(tx, locale)
                  : <>{mask(formatUnits(tx.quantity, locale))} × {mask(formatCurrency(tx.price, asset.currency, locale))}</>}
              </span>
              {tx.kind !== 'split' && (
                <span className="text-xs font-semibold tabular-nums text-foreground">
                  {mask(formatCurrency(tx.quantity * tx.price, asset.currency, locale))}
                </span>
              )}
              {isSyncedTransaction(tx, asset) && <SyncedTransactionBadge />}
              {canWrite && !isSyncedTransaction(tx, asset) && (
                <button
                  onClick={() => deleteMutation.mutate(tx.id)}
                  disabled={deleteMutation.isPending}
                  className="p-1 rounded text-muted-foreground/50 hover:text-rose-600 transition-colors"
                  title={t('common.delete')}
                >
                  <Trash2 size={12} />
                </button>
              )}
            </div>
          ))}
        </div>
      )}
    </div>
  )
}

// Lightweight dialog to add a buy/sell/split to an already-existing holding.
// Used by the holdings table ("+ add buys") and the inline ledger.
export function AddHoldingTransactionDialog({
  assetId,
  holding,
  locale,
  onClose,
  onChanged,
}: {
  assetId: string | null
  holding: Asset | null
  locale: string
  onClose: () => void
  onChanged: () => void
}) {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const [kind, setKind] = useState<'buy' | 'sell' | 'split'>('buy')
  const [quantity, setQuantity] = useState('')
  const [price, setPrice] = useState('')
  const [fee, setFee] = useState('')
  const [oldUnits, setOldUnits] = useState('')
  const [newUnits, setNewUnits] = useState('')
  const [date, setDate] = useState(localDateString)
  const localeSettled = useDisplayLocaleSettled()
  const numberLocale = useDraftLocale(!!assetId, locale, localeSettled, () => {})
  const trade = readTradeNumbers(quantity, price, fee, numberLocale)
  const tradeQuantity = trade.quantityReading.value
  const tradePrice = trade.priceReading.value

  const [formSource, setFormSource] = useState<{ assetId: typeof assetId } | null>(null)
  if (!formSource || formSource.assetId !== assetId) {
    setFormSource({ assetId })
    if (assetId) {
      setKind('buy')
      setQuantity('')
      setPrice('')
      setFee('')
      setOldUnits('')
      setNewUnits('')
      setDate(localDateString())
    }
  }

  const saveMutation = useMutation({
    mutationFn: () => {
      if (kind === 'split') {
        // The save button stays disabled until the ratio parses.
        const ratio = parseSplitUnits(oldUnits, newUnits)!
        return assets.addTransaction(assetId!, {
          kind: 'split',
          old_units: ratio.oldUnits,
          new_units: ratio.newUnits,
          date,
        })
      }
      // The save button stays disabled until quantity and price read.
      return assets.addTransaction(assetId!, {
        kind,
        quantity: tradeQuantity!,
        price: tradePrice!,
        fee: trade.feeReading.value ?? 0,
        date,
      })
    },
    onSuccess: () => {
      queryClient.refetchQueries({ queryKey: ['asset-transactions'] })
      if (assetId) queryClient.refetchQueries({ queryKey: ['asset-transactions', assetId] })
      onChanged()
      onClose()
      toast.success(t('assets.txSaved'))
    },
    onError: (e) => toast.error(assetErrorMessage(e, t('common.error'))),
  })

  const cur = holding?.currency ?? 'USD'
  const heldUnits = holding?.units ?? 0
  // A synced holding's units are the bank's, not what its hand trades add up
  // to: a past sell can be larger, so the server checks it against the ledger.
  const oversell =
    kind === 'sell' && holding?.connection_id == null && tradeQuantity != null && tradeQuantity > heldUnits
  const splitAllowed = !!holding && canRecordSplit(holding)
  const canSave =
    kind === 'split'
      ? parseSplitUnits(oldUnits, newUnits) !== null && !saveMutation.isPending
      : localeSettled
        && !trade.invalid
        && tradeQuantity != null
        && tradeQuantity > 0
        && tradePrice != null
        && !oversell
        && !saveMutation.isPending

  return (
    <Dialog open={!!assetId} onOpenChange={(o) => { if (!o) onClose() }}>
      <DialogContent className="max-w-md">
        <DialogHeader>
          <DialogTitle>
            {t('assets.addTransaction')}{holding ? ` · ${holding.ticker || getAssetDisplayName(holding)}` : ''}
          </DialogTitle>
        </DialogHeader>
        <div className="space-y-4">
          {holding?.connection_id != null && (
            <p className="text-xs text-muted-foreground">{t('assets.syncedTradesSetCost')}</p>
          )}
          <div className="space-y-2">
            <Label>{t('assets.txType')}</Label>
            <div className={`grid gap-2 ${splitAllowed ? 'grid-cols-3' : 'grid-cols-2'}`}>
              {(['buy', 'sell', 'split'] as const).filter((k) => k !== 'split' || splitAllowed).map((k) => (
                <button
                  key={k}
                  type="button"
                  className={`px-3 py-2 rounded-lg text-sm font-medium border transition-all ${kind === k ? 'border-primary bg-primary/10 text-primary' : 'border-border text-muted-foreground hover:border-primary/50'}`}
                  onClick={() => setKind(k)}
                >
                  {t(TX_KIND_CONFIG[k].labelKey)}
                </button>
              ))}
            </div>
          </div>
          {kind === 'split' ? (
            <>
              <SplitFields
                oldUnits={oldUnits}
                newUnits={newUnits}
                onOldUnitsChange={setOldUnits}
                onNewUnitsChange={setNewUnits}
              />
              <div className="space-y-2">
                <Label>{t('assets.date')}</Label>
                <DatePickerInput value={date} onChange={setDate} />
              </div>
            </>
          ) : (
            <>
              <TradeNumberFields
                quantity={quantity}
                price={price}
                fee={fee}
                onQuantityChange={setQuantity}
                onPriceChange={setPrice}
                onFeeChange={setFee}
                readings={trade}
                locale={numberLocale}
                disabled={!localeSettled}
                date={
                  <div className="space-y-2">
                    <Label>{t('assets.date')}</Label>
                    <DatePickerInput value={date} onChange={setDate} />
                  </div>
                }
              />
              {oversell && (
                <p className="flex items-center gap-1.5 text-xs text-amber-600 dark:text-amber-400">
                  <AlertTriangle size={13} className="shrink-0" />
                  {t('assets.oversellWarning', { available: formatUnits(heldUnits, locale) })}
                </p>
              )}
              {tradeQuantity != null && tradePrice != null && tradeQuantity > 0 && (
                <div className="flex items-center justify-between p-3 rounded-lg border border-border bg-muted/30">
                  <span className="text-xs font-medium text-muted-foreground">{t('assets.txTotal')}</span>
                  <span className="text-sm font-bold tabular-nums text-foreground">
                    {formatCurrency(tradeQuantity * tradePrice + (trade.feeReading.value ?? 0) * (kind === 'buy' ? 1 : -1), cur, locale)}
                  </span>
                </div>
              )}
            </>
          )}
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={onClose}>{t('common.cancel')}</Button>
          <Button onClick={() => saveMutation.mutate()} disabled={!canSave}>{t('common.save')}</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
