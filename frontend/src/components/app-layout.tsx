import { useState, useCallback, useEffect, useMemo, useRef, lazy, Suspense } from 'react'
import {
  getAccountName,
  sidebarAccountBalance,
  sidebarAccounts,
  sortAccountsByAbsoluteBalance,
  hasFxEstimate,
  sumAccountsTotal,
} from '@/lib/account-utils'
import { Link, Outlet, useLocation, useNavigate } from 'react-router-dom'
import { useTranslation } from 'react-i18next'
import { useDisplayLocale } from '@/hooks/use-display-locale'
import { useQuery } from '@tanstack/react-query'
import { useAuth } from '@/contexts/auth-context'
import { useCollectionFilter } from '@/contexts/collection-filter-context'
import { useWorkspace } from '@/contexts/workspace-context'
import { useSidebarState } from '@/contexts/sidebar-state-context'
import { NotificationBell } from '@/components/notification-bell'
import { CollectionSelector } from '@/components/collection-selector'
import { ConnectionLost } from '@/components/connection-lost'
import { EmailChangeDialog } from '@/components/email-change-dialog'
import { auth as authApi } from '@/lib/api'
import { resolveSupportedLang } from '@/lib/i18n'
import { useChooseLanguage } from '@/hooks/use-choose-language'
import { OnboardingTour } from '@/components/onboarding-tour'
import { markOnboardingDoneHere, onboardingDoneHere } from '@/lib/onboarding-done'
import { OnboardingConversation, type OnboardingResult } from '@/components/onboarding-conversation'
import { accounts as accountsApi, transactions as transactionsApi } from '@/lib/api'
import { Button } from '@/components/ui/button'
import { Avatar, AvatarFallback } from '@/components/ui/avatar'
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuPortal,
  DropdownMenuSeparator,
  DropdownMenuSub,
  DropdownMenuSubContent,
  DropdownMenuSubTrigger,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu'
import { cn } from '@/lib/utils'
import { APP_VERSION } from '@/lib/build-info'
import { ShellLogo } from '@/components/shell-logo'
import { UpdateAvailableBanner } from '@/components/update-available-banner'
import { AccountClosingNotice } from '@/components/account-closing-notice'
import { QuotaExcessBanner } from '@/components/quota-excess-banner'
import { UpdateAvailableDialog } from '@/components/update-available-dialog'
import { WorkspaceSwitcher } from '@/components/workspace-switcher'
import { AccountSecurityItems } from '@/components/account-security-items'
import { navItems, visibleNavItems, type NavItem } from '@/lib/nav-items'
import {
  Menu,
  ChevronLeft,
  ChevronRight,
  Eye,
  EyeOff,
  Languages,
  Check,
  Shield,
  Gauge,
  Palette,
  AlertCircle,
  X,
} from 'lucide-react'
import { useMediaQuery } from '@/hooks/use-media-query'
import { usePrivacyMode } from '@/hooks/use-privacy-mode'
import { ChangePasswordDialog } from '@/components/change-password-dialog'
import { BackupDialog } from '@/components/backup-dialog'
import { AccessLogDialog } from '@/components/access-log-dialog'
import { WorkspaceSuspendedNotice } from '@/components/workspace-suspended-notice'
import { UsageLimitsDialog } from '@/components/usage-limits-dialog'
import { useMyQuotas } from '@/hooks/use-quota'
import { TwoFactorSetup } from '@/components/two-factor-setup'
import { PasskeyManagementDialog } from '@/components/passkey-management-dialog'
import { AccessTokensDialog } from '@/components/access-tokens-dialog'
import { CommandPalette } from '@/components/command-palette'
import { useCommandPaletteHotkey } from '@/hooks/use-command-palette-hotkey'
import { GlobalChatPanel } from '@/components/global-chat-panel'
import { AgentButton } from '@/components/agents/agent-button'
import { agentStatus, useActiveRuns, useUnreadAnswers } from '@/hooks/use-active-runs'
import type { AgentRunNow, AgentUnreadAnswer } from '@/lib/api'
import { useFeatureFlags } from '@/hooks/use-feature-flags'
import { Flag, Plus, Puzzle, Search, Sparkles } from 'lucide-react'
import { useAppTheme } from '@/hooks/use-app-theme'
import { LibraryProvider } from '@/components/library-provider'
import { useLibrary } from '@/contexts/library-context'
import { AssistantContext, useAssistant } from '@/contexts/assistant-context'
import { useLocalAuthEnabled } from '@/hooks/use-local-auth'
import { formatCurrency } from '@/lib/format'

const QuickAddTransaction = lazy(() => import('@/components/quick-add-transaction'))

/** The phone header's icon buttons: a 44 px touch target around an icon that keeps its size. */
const MOBILE_HEADER_BUTTON =
  'inline-flex size-11 shrink-0 items-center justify-center rounded-md text-sidebar-muted transition-colors hover:text-sidebar-foreground'

/** Placeholder rows shown while the workspace's module list is in flight. */
function NavSkeleton() {
  return (
    <div className="flex flex-col gap-0.5" aria-hidden>
      {[3, 2, 7].map((count, section) => (
        <div key={section} className={cn('flex flex-col gap-0.5', section > 0 && 'pt-3')}>
          <div className="px-3 pt-1 pb-1">
            <div className="h-2 w-16 rounded bg-sidebar-accent/60 animate-pulse" />
          </div>
          {Array.from({ length: count }).map((_, row) => (
            <div key={row} className="flex items-center gap-3 px-3 py-2">
              <div className="h-4 w-4 rounded bg-sidebar-accent/60 animate-pulse" />
              <div className="h-3 flex-1 max-w-[7rem] rounded bg-sidebar-accent/40 animate-pulse" />
            </div>
          ))}
        </div>
      ))}
    </div>
  )
}

/** Shown in the content area while a page's code loads. */
function PageLoading() {
  return (
    <div className="flex items-center justify-center min-h-[50vh]">
      <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-primary" />
    </div>
  )
}

