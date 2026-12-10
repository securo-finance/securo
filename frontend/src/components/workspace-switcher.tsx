import { useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { useFeatureFlags } from '@/hooks/use-feature-flags'
import { useTranslation } from 'react-i18next'
import { useMutation } from '@tanstack/react-query'
import { toast } from 'sonner'
import { useAuth } from '@/contexts/auth-context'
import { useWorkspace } from '@/contexts/workspace-context'
import { useAssistant } from '@/contexts/assistant-context'
import { workspaces as workspacesApi } from '@/lib/api'
import { useQuotaNotice } from '@/hooks/use-quota'
import { fullCounter, noWorkspaceAllowed } from '@/lib/quota'
import { resolveSupportedLang } from '@/lib/i18n'
import { useChooseLanguage } from '@/hooks/use-choose-language'
import { cn } from '@/lib/utils'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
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
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import {
  BookOpen,
  Check,
  ChevronsUpDown,
  Download,
  Gauge,
  Languages,
  LogOut,
  Plus,
  Settings,
  Shield,
  Sparkles,
  Palette,
  Puzzle,
} from 'lucide-react'
import { CategoryIcon } from '@/components/category-icon'
import { AccountSecurityItems } from '@/components/account-security-items'
import { useLibrary } from '@/contexts/library-context'
import {
  WORKSPACE_KINDS,
  WORKSPACE_KIND_ICON,
  WORKSPACE_KIND_LABEL_KEY,
} from '@/lib/workspace-kinds'
import type { Workspace, WorkspaceKind } from '@/types'

const ROLE_LABEL_KEY: Record<string, string> = {
  owner: 'workspace.roleOwner',
  editor: 'workspace.roleEditor',
  viewer: 'workspace.roleViewer',
  manager: 'workspace.roleManager',
}

// Fallback when a workspace hasn't set its own color yet.
const DEFAULT_COLOR = '#6366F1'

// The help documentation, opened only when the user asks for it.
export const DOCS_URL = 'https://docs.usesecuro.com'

function workspaceIcon(w: Workspace): string {
  return w.icon || WORKSPACE_KIND_ICON[w.kind as WorkspaceKind] || 'briefcase'
}
function workspaceColor(w: Workspace): string {
  return w.color || DEFAULT_COLOR
}

interface AccountMenuProps {
  /** Open the change-password dialog. */
  onChangePassword: () => void
  /** Open the 2FA setup dialog. */
  onTwoFactor: () => void
  /** Open the passkey management dialog. */
  onPasskeys: () => void
  /** Open the access token dialog. */
  onAccessTokens: () => void
  /** Trigger a backup download. */
  onBackup: () => void
  /** Open the access log of the account and of the workspaces it owns. */
  onAccessLog: () => void
  /** Open the account's usage limits; the item shows only when it has some. */
  onUsageLimits: () => void
  /** Open the "Update available" dialog. */
  onUpdateAvailable: () => void
  /** True when the AGENTS_ENABLED env flag is on. */
  agentsEnabled: boolean
  /** True when local password/passkey auth is enabled. */
  localAuthEnabled: boolean
  /** Compact the trigger to its workspace icon on desktop. */
  collapsed?: boolean
}

/**
 * Unified account menu: workspace identity on the trigger, all
 * workspace + account actions in one dropdown. Replaces the previous
 * standalone workspace switcher + separate user dropdown.
 *
 * Dialogs (change password, 2FA, update available) stay owned by the
 * parent layout — they're shared with other surfaces and the menu
 * only needs to trigger them.
 */
export function WorkspaceSwitcher({
  onChangePassword,
  onTwoFactor,
  onPasskeys,
  onAccessTokens,
  onBackup,
  onAccessLog,
  onUsageLimits,
  onUpdateAvailable,
  agentsEnabled,
  localAuthEnabled,
  collapsed = false,
}: AccountMenuProps) {
  const { t, i18n } = useTranslation()
  const { openLibrary } = useLibrary()
  const navigate = useNavigate()
  const { pluginsEnabled, managedInstance } = useFeatureFlags()
  const assistant = useAssistant()
  const { current, workspaces, switchWorkspace, refresh } = useWorkspace()
  const { user, logout } = useAuth()
  const [createOpen, setCreateOpen] = useState(false)
  const [newName, setNewName] = useState('')
  const [newKind, setNewKind] = useState<WorkspaceKind>('personal')

  const currentLang = resolveSupportedLang(i18n.resolvedLanguage ?? i18n.language)
  const chooseLanguage = useChooseLanguage()
  const quotaNotice = useQuotaNotice()
  // The chosen kind is already at its limit: say so before the attempt.
  const kindFull = fullCounter(quotaNotice.quotas, `max_${newKind}_workspaces`)
  const hasUsageLimits = (quotaNotice.quotas?.counters.length ?? 0) > 0
  // A guest with no room for a workspace of their own is not offered one.
  const cannotCreate = noWorkspaceAllowed(quotaNotice.quotas)

  const createMutation = useMutation({
    mutationFn: () =>
      workspacesApi.create({
        name: newName.trim(),
        kind: newKind,
        self_membership: true,
        locale: currentLang,
      }),
    onSuccess: async (ws) => {
      toast.success(t('workspace.createSuccess', 'Workspace created'))
      await refresh()
      await switchWorkspace(ws.id)
      setCreateOpen(false)
      setNewName('')
      setNewKind('personal')
      navigate('/workspace/settings')
    },
    onError: (e: unknown) => {
      if (quotaNotice.handle(e)) return
      const detail =
        (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail ||
        (e instanceof Error ? e.message : 'Failed to create workspace')
      toast.error(detail)
    },
  })

  if (!current || !user) return null

  const hasMultipleWorkspaces = workspaces.length > 1
  const roleLabel = current.role && ROLE_LABEL_KEY[current.role]
    ? t(ROLE_LABEL_KEY[current.role])
    : null

  return (
    <>
      <DropdownMenu>
        <DropdownMenuTrigger asChild>
          <button
            className={cn(
              'flex items-center gap-3 w-full rounded-lg px-3 py-2.5 text-sm hover:bg-sidebar-accent transition-colors text-start',
              collapsed && 'lg:justify-center lg:px-2',
            )}
            aria-label={current.name}
            title={current.name}
          >
            <CategoryIcon
              icon={workspaceIcon(current)}
              color={workspaceColor(current)}
              size="sm"
              className="shrink-0"
            />
            <div className={cn('flex-1 min-w-0', collapsed && 'lg:hidden')}>
              <p className="text-xs font-semibold truncate">{current.name}</p>
              <p className="text-[10px] text-sidebar-muted/70 truncate">
                {user.email}
                {roleLabel && (
                  <span className="ms-1 uppercase tracking-wide">· {roleLabel}</span>
                )}
              </p>
            </div>
            <ChevronsUpDown size={13} className={cn('text-sidebar-muted/60 shrink-0', collapsed && 'lg:hidden')} />
          </button>
        </DropdownMenuTrigger>
        <DropdownMenuContent align="start" className="w-64" side="top">
          {/* Workspaces — only show the switcher list when there's more than one. */}
          {hasMultipleWorkspaces && (
            <>
              <DropdownMenuLabel className="px-2 py-1 text-[10.5px] font-semibold uppercase tracking-[0.08em] text-muted-foreground/70">
                {t('workspace.switcherTitle', 'Switch workspace')}
              </DropdownMenuLabel>
              {workspaces.map((w) => {
                const isActive = w.id === current.id
                return (
                  <DropdownMenuItem
                    key={w.id}
                    onClick={() => void switchWorkspace(w.id)}
                    className="flex items-center gap-2"
                  >
                    <CategoryIcon
                      icon={workspaceIcon(w)}
                      color={workspaceColor(w)}
                      size="sm"
                      className="shrink-0"
                    />
                    <span className="flex-1 truncate">{w.name}</span>
                    <span className="text-[10px] uppercase tracking-wide text-muted-foreground">
                      {w.role && ROLE_LABEL_KEY[w.role] && t(ROLE_LABEL_KEY[w.role])}
                    </span>
                    {isActive && <Check size={12} className="text-primary ms-1" />}
                  </DropdownMenuItem>
                )
              })}
              <DropdownMenuSeparator />
            </>
          )}

          {/* Workspace actions */}
          <DropdownMenuItem
            onClick={() => navigate('/workspace/settings')}
            className="flex items-center gap-2"
          >
            <Settings size={14} />
            <span className="flex-1">{t('workspace.settingsMenu', 'Workspace settings')}</span>
          </DropdownMenuItem>
          {/* An account being closed can't create workspaces (ADR 0059). */}
          {!cannotCreate && !user.closing_on && (
            <DropdownMenuItem
              onClick={() => setCreateOpen(true)}
              className="flex items-center gap-2"
            >
              <Plus size={14} />
              <span className="flex-1">{t('workspace.create', 'New workspace')}</span>
            </DropdownMenuItem>
          )}

          <DropdownMenuSeparator />

          {/* Admin */}
          {user.is_superuser && (
            <DropdownMenuItem
              onClick={() => navigate('/admin')}
              className="flex items-center gap-2"
            >
              <Shield size={14} />
              {t('nav.groupAdmin')}
            </DropdownMenuItem>
          )}

          {/* Account actions */}
          <AccountSecurityItems
            managed={managedInstance}
            localAuthEnabled={localAuthEnabled}
            twoFactorEnabled={user.is_2fa_enabled}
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
              onClick={() => (managedInstance ? assistant.open() : navigate('/agents'))}
              className="flex items-center gap-2"
            >
              <Sparkles size={14} />
              {managedInstance ? t('nav.assistant') : t('nav.aiAgents')}
            </DropdownMenuItem>
          )}

          {pluginsEnabled && (
            <DropdownMenuItem
              onClick={() => navigate('/plugins')}
              className="flex items-center gap-2"
            >
              <Puzzle size={14} />
              {t('plugins.title')}
            </DropdownMenuItem>
          )}

          {/* Updates and the server docs are the self-hoster's business. */}
          {!managedInstance && (
            <>
              <DropdownMenuItem
                onClick={onUpdateAvailable}
                className="flex items-center gap-2"
              >
                <Download size={14} />
                {t('update.menuItem')}
              </DropdownMenuItem>
              <DropdownMenuItem
                onClick={() => window.open(DOCS_URL, '_blank', 'noopener,noreferrer')}
                className="flex items-center gap-2"
              >
                <BookOpen size={14} />
                {t('nav.documentation')}
              </DropdownMenuItem>
            </>
          )}

          <DropdownMenuItem
            onClick={() => openLibrary('themes')}
            className="flex items-center gap-2"
          >
            <Palette size={14} />
            {t('library.appearance')}
          </DropdownMenuItem>

          {/* Language sub-menu */}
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
                  {currentLang === 'ru' && <Check size={13} className="text-primary" />}
                </DropdownMenuItem>
                <DropdownMenuItem
                  onClick={() => void chooseLanguage('de')}
                  className="flex items-center gap-2"
                >
                  <span className="flex-1">Deutsch</span>
                  {currentLang === 'de' && <Check size={13} className="text-primary" />}
                </DropdownMenuItem>
                <DropdownMenuItem
                  onClick={() => void chooseLanguage('uk')}
                  className="flex items-center gap-2"
                >
                  <span className="flex-1">Українська</span>
                  {currentLang === 'uk' && <Check size={13} className="text-primary" />}
                </DropdownMenuItem>
                <DropdownMenuItem
                  onClick={() => void chooseLanguage('pt-BR')}
                  className="flex items-center gap-2"
                >
                  <span className="flex-1">Português (BR)</span>
                  {currentLang === 'pt-BR' && <Check size={13} className="text-primary" />}
                </DropdownMenuItem>
                <DropdownMenuItem
                  onClick={() => void chooseLanguage('pt-PT')}
                  className="flex items-center gap-2"
                >
                  <span className="flex-1">Português (PT)</span>
                  {currentLang === 'pt-PT' && <Check size={13} className="text-primary" />}
                </DropdownMenuItem>
                <DropdownMenuItem
                  onClick={() => void chooseLanguage('en')}
                  className="flex items-center gap-2"
                >
                  <span className="flex-1">English</span>
                  {currentLang === 'en' && <Check size={13} className="text-primary" />}
                </DropdownMenuItem>
                <DropdownMenuItem
                  onClick={() => void chooseLanguage('es')}
                  className="flex items-center gap-2"
                >
                  <span className="flex-1">Español</span>
                  {currentLang === 'es' && <Check size={13} className="text-primary" />}
                </DropdownMenuItem>
                <DropdownMenuItem
                  onClick={() => void chooseLanguage('hi')}
                  className="flex items-center gap-2"
                >
                  <span className="flex-1">हिन्दी</span>
                  {currentLang === 'hi' && <Check size={13} className="text-primary" />}
                </DropdownMenuItem>
                <DropdownMenuItem
                  onClick={() => void chooseLanguage('pl')}
                  className="flex items-center gap-2"
                >
                  <span className="flex-1">Polski</span>
                  {currentLang === 'pl' && <Check size={13} className="text-primary" />}
                </DropdownMenuItem>
                <DropdownMenuItem
                  onClick={() => void chooseLanguage('it')}
                  className="flex items-center gap-2"
                >
                  <span className="flex-1">Italiano</span>
                  {currentLang === 'it' && <Check size={13} className="text-primary" />}
                </DropdownMenuItem>
                <DropdownMenuItem
                  onClick={() => void chooseLanguage('fr')}
                  className="flex items-center gap-2"
                >
                  <span className="flex-1">Français</span>
                  {currentLang === 'fr' && <Check size={13} className="text-primary" />}
                </DropdownMenuItem>
                <DropdownMenuItem
                  onClick={() => void chooseLanguage('nl')}
                  className="flex items-center gap-2"
                >
                  <span className="flex-1">Nederlands</span>
                  {currentLang === 'nl' && <Check size={13} className="text-primary" />}
                </DropdownMenuItem>
                <DropdownMenuItem
                  onClick={() => void chooseLanguage('cs')}
                  className="flex items-center gap-2"
                >
                  <span className="flex-1">Čeština</span>
                  {currentLang === 'cs' && <Check size={13} className="text-primary" />}
                </DropdownMenuItem>
                <DropdownMenuItem
                  onClick={() => void chooseLanguage('sk')}
                  className="flex items-center gap-2"
                >
                  <span className="flex-1">Slovenčina</span>
                  {currentLang === 'sk' && <Check size={13} className="text-primary" />}
                </DropdownMenuItem>
                <DropdownMenuItem
                  onClick={() => void chooseLanguage('hu')}
                  className="flex items-center gap-2"
                >
                  <span className="flex-1">Magyar</span>
                  {currentLang === 'hu' && <Check size={13} className="text-primary" />}
                </DropdownMenuItem>
                <DropdownMenuItem
                  onClick={() => void chooseLanguage('el')}
                  className="flex items-center gap-2"
                >
                  <span className="flex-1">Ελληνικά</span>
                  {currentLang === 'el' && <Check size={13} className="text-primary" />}
                </DropdownMenuItem>
                <DropdownMenuItem
                  onClick={() => void chooseLanguage('ja')}
                  className="flex items-center gap-2"
                >
                  <span className="flex-1">日本語</span>
                  {currentLang === 'ja' && <Check size={13} className="text-primary" />}
                </DropdownMenuItem>
                <DropdownMenuItem
                  onClick={() => void chooseLanguage('he')}
                  className="flex items-center gap-2"
                >
                  <span className="flex-1">עברית</span>
                  {currentLang === 'he' && <Check size={13} className="text-primary" />}
                </DropdownMenuItem>
                <DropdownMenuItem
                  onClick={() => void chooseLanguage('zh-CN')}
                  className="flex items-center gap-2"
                >
                  <span className="flex-1">简体中文</span>
                  {currentLang === 'zh-CN' && <Check size={13} className="text-primary" />}
                </DropdownMenuItem>
                <DropdownMenuItem
                  onClick={() => void chooseLanguage('zh-HK')}
                  className="flex items-center gap-2"
                >
                  <span className="flex-1">繁體中文 (香港)</span>
                  {currentLang === 'zh-HK' && <Check size={13} className="text-primary" />}
                </DropdownMenuItem>
              </DropdownMenuSubContent>
            </DropdownMenuPortal>
          </DropdownMenuSub>

          <DropdownMenuSeparator />

          <DropdownMenuItem
            onClick={logout}
            className="flex items-center gap-2 text-rose-600 focus:text-rose-600"
          >
            <LogOut size={14} />
            {t('auth.logout')}
          </DropdownMenuItem>
        </DropdownMenuContent>
      </DropdownMenu>

      {/* New workspace dialog */}
      <Dialog open={createOpen} onOpenChange={setCreateOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t('workspace.createTitle', 'New workspace')}</DialogTitle>
            <DialogDescription>
              {t(
                'workspace.createDescription',
                'A workspace holds its own accounts, categories, budgets, and goals. You can invite people into it from the workspace settings page.',
              )}
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-4">
            <div className="space-y-1.5">
              <Label htmlFor="ws-create-name" className="text-[13px]">
                {t('common.name', 'Name')}
              </Label>
              <Input
                id="ws-create-name"
                value={newName}
                onChange={(e) => setNewName(e.target.value)}
                placeholder={t('workspace.createPlaceholder', 'e.g. Side project, Family')}
                className="h-10 rounded-lg"
                autoFocus
                maxLength={100}
              />
            </div>
            <div className="space-y-1.5">
              <Label className="text-[13px]">{t('workspace.kind', 'Type')}</Label>
              <div className="grid grid-cols-2 gap-2">
                {WORKSPACE_KINDS.map((kind) => {
                  const isSelected = kind === newKind
                  return (
                    <button
                      key={kind}
                      type="button"
                      onClick={() => setNewKind(kind)}
                      aria-pressed={isSelected}
                      className={`flex items-center gap-2.5 rounded-lg border p-3 text-start transition-colors ${
                        isSelected
                          ? 'border-primary bg-primary/5'
                          : 'border-input hover:bg-muted/40'
                      }`}
                    >
                      <CategoryIcon
                        icon={WORKSPACE_KIND_ICON[kind]}
                        color={isSelected ? DEFAULT_COLOR : '#94A3B8'}
                        size="sm"
                        className="shrink-0"
                      />
                      <span className="text-[13px] font-medium leading-tight">
                        {t(WORKSPACE_KIND_LABEL_KEY[kind])}
                      </span>
                    </button>
                  )
                })}
              </div>
              <p className="text-[11px] text-muted-foreground leading-relaxed">
                {t(
                  'workspace.kindHint',
                  "Pick what this workspace tracks. This can't be changed later.",
                )}
              </p>
            </div>
            {kindFull && (
              <p role="alert" className="rounded-lg border border-destructive/30 bg-destructive/5 p-3 text-[13px] text-destructive">
                {quotaNotice.message(kindFull)}
                {quotaNotice.infoUrl && (
                  <>
                    {' '}
                    <a href={quotaNotice.infoUrl} target="_blank" rel="noopener noreferrer" className="underline underline-offset-2">
                      {t('quota.learnMore')}
                    </a>
                  </>
                )}
              </p>
            )}
          </div>
          <DialogFooter className="mt-2">
            <Button
              variant="outline"
              onClick={() => setCreateOpen(false)}
              className="rounded-lg"
            >
              {t('common.cancel')}
            </Button>
            <Button
              onClick={() => createMutation.mutate()}
              disabled={createMutation.isPending || !newName.trim() || !!kindFull}
              className="rounded-lg"
            >
              {createMutation.isPending ? t('common.loading') : t('common.create', 'Create')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  )
}