export function AppLayout() {
  const { t } = useTranslation()
  const { user, logout, updateUser } = useAuth()
  const { activeAccountIds } = useCollectionFilter()
  const userCurrency = user?.preferences?.currency_display ?? 'USD'
  const locale = useDisplayLocale()
  // The theme picked from the library, kept on the page in light and dark.
  useAppTheme()
  const location = useLocation()
  const [sidebarOpen, setSidebarOpen] = useState(false)
  const mobileMenuTrigger = useRef<HTMLButtonElement>(null)
  const mobileMenuClose = useRef<HTMLButtonElement>(null)
  const [quickAddOpen, setQuickAddOpen] = useState(false)
  const { collapsed: desktopSidebarCollapsed, toggleCollapsed: toggleDesktopSidebar } = useSidebarState()
  const [accountsExpanded, setAccountsExpanded] = useState(true)
  const [accountsShowAll, setAccountsShowAll] = useState(false)
  const { privacyMode, togglePrivacyMode, mask } = usePrivacyMode()
  const [changePasswordOpen, setChangePasswordOpen] = useState(false)
  const [twoFactorOpen, setTwoFactorOpen] = useState(false)
  const [passkeysOpen, setPasskeysOpen] = useState(false)
  const [accessTokensOpen, setAccessTokensOpen] = useState(false)
  const [backupOpen, setBackupOpen] = useState(false)
  const [accessLogOpen, setAccessLogOpen] = useState(false)
  const [usageLimitsOpen, setUsageLimitsOpen] = useState(false)
  const [paletteOpen, setPaletteOpen] = useState(false)
  const [chatOpen, setChatOpen] = useState(false)
  // Set by the phone menu's item, which is gone by the time the chat closes.
  const chatReturnFocus = useRef<HTMLButtonElement | null>(null)
  // A run picked from the agent button opens the chat on its conversation.
  const [chatFocus, setChatFocus] = useState<{ agentId: string | null; conversationId: string; nonce: number } | null>(null)
  // A message the assistant widget sent, waiting for the chat to pick it up.
  const [chatMessage, setChatMessage] = useState<string | null>(null)
  const [updateDialogOpen, setUpdateDialogOpen] = useState(false)
  useCommandPaletteHotkey(setPaletteOpen)
  // Tailwind's `lg`. Only the bell on screen mounts, as each one polls.
  const isDesktop = useMediaQuery('(min-width: 64rem)')
  // Below Tailwind's `md`: the header's search is a field there, in the logo's place.
  const isPhone = useMediaQuery('(width < 48rem)')
  // The button that gets the focus back when the palette closes.
  const paletteReturnFocus = useRef<HTMLButtonElement | null>(null)
  const searchLabel = t(isPhone ? 'cmdk.searchSecuro' : 'cmdk.triggerLabel')
  const searchName = t(isPhone ? 'cmdk.searchSecuro' : 'cmdk.triggerAria')
  const mobileMenuOpen = !isDesktop && sidebarOpen
  useEffect(() => {
    if (!mobileMenuOpen) return
    const trigger = mobileMenuTrigger.current
    mobileMenuClose.current?.focus()
    const handleEscape = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && !event.defaultPrevented) setSidebarOpen(false)
    }
    document.addEventListener('keydown', handleEscape)
    return () => {
      document.removeEventListener('keydown', handleEscape)
      if (trigger?.getClientRects().length) trigger.focus()
    }
  }, [mobileMenuOpen])
  const { agentsEnabled } = useFeatureFlags()
  const {
    hasModule,
    isLoading: workspaceLoading,
    loadFailed: workspaceLoadFailed,
    refresh: refreshWorkspaces,
    canWrite,
  } = useWorkspace()
  // The chat is offered only to members who can write. Sending a message
  // reaches a tool set that persists — `propose_create_transaction` and its
  // siblings — so the backend refuses it for a read-only role. Showing the
  // panel anyway would put a raw `403: {"detail":"Read-only role"}` in front
  // of the user, which is what happened before this guard.
  //
  // This costs a viewer the ability to *ask* questions, which is a real use
  // case. Restoring it means making the agent's tools role-aware so a
  // read-only session only exposes the reading ones; then this becomes
  // `agentsEnabled` again.
  const chatAvailable = agentsEnabled && canWrite
  const activeRuns = useActiveRuns(chatAvailable)
  const unreadAnswers = useUnreadAnswers(chatAvailable)
  const openRun = (run: AgentRunNow) => {
    if (run.conversation_id) {
      setChatFocus({ agentId: run.agent_id, conversationId: run.conversation_id, nonce: Date.now() })
    }
    setChatOpen(true)
  }
  const openUnread = (item: AgentUnreadAnswer) => {
    setChatFocus({ agentId: item.agent_id, conversationId: item.conversation_id, nonce: Date.now() })
    setChatOpen(true)
  }
  const localAuthEnabled = useLocalAuthEnabled()
  /** From the phone's menu to the chat. */
  const leaveMenuForChat = () => {
    chatReturnFocus.current = mobileMenuTrigger.current
    setSidebarOpen(false)
  }

  // ⌘J / Ctrl+J toggles the global slide-over chat from anywhere.
  // Distinct from ⌘K (command palette) so users can have both open.
  // Gated on agentsEnabled so the hotkey is a no-op when the feature is
  // off — keeps ⌘J free for browsers/other tools.
  useEffect(() => {
    if (!chatAvailable) return
    const handler = (e: KeyboardEvent) => {
      const isMod = e.metaKey || e.ctrlKey
      if (isMod && (e.key === 'j' || e.key === 'J')) {
        e.preventDefault()
        setChatOpen((prev) => !prev)
      }
    }
    document.addEventListener('keydown', handler)
    return () => document.removeEventListener('keydown', handler)
  }, [chatAvailable])
  // The "Agents" management page used to live in the sidebar, but it's
  // a configuration surface (KB upload, providers, default selection),
  // not a daily destination. Moved to the user menu (Change password,
  // 2FA, Backups, AI agents).
  const finalNavItems: NavItem[] = useMemo(
    () => visibleNavItems(navItems, hasModule),
    [hasModule],
  )
  // What the phone's menu holds that its button has to tell about.
  const hasMenuNews = isPhone && chatAvailable && activeRuns.length + unreadAnswers.length > 0
  const isMac =
    typeof navigator !== 'undefined' &&
    /Mac|iPhone|iPad|iPod/.test(navigator.platform)

  const showTour =
    user &&
    !user.preferences?.onboarding_completed &&
    !onboardingDoneHere(user.id)
  // A first access opens on the conversation (ADR 0072). Kept on the screen
  // too, so a failed save does not ask again.
  const [firstAccessDone, setFirstAccessDone] = useState(false)
  // The conversation saves the confirmation before it hands over, so once it
  // opens it stays until it calls back, whatever the account says meanwhile.
  const [welcomeOpened, setWelcomeOpened] = useState(false)
  const needsWelcome = !!showTour && !user.preferences?.first_access_confirmed
  if (needsWelcome && !welcomeOpened && !firstAccessDone) setWelcomeOpened(true)
  // Not gated on the tour: the conversation saves `onboarding_completed`
  // before its last requests, and must stay until it calls back.
  const showFirstAccess = !firstAccessDone && (needsWelcome || welcomeOpened)
  // The conversation first mounts once the workspace list is known, then
  // stays (see `conversation` below).
  const [conversationMounted, setConversationMounted] = useState(false)
  if (showFirstAccess && !workspaceLoading && !conversationMounted) setConversationMounted(true)

  const handleTourComplete = useCallback(async () => {
    if (user) markOnboardingDoneHere(user.id)
    try {
      const prefs = {
        ...(user?.preferences || {}),
        onboarding_completed: true,
      }
      const updated = await authApi.updateMe({ preferences: prefs })
      updateUser(updated)
    } catch {
      // localStorage fallback is already set
    }
  }, [user, updateUser])

  const assistant = useMemo(
    () => ({
      available: chatAvailable,
      ask: (message: string) => {
        setChatMessage(message)
        setChatOpen(true)
      },
      open: () => setChatOpen(true),
    }),
    [chatAvailable],
  )

  // The agents pages send here, asking for the chat, on a managed instance
  // (ADR 0064): its one assistant lives in the chat, not in a builder.
  const navigateTo = useNavigate()
  // The conversation saved everything it learned; take the person where
  // their numbers come from, and let the assistant speak first if it did.
  // While it hands over, the app is already there behind it.
  const [onboardingLeaving, setOnboardingLeaving] = useState(false)
  // The history entry it left from, until the navigation away commits: that
  // happens in a transition, and the page still under the old address (the
  // dashboard) would mount meanwhile and replace the new entry with its own.
  const [onboardingFrom, setOnboardingFrom] = useState<string | null>(null)
  if (onboardingFrom !== null && location.key !== onboardingFrom) setOnboardingFrom(null)
  // The chat it became opens in place, once, with no slide of its own.
  const [chatInstant, setChatInstant] = useState(false)
  const handleOnboardingLeaving = useCallback(
    (result: OnboardingResult) => {
      setOnboardingLeaving(true)
      setOnboardingFrom(location.key)
      // "Connect my bank" lands with the bank picker open.
      navigateTo(
        result.destination === 'dashboard' ? '/' : `/${result.destination}`,
        result.destination === 'accounts' ? { state: { connectBank: true } } : undefined,
      )
    },
    [navigateTo, location.key],
  )
  const handleOnboardingDone = useCallback((result: OnboardingResult) => {
    setFirstAccessDone(true)
    setOnboardingLeaving(false)
    if (result.greeting) {
      setChatInstant(true)
      setChatFocus({ agentId: result.greeting.agentId, conversationId: result.greeting.conversationId, nonce: Date.now() })
      setChatOpen(true)
    }
  }, [])
  const openAssistantRequested =
    Boolean((location.state as { openAssistant?: boolean } | null)?.openAssistant) && !workspaceLoading
  // Opened once per request (keyed by the history entry), while rendering.
  const [assistantRequestSeen, setAssistantRequestSeen] = useState<string | null>(null)
  if (openAssistantRequested && assistantRequestSeen !== location.key) {
    setAssistantRequestSeen(location.key)
    if (chatAvailable) setChatOpen(true)
  }
  // Then the request leaves the history entry, so a reload doesn't repeat it.
  useEffect(() => {
    if (openAssistantRequested) navigateTo(location.pathname, { replace: true, state: null })
  }, [openAssistantRequested, navigateTo, location.pathname])

  // The full agent page opened a page for the person (ADR 0073): its
  // conversation is the one the agent button brings back. Taken once per
  // history entry, then dropped from it (the filters in the address stay).
  const handedFocus = (location.state as { assistantFocus?: { agentId: string; conversationId: string } } | null)
    ?.assistantFocus
  const [handOffSeen, setHandOffSeen] = useState<string | null>(null)
  if (handedFocus && handOffSeen !== location.key) {
    setHandOffSeen(location.key)
    // Each history entry has its own key: a nonce that changes with it.
    setChatFocus({ ...handedFocus, nonce: [...location.key].reduce((n, c) => (n * 31 + c.charCodeAt(0)) | 0, 7) })
  }
  useEffect(() => {
    if (handedFocus) navigateTo(location.pathname + location.search, { replace: true, state: null })
  }, [handedFocus, navigateTo, location.pathname, location.search])

  const userInitial = user?.email?.charAt(0).toUpperCase() ?? '?'
  const { data: accountsList } = useQuery({
    queryKey: ['accounts'],
    queryFn: () => accountsApi.list(),
    // Without a workspace the request has no scope and can only fail.
    enabled: !workspaceLoadFailed,
  })

  // Flagged rows past their reminder date, counted next to Transactions.
  // Under the 'transactions' key so any edit to a row refreshes it.
  const { data: flaggedSummary } = useQuery({
    queryKey: ['transactions', 'flagged-summary'],
    queryFn: () => transactionsApi.flaggedSummary(),
    enabled: hasModule('transactions'),
    staleTime: 60_000,
  })
  const overdueFlags = flaggedSummary?.overdue ?? 0

  const allAccounts = sidebarAccounts(accountsList ?? [])
  // When a collection is active, the sidebar list + total reflect only its
  // accounts (issue #105). null = all accounts.
  const visibleAccounts = activeAccountIds
    ? allAccounts.filter((a) => activeAccountIds.includes(a.id))
    : allAccounts
  const totalBalance = sumAccountsTotal(visibleAccounts)
  // A foreign account without a real rate adds its native amount, so the
  // total is an estimate; flag it like the dashboard does (#1165, #1474).
  const totalHasFxFallback = hasFxEstimate(visibleAccounts)
  const versionA11yLabel = t('app.versionAriaLabel', { version: APP_VERSION })

  // The workspace list could not be fetched: nothing here is "off", the data
  // is simply unavailable. Rendering the shell would show an accountless
  // sidebar and an empty page, so say what happened and keep the URL (#292).
  if (workspaceLoadFailed) {
    return (
      <div className="flex min-h-dvh items-center justify-center bg-background">
        <ConnectionLost onRetry={() => { void refreshWorkspaces() }} />
      </div>
    )
  }

  // The first sign-in starts on an empty page with the conversation alone;
  // the app appears as it hands over. Both returns keep the conversation in
  // the same place, so it is not remounted when the app joins it.
  // First mounted once the workspace list is known (a business workspace
  // starts on its own questions), then kept: a list reloaded later (a
  // business opened by the answers) must not restart it with its answers lost.
  const conversation = showFirstAccess && (conversationMounted || !workspaceLoading) ? (
    <OnboardingConversation onLeaving={handleOnboardingLeaving} onDone={handleOnboardingDone} />
  ) : null
  if ((showFirstAccess && !onboardingLeaving) || onboardingFrom !== null) {
    return <>{conversation}</>
  }

  return (
    <>
    {conversation}
    <AssistantContext.Provider value={assistant}>
    <LibraryProvider>
    <div className="min-h-dvh bg-background">
      {/* Mobile header */}
      <header inert={mobileMenuOpen} data-top-bar className="sticky top-0 z-40 flex h-14 items-center gap-3 bg-sidebar border-b border-sidebar-border px-4 lg:hidden">
        <button
          ref={mobileMenuTrigger}
          type="button"
          onClick={() => setSidebarOpen(true)}
          className={cn(MOBILE_HEADER_BUTTON, '-mx-3')}
          aria-label={[t('app.toggleMenu'), ...(hasMenuNews ? agentStatus(t, activeRuns.length, unreadAnswers.length) : [])].join(' · ')}
          aria-controls="app-sidebar"
          aria-expanded={mobileMenuOpen}
        >
          <span className="relative flex">
            <Menu size={20} />
            {hasMenuNews && (
              <span className="absolute -end-1 -top-1 size-2 rounded-full bg-primary" data-testid="menu-agent-dot" aria-hidden />
            )}
          </span>
        </button>
        {isPhone ? (
          // The button is the 44 px target; the field drawn inside it is 40 px.
          <button
            type="button"
            onClick={(event) => {
              paletteReturnFocus.current = event.currentTarget
              setPaletteOpen(true)
            }}
            className="group flex h-11 min-w-0 flex-1 items-center outline-none"
          >
            <span className="flex h-10 min-w-0 flex-1 items-center gap-2 rounded-[calc(var(--radius)+2px)] bg-muted px-3 text-sm text-[color-mix(in_srgb,var(--muted-foreground)_83%,var(--foreground))] group-focus-visible:ring-2 group-focus-visible:ring-ring">
              <Search size={18} className="shrink-0" />
              <span className="truncate">{searchName}</span>
            </span>
          </button>
        ) : (
          <Link
            to="/"
            className="flex items-center gap-2 -mx-1 px-1 py-1 rounded-md hover:bg-sidebar-accent transition-colors"
            aria-label={t('app.name')}
            title={t('nav.dashboard')}
          >
            <ShellLogo size={22} className="text-primary shrink-0" />
            <span className="font-bold text-sidebar-foreground">{t('app.name')}</span>
          </Link>
        )}
        <div className={cn('-me-1.5 flex items-center', isPhone ? '-ms-2' : 'ms-auto')}>
          {!isPhone && (
            <button
              onClick={() => setPaletteOpen(true)}
              className={MOBILE_HEADER_BUTTON}
              title={t('cmdk.triggerAria')}
              aria-label={t('cmdk.triggerAria')}
            >
              <Search size={18} />
            </button>
          )}
          {!isDesktop && (
            <NotificationBell
              size={18}
              className={MOBILE_HEADER_BUTTON}
              badgeOnIcon
            />
          )}
          {chatAvailable && !isPhone && (
            <AgentButton
              variant="icon"
              runs={activeRuns}
              unread={unreadAnswers}
              onOpen={() => setChatOpen(true)}
              onOpenRun={openRun}
              onOpenUnread={openUnread}
              title={t('agents.globalChat.openHint')}
              className={MOBILE_HEADER_BUTTON}
            />
          )}
          <button
            onClick={togglePrivacyMode}
            className={MOBILE_HEADER_BUTTON}
            title={privacyMode ? t('privacy.show') : t('privacy.hide')}
            aria-label={privacyMode ? t('privacy.show') : t('privacy.hide')}
          >
            {privacyMode ? <EyeOff size={18} /> : <Eye size={18} />}
          </button>
          <UserMenu
            userInitial={userInitial}
            logout={logout}
            onChangePassword={() => setChangePasswordOpen(true)}
            onTwoFactor={() => setTwoFactorOpen(true)}
            onPasskeys={() => setPasskeysOpen(true)}
            onAccessTokens={() => setAccessTokensOpen(true)}
            localAuthEnabled={localAuthEnabled}
            agentsEnabled={agentsEnabled}
            onBackup={() => setBackupOpen(true)}
            onAccessLog={() => setAccessLogOpen(true)}
            onUsageLimits={() => setUsageLimitsOpen(true)}
            dark
            isAdmin={user?.is_superuser}
          />
        </div>
      </header>

      <div className="flex">
        {/* Sidebar overlay for mobile */}
        {mobileMenuOpen && (
          <div
            className="fixed inset-0 z-40 bg-black/50 lg:hidden"
            onClick={() => setSidebarOpen(false)}
          />
        )}

        {/* Sidebar */}
        <aside
          id="app-sidebar"
          inert={!isDesktop && !mobileMenuOpen}
          aria-hidden={!isDesktop && !mobileMenuOpen ? true : undefined}
          data-collapsed={desktopSidebarCollapsed}
          className={cn(
            'group/sidebar fixed inset-y-0 start-0 z-50 w-60 bg-sidebar border-e border-sidebar-border flex flex-col transform transition-[transform,width] duration-300 ease-in-out motion-reduce:transition-none lg:translate-x-0 shrink-0',
            mobileMenuOpen ? 'translate-x-0' : 'max-lg:invisible max-lg:-translate-x-full max-lg:rtl:translate-x-full',
            desktopSidebarCollapsed ? 'lg:w-16' : 'lg:w-60',
          )}
        >
          {/* Logo — clickable link to the dashboard. Replaces the
              dedicated 'Painel' nav item so the sidebar stays focused
              on the main destinations. */}
          {/* Collapsed on desktop, the header becomes a column: logo on
              top, then the privacy button, so nothing the expanded header
              offers goes missing in the rail. The header holds the logo
              and the one switch people reach for in public; the rest
              is in the top bar or the account menu. */}
          <div className={cn(
            'flex h-16 min-h-16 items-center justify-between px-5 border-b border-sidebar-border shrink-0',
            desktopSidebarCollapsed && 'lg:h-auto lg:min-h-0 lg:flex-col lg:justify-center lg:gap-2 lg:px-0 lg:py-3',
          )}>
            <Link
              to="/"
              className="flex items-center gap-2.5 -mx-1 px-1 py-1 rounded-md hover:bg-sidebar-accent transition-colors"
              onClick={() => setSidebarOpen(false)}
              aria-label={t('app.name')}
              title={t('nav.dashboard')}
            >
              <ShellLogo size={24} className="text-primary shrink-0" />
              <span className={cn(
                'font-bold text-lg text-sidebar-foreground tracking-tight',
                desktopSidebarCollapsed && 'lg:hidden',
              )}>
                {t('app.name')}
              </span>
            </Link>
            <div className={cn(
              'flex items-center gap-0.5',
              desktopSidebarCollapsed && 'lg:flex-col lg:gap-1',
            )}>
              <button
                ref={mobileMenuClose}
                type="button"
                onClick={() => setSidebarOpen(false)}
                className="grid size-10 place-items-center rounded-md text-sidebar-muted hover:bg-sidebar-accent lg:hidden"
                aria-label={t('common.close')}
              >
                <X size={20} />
              </button>
              <button
                onClick={togglePrivacyMode}
                className={cn(
                  'text-sidebar-muted hover:text-sidebar-foreground transition-colors p-1 rounded-md hover:bg-sidebar-accent',
                  desktopSidebarCollapsed && 'lg:flex lg:h-9 lg:w-9 lg:items-center lg:justify-center lg:p-0 lg:[&>svg]:h-[18px] lg:[&>svg]:w-[18px]',
                )}
                title={privacyMode ? t('privacy.show') : t('privacy.hide')}
                aria-label={privacyMode ? t('privacy.show') : t('privacy.hide')}
              >
                {privacyMode ? <EyeOff size={16} /> : <Eye size={16} />}
              </button>
            </div>
          </div>

          {/* The collapse handle sits on the sidebar's edge, halfway out,
              vertically centred in the viewport: the border is the thing
              that moves, so that is where the control lives. Shown on
              hover and on keyboard focus so it never crowds the header. */}
          <button
            type="button"
            onClick={toggleDesktopSidebar}
            className="hidden lg:flex absolute top-1/2 -end-3 -translate-y-1/2 h-6 w-6 items-center justify-center rounded-full border border-border bg-card text-muted-foreground shadow-sm opacity-0 transition-opacity hover:text-foreground focus-visible:opacity-100 group-hover/sidebar:opacity-100"
            title={desktopSidebarCollapsed ? t('nav.expandSidebar') : t('nav.collapseSidebar')}
            aria-label={desktopSidebarCollapsed ? t('nav.expandSidebar') : t('nav.collapseSidebar')}
            aria-expanded={!desktopSidebarCollapsed}
          >
            {desktopSidebarCollapsed ? <ChevronRight size={14} /> : <ChevronLeft size={14} />}
          </button>

          {/* Command palette trigger */}
          <div className={cn('px-3 pt-3', desktopSidebarCollapsed && 'lg:px-2')}>
            <button
              type="button"
              onClick={() => setPaletteOpen(true)}
              className={cn(
                'group flex w-full items-center gap-2 rounded-lg border border-sidebar-border/80 bg-sidebar-accent/40 px-3 py-2',
                'text-[12.5px] text-sidebar-muted transition-all',
                'hover:bg-sidebar-accent hover:text-sidebar-foreground hover:border-sidebar-border',
                desktopSidebarCollapsed && 'lg:justify-center lg:px-0',
              )}
              aria-label={searchName}
            >
              <Search size={13} className="shrink-0" />
              <span className={cn('flex-1 text-start', desktopSidebarCollapsed && 'lg:hidden')}>{searchLabel}</span>
              <kbd className={cn('hidden lg:inline-flex h-[17px] items-center rounded border border-sidebar-border bg-sidebar px-1 font-mono text-[9.5px] font-semibold text-sidebar-muted/80', desktopSidebarCollapsed && 'lg:hidden')}>
                {isMac ? '⌘' : 'Ctrl'}&nbsp;K
              </kbd>
            </button>
          </div>

          <div className="flex-1 min-h-0 overflow-y-auto">
          {/* The chat opens over any page, so it sits above the pages' groups. */}
          {isPhone && chatAvailable && (
            <div className="px-3 pt-1">
              <AgentButton
                variant="menu"
                runs={activeRuns}
                unread={unreadAnswers}
                onOpen={() => {
                  leaveMenuForChat()
                  setChatOpen(true)
                }}
                onOpenRun={(run) => {
                  leaveMenuForChat()
                  openRun(run)
                }}
                onOpenUnread={(item) => {
                  leaveMenuForChat()
                  openUnread(item)
                }}
                title={t('agents.globalChat.title')}
                // A nav item's look; the pseudo-element makes its target 44 px.
                className="flex w-full items-center gap-3 rounded-lg px-3 py-2 text-[13px] font-medium text-sidebar-muted transition-all after:absolute after:inset-x-0 after:-inset-y-1 hover:bg-sidebar-accent hover:text-sidebar-foreground"
              />
            </div>
          )}
          {/* Nav */}
          <nav className={cn('flex flex-col gap-0.5 px-3 pt-1 pb-3', desktopSidebarCollapsed && 'lg:items-center lg:gap-1 lg:px-0 lg:pt-3')} data-tour="sidebar">
            {/* Which modules this workspace shows is resolved server-side,
                so until the workspace list lands there is no honest answer
                — a placeholder beats both an empty sidebar and a guess. */}
            {workspaceLoading && <NavSkeleton />}
            {!workspaceLoading && finalNavItems.map((item, idx) => {
              if (item.type === 'separator') {
                // The first separator sits right below the search bar
                // — without trimming the top padding it leaves a wide
                // gap that makes the section header feel disconnected
                // from the search trigger.
                const isFirstSep = idx === 0
                return (
                  <div key={`sep-${idx}`} className={cn(
                    isFirstSep ? 'pt-1 pb-1 px-3' : 'pt-3 pb-1 px-3',
                    desktopSidebarCollapsed && 'lg:hidden',
                  )}>
                    <span className="text-[10px] uppercase tracking-[0.12em] font-semibold text-sidebar-muted/50">
                      {t(item.labelKey)}
                    </span>
                  </div>
                )
              }

              const isActive =
                item.path === '/'
                  ? location.pathname === '/'
                  : location.pathname.startsWith(item.path)
              const Icon = item.icon
              const showQuickAdd = item.key === 'transactions' && canWrite
              const link = (
                <Link
                  key={item.key}
                  to={item.path}
                  data-tour={`nav-${item.key}`}
                  onClick={() => setSidebarOpen(false)}
                  title={t(`nav.${item.key}`)}
                  aria-label={t(`nav.${item.key}`)}
                  className={cn(
                    'flex items-center gap-3 text-[13px] font-medium transition-all rounded-lg px-3 py-2',
                    isActive
                      ? 'bg-primary/[0.08] text-primary border-s-[3px] border-primary ps-[9px]'
                      : 'text-sidebar-muted hover:bg-sidebar-accent hover:text-sidebar-foreground',
                    desktopSidebarCollapsed && 'lg:h-10 lg:w-10 lg:justify-center lg:border-s-0 lg:px-0 lg:ps-0',
                  )}
                >
                  <Icon
                    size={17}
                    className={cn(
                      'shrink-0',
                      isActive ? 'text-primary' : 'text-sidebar-muted',
                      desktopSidebarCollapsed && 'lg:h-5 lg:w-5',
                    )}
                  />
                  <span className={cn(desktopSidebarCollapsed && 'lg:hidden')}>{t(`nav.${item.key}`)}</span>
                </Link>
              )
              const overdueBadge = item.key === 'transactions' && overdueFlags > 0 ? (
                <Link
                  to="/transactions?flagged=overdue"
                  onClick={() => setSidebarOpen(false)}
                  title={t('transactions.flagOverdueCount', { count: overdueFlags })}
                  aria-label={t('transactions.flagOverdueCount', { count: overdueFlags })}
                  data-testid="nav-overdue-flags"
                  className={cn(
                    'absolute inline-flex h-5 min-w-5 items-center justify-center gap-0.5 rounded-full bg-rose-500/15 px-1.5 text-[10px] font-semibold text-rose-600 transition-colors hover:bg-rose-500/25 dark:text-rose-400',
                    showQuickAdd ? 'end-9' : 'end-2',
                    desktopSidebarCollapsed && 'lg:end-0.5 lg:top-0.5 lg:h-4 lg:min-w-4 lg:px-1 lg:text-[9px]',
                  )}
                >
                  <Flag size={10} className={cn('fill-current', desktopSidebarCollapsed && 'lg:hidden')} />
                  {overdueFlags > 99 ? '99+' : overdueFlags}
                </Link>
              ) : null
              if (!showQuickAdd && !overdueBadge) return link
              if (!showQuickAdd) {
                return (
                  <div key={item.key} className="relative flex items-center">
                    <div className="min-w-0 flex-1">{link}</div>
                    {overdueBadge}
                  </div>
                )
              }
              return (
                <div key={item.key} className="relative flex items-center">
                  <div className="min-w-0 flex-1">{link}</div>
                  <button
                    type="button"
                    onClick={() => {
                      setSidebarOpen(false)
                      setQuickAddOpen(true)
                    }}
                    title={t('transactions.addManual')}
                    aria-label={t('transactions.addManual')}
                    className={cn(
                      'absolute end-2 flex h-6 w-6 items-center justify-center rounded-md border border-sidebar-border bg-sidebar text-sidebar-muted transition-colors hover:bg-sidebar-accent hover:text-sidebar-foreground',
                      desktopSidebarCollapsed && 'lg:hidden',
                    )}
                  >
                    <Plus size={14} />
                  </button>
                  {overdueBadge}
                </div>
              )
            })}
          </nav>

          {/* Account list in sidebar */}
          {allAccounts.length > 0 && (
            <div className={cn('px-3 pb-2 mt-2', desktopSidebarCollapsed && 'lg:hidden')}>
              <button
                onClick={() => setAccountsExpanded(!accountsExpanded)}
                className="flex items-center justify-between w-full px-3 py-2 hover:text-sidebar-foreground transition-colors"
              >
                <span className="text-[11px] uppercase tracking-[0.12em] font-semibold text-sidebar-muted">
                  {t('accounts.title')}
                </span>
                <div className="flex items-center gap-2">
                  {totalHasFxFallback && (
                    <AlertCircle size={12} aria-hidden="true" className="shrink-0 text-amber-500" />
                  )}
                  <span
                    className={`tabular-nums font-medium text-xs ${totalBalance < 0 ? 'text-rose-400' : 'text-sidebar-muted'}`}
                  >
                    {mask(formatCurrency(totalBalance, userCurrency, locale))}
                  </span>
                  <ChevronRight
                    size={12}
                    className={cn(
                      'text-sidebar-muted transition-transform',
                      accountsExpanded && 'rotate-90',
                    )}
                  />
                </div>
              </button>
              {/* Visible text, not a hover title, so keyboard and touch users can read it. */}
              {totalHasFxFallback && (
                <p className="px-3 pb-1 text-[11px] text-amber-700 dark:text-amber-400">
                  {t('transactions.fxFallbackBanner')}
                </p>
              )}
              {accountsExpanded && (
                <div className="mt-1 space-y-0.5">
                  {sortAccountsByAbsoluteBalance(visibleAccounts, (a) => sidebarAccountBalance(a).amount).slice(0, accountsShowAll ? visibleAccounts.length : 3).map((acc) => {
                    const { amount: balance, isPrimary: balanceIsPrimary } = sidebarAccountBalance(acc)
                    const balanceCurrency = balanceIsPrimary ? userCurrency : acc.currency
                    const typeKey = acc.type.replace(/_([a-z])/g, (_, c: string) => c.toUpperCase()).replace(/^./, c => c.toUpperCase())

                    return (
                      <Link
                        key={acc.id}
                        to={`/accounts/${acc.id}`}
                        onClick={() => setSidebarOpen(false)}
                        className="flex items-center justify-between px-3 py-1.5 rounded-lg text-xs text-sidebar-muted hover:bg-sidebar-accent hover:text-sidebar-foreground transition-all"
                      >
                        <div className="truncate min-w-0">
                          <span className="block truncate font-medium">{getAccountName(acc)}</span>
                          <span className="block text-[10px] text-sidebar-muted/60">
                            {t(`accounts.type${typeKey}`)}
                            {acc.shared_balance_group && ` · ${t('accounts.sharedCreditBalance')}`}
                          </span>
                        </div>
                        <div className="text-end shrink-0 ms-2">
                          <span className={`block tabular-nums font-medium text-xs ${balance < 0 ? 'text-rose-400' : 'text-sidebar-foreground'}`}>
                            {mask(formatCurrency(balance, balanceCurrency, locale))}
                          </span>
                        </div>
                      </Link>
                    )
                  })}
                  {visibleAccounts.length > 3 && (
                    <button
                      onClick={() => setAccountsShowAll(!accountsShowAll)}
                      className="w-full px-3 py-1.5 text-[11px] font-medium text-sidebar-muted/70 hover:text-sidebar-foreground transition-colors text-center"
                    >
                      {accountsShowAll
                        ? t('common.showLess', { defaultValue: 'Show less' })
                        : t('common.showMore', {
                            count: visibleAccounts.length - 3,
                            defaultValue: `+${visibleAccounts.length - 3} more`,
                          })}
                    </button>
                  )}
                </div>
              )}
            </div>
          )}
          </div>

          <div className={cn(desktopSidebarCollapsed && 'lg:hidden')}>
            <QuotaExcessBanner />
            <UpdateAvailableBanner onOpen={() => setUpdateDialogOpen(true)} />
          </div>

          {/* Merged account + workspace menu — one trigger at the
              bottom of the sidebar shows the active workspace as the
              primary identity, the user email + role as the secondary
              line, and combines workspace switching with all the
              account actions that used to live in a separate dropdown. */}
          <div className={cn('px-3 pt-1', desktopSidebarCollapsed && 'lg:px-2')}>
            <WorkspaceSwitcher
              onChangePassword={() => setChangePasswordOpen(true)}
              onTwoFactor={() => setTwoFactorOpen(true)}
              onPasskeys={() => setPasskeysOpen(true)}
              onAccessTokens={() => setAccessTokensOpen(true)}
              localAuthEnabled={localAuthEnabled}
              onBackup={() => setBackupOpen(true)}
              onAccessLog={() => setAccessLogOpen(true)}
              onUsageLimits={() => setUsageLimitsOpen(true)}
              onUpdateAvailable={() => setUpdateDialogOpen(true)}
              agentsEnabled={agentsEnabled}
              collapsed={desktopSidebarCollapsed}
            />
          </div>

          <div className={cn('px-3 pb-3 pt-1', desktopSidebarCollapsed && 'lg:hidden')}>
            <div
              className="text-[11px] leading-4 text-sidebar-muted/70 text-center"
              role="note"
            >
              <span className="sr-only">{versionA11yLabel}</span>
              <span aria-hidden="true" className="block break-all line-clamp-2">
                {t('app.versionLabel', { version: APP_VERSION })}
              </span>
            </div>
          </div>
        </aside>

        {/* Main content */}
        <main inert={mobileMenuOpen} className={cn(
          'flex-1 min-w-0 min-h-dvh overflow-x-clip transition-[margin] duration-300 ease-in-out motion-reduce:transition-none',
          desktopSidebarCollapsed ? 'lg:ms-16' : 'lg:ms-60',
        )}>
          {/* The top bar: what the numbers below cover, and what is at hand
              from any page. Phones have the buttons in their own header, which
              is the one that sticks there. */}
          <div data-top-bar className="z-30 border-b border-border/60 bg-background/80 backdrop-blur supports-[backdrop-filter]:bg-background/65 lg:sticky lg:top-0">
            <div className="mx-auto flex h-12 max-w-7xl items-center justify-between gap-3 px-4 lg:h-16 lg:px-6">
              <CollectionSelector />
              <div className="flex shrink-0 items-center gap-2 max-lg:hidden">
                {chatAvailable && (
                  <AgentButton
                    variant="pill"
                    runs={activeRuns}
                    unread={unreadAnswers}
                    onOpen={() => setChatOpen(true)}
                    onOpenRun={openRun}
                    onOpenUnread={openUnread}
                    title={t('agents.globalChat.title')}
                    className={cn(
                      'inline-flex h-9 items-center gap-2 rounded-full border px-3 text-[13px] transition-colors hover:bg-muted/50 hover:text-foreground',
                      activeRuns.length > 0
                        ? 'border-primary/40 bg-primary/5 text-foreground'
                        : 'border-border/60 text-muted-foreground',
                    )}
                  />
                )}
                {isDesktop && (
                  <NotificationBell className="inline-flex h-9 w-9 items-center justify-center rounded-full border border-border/60 text-muted-foreground transition-colors hover:bg-muted/50 hover:text-foreground data-[state=open]:bg-muted data-[state=open]:text-foreground" />
                )}
              </div>
            </div>
          </div>
          <div className="px-4 py-5 sm:p-6 max-w-7xl mx-auto">
            <AccountClosingNotice />
            <WorkspaceSuspendedNotice />
            {/* A page whose code is still loading waits here, so the shell
                mounts and starts its own requests instead of hiding behind
                the app-wide fallback until the page arrives. */}
            <Suspense fallback={<PageLoading />}>
              <Outlet />
            </Suspense>
          </div>
        </main>
      </div>

      {showTour && <OnboardingTour onComplete={handleTourComplete} />}
      {localAuthEnabled && (
        <ChangePasswordDialog
          open={changePasswordOpen}
          onClose={() => setChangePasswordOpen(false)}
        />
      )}
      <TwoFactorSetup
        open={twoFactorOpen}
        onClose={() => setTwoFactorOpen(false)}
        localAuthEnabled={localAuthEnabled}
      />
      <PasskeyManagementDialog
        open={passkeysOpen}
        onClose={() => setPasskeysOpen(false)}
        localAuthEnabled={localAuthEnabled}
      />
      <AccessTokensDialog
        open={accessTokensOpen}
        onClose={() => setAccessTokensOpen(false)}
      />
      <BackupDialog open={backupOpen} onClose={() => setBackupOpen(false)} />
      <AccessLogDialog open={accessLogOpen} onClose={() => setAccessLogOpen(false)} />
      <UsageLimitsDialog open={usageLimitsOpen} onClose={() => setUsageLimitsOpen(false)} />
      {/* A change of address an administrator asked for, waiting for this
          person's decision (#556). */}
      <EmailChangeDialog />
      {quickAddOpen && (
        <Suspense fallback={null}>
          <QuickAddTransaction open={quickAddOpen} onClose={() => setQuickAddOpen(false)} />
        </Suspense>
      )}
      <CommandPalette open={paletteOpen} onOpenChange={setPaletteOpen} returnFocusRef={paletteReturnFocus} />
      {/* Slide-over global chat — opened from the sidebar pill or via
          ⌘J. The previous floating bottom-right button was removed
          since the entry point now lives in the sidebar next to ⌘K. */}
      {chatAvailable && (
        <GlobalChatPanel
          instant={chatInstant}
          open={chatOpen}
          onOpenChange={(next) => {
            setChatOpen(next)
            if (!next) setChatInstant(false)
          }}
          initialMessage={chatMessage}
          onInitialMessageSent={() => setChatMessage(null)}
          focus={chatFocus}
          returnFocusRef={chatReturnFocus}
        />
      )}
      <UpdateAvailableDialog
        open={updateDialogOpen}
        onClose={() => setUpdateDialogOpen(false)}
      />
    </div>
    </LibraryProvider>
    </AssistantContext.Provider>
    </>
  )
}

function UserMenu({
  userInitial,
  logout,
  onChangePassword,
  onTwoFactor,
  onPasskeys,
  onAccessTokens,
  localAuthEnabled,
  onBackup,
  onAccessLog,
  onUsageLimits,
  dark,
  isAdmin,
  agentsEnabled,
}: {
  userInitial: string
  logout: () => void
  onChangePassword: () => void
  onTwoFactor: () => void
  onPasskeys: () => void
  onAccessTokens: () => void
  localAuthEnabled: boolean
  onBackup: () => void
  onAccessLog: () => void
  onUsageLimits: () => void
  dark?: boolean
  isAdmin?: boolean
  agentsEnabled?: boolean
}) {
  const { user } = useAuth()
  const { t, i18n } = useTranslation()
  const nav = useNavigate()
  const { openLibrary } = useLibrary()
  const { pluginsEnabled, managedInstance } = useFeatureFlags()
  const assistant = useAssistant()
  const currentLang = resolveSupportedLang(i18n.resolvedLanguage ?? i18n.language)
  const chooseLanguage = useChooseLanguage()
  const { data: quotas } = useMyQuotas()
  const hasUsageLimits = (quotas?.counters.length ?? 0) > 0
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button variant="ghost" className="relative size-11 rounded-full p-0" aria-label={t('common.userMenu')}>
          <Avatar className="h-8 w-8">
            <AvatarFallback
              className={
                dark
                  ? 'bg-primary/20 text-primary text-xs font-semibold'
                  : 'bg-primary/10 text-primary text-xs font-semibold'
              }
            >
              {userInitial}
            </AvatarFallback>
          </Avatar>
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end">
        {isAdmin && (
          <>
            <DropdownMenuItem
              onClick={() => nav('/admin')}
              className="flex items-center gap-2"
            >
              <Shield size={14} />
              {t('nav.groupAdmin')}
            </DropdownMenuItem>
            <DropdownMenuSeparator />
          </>
        )}
        <AccountSecurityItems
          managed={managedInstance}
          localAuthEnabled={localAuthEnabled}
          twoFactorEnabled={!!user?.is_2fa_enabled}
          onChangePassword={onChangePassword}
          onTwoFactor={onTwoFactor}
          onPasskeys={onPasskeys}
          onAccessTokens={onAccessTokens}
          onBackup={onBackup}
          onAccessLog={onAccessLog}
        />
        {hasUsageLimits && (
          <DropdownMenuItem
            onClick={onUsageLimits}
            className="flex items-center gap-2"
          >
            <Gauge size={14} />
            {t('quota.menu')}
          </DropdownMenuItem>
        )}
        {agentsEnabled && (!managedInstance || assistant.available) && (
          <DropdownMenuItem
            // On a managed instance the entry is the workspace's assistant (ADR 0064).
            onClick={() => (managedInstance ? assistant.open() : nav('/agents'))}
            className="flex items-center gap-2"
          >
            <Sparkles size={14} />
            {managedInstance ? t('nav.assistant') : t('nav.aiAgents')}
          </DropdownMenuItem>
        )}
        {pluginsEnabled && (
          <DropdownMenuItem
            onClick={() => nav('/plugins')}
            className="flex items-center gap-2"
          >
            <Puzzle size={14} />
            {t('plugins.title')}
          </DropdownMenuItem>
        )}
        <DropdownMenuItem
          onClick={() => openLibrary('themes')}
          className="flex items-center gap-2"
        >
          <Palette size={14} />
          {t('library.appearance')}
        </DropdownMenuItem>
        <DropdownMenuSub>
          <DropdownMenuSubTrigger className="flex items-center gap-2">
            <Languages size={14} />
            <span className="flex-1">{t('setup.language')}</span>
            <span className="text-[10px] font-semibold uppercase tracking-wide text-muted-foreground">
              {currentLang.split('-')[0]}
            </span>
          </DropdownMenuSubTrigger>
          <DropdownMenuPortal>
            <DropdownMenuSubContent className="w-40">
              <DropdownMenuLabel className="px-2 py-1 text-[10.5px] font-semibold uppercase tracking-[0.08em] text-muted-foreground/70">
                {t('setup.language')}
              </DropdownMenuLabel>
              <DropdownMenuItem
                onClick={() => void chooseLanguage('ru')}
                className="flex items-center gap-2"
              >
                <span className="flex-1">Русский</span>
                {currentLang === 'ru' && (
                  <Check size={13} className="text-primary" />
                )}
              </DropdownMenuItem>
              <DropdownMenuItem
                onClick={() => void chooseLanguage('de')}
                className="flex items-center gap-2"
              >
                <span className="flex-1">Deutsch</span>
                {currentLang === 'de' && (
                  <Check size={13} className="text-primary" />
                )}
              </DropdownMenuItem>
              <DropdownMenuItem
                onClick={() => void chooseLanguage('uk')}
                className="flex items-center gap-2"
              >
                <span className="flex-1">Українська</span>
                {currentLang === 'uk' && (
                  <Check size={13} className="text-primary" />
                )}
              </DropdownMenuItem>
              <DropdownMenuItem
                onClick={() => void chooseLanguage('pt-BR')}
                className="flex items-center gap-2"
              >
                <span className="flex-1">Português (BR)</span>
                {currentLang === 'pt-BR' && (
                  <Check size={13} className="text-primary" />
                )}
              </DropdownMenuItem>
              <DropdownMenuItem
                onClick={() => void chooseLanguage('pt-PT')}
                className="flex items-center gap-2"
              >
                <span className="flex-1">Português (PT)</span>
                {currentLang === 'pt-PT' && (
                  <Check size={13} className="text-primary" />
                )}
              </DropdownMenuItem>
              <DropdownMenuItem
                onClick={() => void chooseLanguage('en')}
                className="flex items-center gap-2"
              >
                <span className="flex-1">English</span>
                {currentLang === 'en' && (
                  <Check size={13} className="text-primary" />
                )}
              </DropdownMenuItem>
              <DropdownMenuItem
                onClick={() => void chooseLanguage('es')}
                className="flex items-center gap-2"
              >
                <span className="flex-1">Español</span>
                {currentLang === 'es' && (
                  <Check size={13} className="text-primary" />
                )}
              </DropdownMenuItem>
              <DropdownMenuItem
                onClick={() => void chooseLanguage('hi')}
                className="flex items-center gap-2"
              >
                <span className="flex-1">हिन्दी</span>
                {currentLang === 'hi' && (
                  <Check size={13} className="text-primary" />
                )}
              </DropdownMenuItem>
              <DropdownMenuItem
                onClick={() => void chooseLanguage('pl')}
                className="flex items-center gap-2"
              >
                <span className="flex-1">Polski</span>
                {currentLang === 'pl' && (
                  <Check size={13} className="text-primary" />
                )}
              </DropdownMenuItem>
              <DropdownMenuItem
                onClick={() => void chooseLanguage('it')}
                className="flex items-center gap-2"
              >
                <span className="flex-1">Italiano</span>
                {currentLang === 'it' && (
                  <Check size={13} className="text-primary" />
                )}
              </DropdownMenuItem>
              <DropdownMenuItem
                onClick={() => void chooseLanguage('fr')}
                className="flex items-center gap-2"
              >
                <span className="flex-1">Français</span>
                {currentLang === 'fr' && (
                  <Check size={13} className="text-primary" />
                )}
              </DropdownMenuItem>
              <DropdownMenuItem
                onClick={() => void chooseLanguage('nl')}
                className="flex items-center gap-2"
              >
                <span className="flex-1">Nederlands</span>
                {currentLang === 'nl' && (
                  <Check size={13} className="text-primary" />
                )}
              </DropdownMenuItem>
              <DropdownMenuItem
                onClick={() => void chooseLanguage('cs')}
                className="flex items-center gap-2"
              >
                <span className="flex-1">Čeština</span>
                {currentLang === 'cs' && (
                  <Check size={13} className="text-primary" />
                )}
              </DropdownMenuItem>
              <DropdownMenuItem
                onClick={() => void chooseLanguage('sk')}
                className="flex items-center gap-2"
              >
                <span className="flex-1">Slovenčina</span>
                {currentLang === 'sk' && (
                  <Check size={13} className="text-primary" />
                )}
              </DropdownMenuItem>
              <DropdownMenuItem
                onClick={() => void chooseLanguage('hu')}
                className="flex items-center gap-2"
              >
                <span className="flex-1">Magyar</span>
                {currentLang === 'hu' && (
                  <Check size={13} className="text-primary" />
                )}
              </DropdownMenuItem>
              <DropdownMenuItem
                onClick={() => void chooseLanguage('el')}
                className="flex items-center gap-2"
              >
                <span className="flex-1">Ελληνικά</span>
                {currentLang === 'el' && (
                  <Check size={13} className="text-primary" />
                )}
              </DropdownMenuItem>
              <DropdownMenuItem
                onClick={() => void chooseLanguage('ja')}
                className="flex items-center gap-2"
              >
                <span className="flex-1">日本語</span>
                {currentLang === 'ja' && (
                  <Check size={13} className="text-primary" />
                )}
              </DropdownMenuItem>
              <DropdownMenuItem
                onClick={() => void chooseLanguage('he')}
                className="flex items-center gap-2"
              >
                <span className="flex-1">עברית</span>
                {currentLang === 'he' && (
                  <Check size={13} className="text-primary" />
                )}
              </DropdownMenuItem>
              <DropdownMenuItem
                onClick={() => void chooseLanguage('zh-CN')}
                className="flex items-center gap-2"
              >
                <span className="flex-1">简体中文</span>
                {currentLang === 'zh-CN' && (
                  <Check size={13} className="text-primary" />
                )}
              </DropdownMenuItem>
              <DropdownMenuItem
                onClick={() => void chooseLanguage('zh-HK')}
                className="flex items-center gap-2"
              >
                <span className="flex-1">繁體中文 (香港)</span>
                {currentLang === 'zh-HK' && (
                  <Check size={13} className="text-primary" />
                )}
              </DropdownMenuItem>
            </DropdownMenuSubContent>
          </DropdownMenuPortal>
        </DropdownMenuSub>
        <DropdownMenuSeparator />
        <DropdownMenuItem
          onClick={logout}
          className="text-rose-600 focus:text-rose-600"
        >
          {t('auth.logout')}
        </DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  )
}
