import { useMemo, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { useTranslation } from 'react-i18next'
import { useDateLocale } from '@/hooks/use-display-locale'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'
import { auth as authApi, currencies as currenciesApi, fiscal as fiscalApi, workspaces as workspacesApi } from '@/lib/api'
import { useTimezones } from '@/hooks/use-timezone'
import { TimezoneSelect } from '@/components/timezone-select'
import { FinancialMonthSettings } from '@/components/financial-month-settings'
import {
  DEFAULT_FORM,
  formFromWorkspace,
  payloadFromForm,
  type FinancialMonthForm,
} from '@/lib/financial-month-form'
import { todayInTimezone } from '@/lib/date-utils'
import { useAuth } from '@/contexts/auth-context'
import { useWorkspace } from '@/contexts/workspace-context'
import { MY_QUOTAS_KEY, useQuotaNotice } from '@/hooks/use-quota'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Avatar, AvatarFallback } from '@/components/ui/avatar'
import { Badge } from '@/components/ui/badge'
import { Skeleton } from '@/components/ui/skeleton'
import { IconPicker } from '@/components/icon-picker'
import { PluginsSection } from '@/components/plugins-section'
import { DocumentAiSettingsSection } from '@/components/document-ai-settings-section'
import { VoiceInputSettingsSection } from '@/components/voice-input-settings-section'
import { useFeatureFlags } from '@/hooks/use-feature-flags'
import { CategoryIcon } from '@/components/category-icon'
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from '@/components/ui/popover'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { AlertTriangle, Archive, Copy, Mail, Plus, Save, Trash2, Users, X } from 'lucide-react'
import { WORKSPACE_KIND_LABEL_KEY } from '@/lib/workspace-kinds'
import { AccountantExportSection } from '@/components/accountant-export'
import { SUPPORTED_LANGS } from '@/lib/i18n'
import { countryFlag } from '@/lib/country-flag'
import { countryName } from '@/lib/country-name'
import type { WorkspaceInvitation, WorkspaceKind, WorkspaceMember, WorkspaceRole } from '@/types'

function labelForRole(role: WorkspaceRole, t: (key: string) => string): string {
  return {
    owner: t('workspace.roleOwner'),
    editor: t('workspace.roleEditor'),
    viewer: t('workspace.roleViewer'),
    manager: t('workspace.roleManager'),
  }[role]
}

function hintForRole(role: WorkspaceRole, t: (key: string) => string): string {
  return {
    owner: t('workspace.roleOwnerHint'),
    editor: t('workspace.roleEditorHint'),
    viewer: t('workspace.roleViewerHint'),
    manager: t('workspace.roleManagerHint'),
  }[role]
}

function formatDate(iso: string, locale: string): string {
  try {
    return new Date(iso).toLocaleDateString(locale, {
      day: '2-digit',
      month: 'short',
      year: 'numeric',
    })
  } catch {
    return iso.slice(0, 10)
  }
}

const DEFAULT_WORKSPACE_COLOR = '#6366F1'
const DEFAULT_WORKSPACE_ICON = 'briefcase'

export default function WorkspaceSettingsPage() {
  const { t, i18n } = useTranslation()
  const navigate = useNavigate()
  const localeForFormat = useDateLocale()
  const { current, canManage, canWrite, workspaces: allWorkspaces, refresh, switchWorkspace } = useWorkspace()
  // Editing the details and inviting are refused while the workspace can't be
  // written (suspended, or an account being closed). Role changes are refused
  // only on a suspended workspace: a closing account keeps them, and member
  // removal and archiving stay open in both, as the server allows them.
  const canEdit = canManage && canWrite
  const canChangeRoles = canManage && current?.status !== 'suspended'
  const { pluginsEnabled, documentAiEnabled, voiceInputEnabled } = useFeatureFlags()
  const { user: currentUser, updateUser } = useAuth()
  const queryClient = useQueryClient()

  const [editName, setEditName] = useState('')
  const [editCurrency, setEditCurrency] = useState('')
  const [editLocale, setEditLocale] = useState('')
  const [editJurisdiction, setEditJurisdiction] = useState('')
  const [editTimezone, setEditTimezone] = useState('')
  const [editFinancialMonth, setEditFinancialMonth] = useState<FinancialMonthForm>(DEFAULT_FORM)
  const [editIcon, setEditIcon] = useState(DEFAULT_WORKSPACE_ICON)
  const [editColor, setEditColor] = useState(DEFAULT_WORKSPACE_COLOR)
  const [inviteOpen, setInviteOpen] = useState(false)
  const [inviteEmail, setInviteEmail] = useState('')
  const [inviteRole, setInviteRole] = useState<WorkspaceRole>('editor')
  // Set when the instance can't send email: the owner passes the link on.
  const [inviteLink, setInviteLink] = useState<WorkspaceInvitation | null>(null)
  const [removeTarget, setRemoveTarget] = useState<WorkspaceMember | null>(null)
  const [archiveOpen, setArchiveOpen] = useState(false)

  const formKey = JSON.stringify([current?.id, current?.name, current?.default_currency, current?.locale, current?.tax_jurisdiction, current?.timezone, current?.icon, current?.color])
  const [previousFormKey, setPreviousFormKey] = useState<string | null>(null)
  if (formKey !== previousFormKey) {
    setPreviousFormKey(formKey)
    if (current) {
      setEditName(current.name)
      setEditCurrency(current.default_currency)
      setEditLocale(current.locale ?? '')
      setEditJurisdiction(current.tax_jurisdiction ?? '')
      setEditTimezone(current.timezone ?? '')
      setEditIcon(current.icon ?? DEFAULT_WORKSPACE_ICON)
      setEditColor(current.color ?? DEFAULT_WORKSPACE_COLOR)
    }
  }

  // The rule draft follows its own key: a rule saved in another tab must not
  // throw away what is being typed in the other fields.
  const ruleKey = JSON.stringify([current?.id, current?.financial_month_mode, current?.financial_month_day, current?.financial_month_shift_to_banking_day, current?.financial_month_holiday_calendar])
  const [previousRuleKey, setPreviousRuleKey] = useState<string | null>(null)
  if (ruleKey !== previousRuleKey) {
    setPreviousRuleKey(ruleKey)
    if (current) setEditFinancialMonth(formFromWorkspace(current))
  }

  // Which jurisdictions ship a pack. An empty choice is valid, not missing:
  // with none set, documents are stored as free text with no mask.
  const { data: jurisdictions } = useQuery({
    queryKey: ['fiscal-jurisdictions'],
    queryFn: fiscalApi.jurisdictions,
    staleTime: Infinity,
  })

  const membersQuery = useQuery({
    queryKey: ['workspace-members', current?.id],
    queryFn: () => (current ? workspacesApi.listMembers(current.id) : Promise.resolve([])),
    enabled: !!current,
  })

  const { data: supportedCurrencies } = useQuery({
    queryKey: ['currencies'],
    queryFn: currenciesApi.list,
    staleTime: Infinity,
  })

  // Every workspace can keep its own calendar; the default is what the
  // application runs on when a workspace has none.
  const { data: timezoneOptions } = useTimezones()

  const invitationsQuery = useQuery({
    queryKey: ['workspace-invitations', current?.id],
    queryFn: () => (current ? workspacesApi.listInvitations(current.id) : Promise.resolve([])),
    enabled: !!current && canManage,
  })

  // The server lists codes; the user reads names. Sorted by the name actually
  // shown, in the reader's own collation.
  const sortedJurisdictions = useMemo(
    () =>
      [...(jurisdictions ?? [])].sort((a, b) =>
        countryName(a, i18n.language).localeCompare(countryName(b, i18n.language), i18n.language),
      ),
    [jurisdictions, i18n.language],
  )

  const statsQuery = useQuery({
    queryKey: ['workspace-stats', current?.id],
    queryFn: () => (current ? workspacesApi.stats(current.id) : Promise.resolve({ members: 0, accounts: 0, transactions: 0 })),
    enabled: !!current,
  })

  const updateMutation = useMutation({
    mutationFn: () => {
      if (!current) throw new Error('No workspace')
      // Sent only when changed here, so saving a name can't put back a rule
      // someone else has replaced meanwhile.
      const rule = payloadFromForm(editFinancialMonth)
      const ruleChanged = JSON.stringify(rule) !== JSON.stringify(payloadFromForm(formFromWorkspace(current)))
      return workspacesApi.update(current.id, {
        name: editName,
        default_currency: editCurrency,
        locale: editLocale || (null as unknown as string),
        tax_jurisdiction: editJurisdiction || null,
        timezone: editTimezone || null,
        ...(ruleChanged ? rule : {}),
        icon: editIcon,
        color: editColor,
      })
    },
    onSuccess: () => {
      toast.success(t('workspace.saveSuccess'))
      void refresh()
      // Changing the workspace currency also updates the acting user's
      // display currency server-side; refresh the cached user so the
      // whole app re-renders in the new currency, then drop currency-
      // dependent queries.
      void authApi.me().then(updateUser).catch(() => {})
      void queryClient.invalidateQueries()
    },
    onError: (e: unknown) => {
      const detail =
        (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail ||
        (e instanceof Error ? e.message : t('workspace.saveError'))
      toast.error(detail)
    },
  })

  const archiveMutation = useMutation({
    mutationFn: () => {
      if (!current) throw new Error('No workspace')
      return workspacesApi.archive(current.id)
    },
    onSuccess: async () => {
      toast.success(t('workspace.archiveSuccess', 'Workspace arquivado'))
      setArchiveOpen(false)
      await refresh()
      // Switch into another accessible workspace, then redirect home.
      const remaining = allWorkspaces.filter((w) => w.id !== current?.id)
      if (remaining.length > 0) {
        await switchWorkspace(remaining[0].id)
      }
      navigate('/')
    },
    onError: (e: unknown) => {
      const detail =
        (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail ||
        (e instanceof Error ? e.message : 'Failed')
      toast.error(detail)
    },
  })

  const quotaNotice = useQuotaNotice()

  const inviteMutation = useMutation({
    mutationFn: () => {
      if (!current) throw new Error('No workspace')
      return workspacesApi.invite(current.id, {
        email: inviteEmail.trim(),
        role: inviteRole,
      })
    },
    onSuccess: (invitation) => {
      setInviteEmail('')
      setInviteRole('editor')
      queryClient.invalidateQueries({ queryKey: ['workspace-invitations', current?.id] })
      if (invitation.link) {
        setInviteLink(invitation)
        return
      }
      toast.success(t('workspace.invitationSent', { email: invitation.email }))
      setInviteOpen(false)
    },
    onError: (e: unknown) => {
      if (quotaNotice.handle(e)) return
      const detail =
        (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail ||
        (e instanceof Error ? e.message : 'Failed')
      toast.error(detail)
    },
  })

  const removeMutation = useMutation({
    mutationFn: (member: WorkspaceMember) => {
      if (!current) throw new Error('No workspace')
      return workspacesApi.removeMember(current.id, member.user_id)
    },
    onSuccess: () => {
      toast.success(t('workspace.removeSuccess'))
      setRemoveTarget(null)
      queryClient.invalidateQueries({ queryKey: ['workspace-members', current?.id] })
      queryClient.invalidateQueries({ queryKey: ['workspace-stats', current?.id] })
      // The member limit counts seats, so a place may be free now.
      queryClient.invalidateQueries({ queryKey: MY_QUOTAS_KEY })
    },
    onError: (e: unknown) => {
      const detail =
        (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail ||
        (e instanceof Error ? e.message : 'Failed')
      toast.error(detail)
    },
  })

  const revokeMutation = useMutation({
    mutationFn: (invitation: WorkspaceInvitation) => {
      if (!current) throw new Error('No workspace')
      return workspacesApi.revokeInvitation(current.id, invitation.id)
    },
    onSuccess: () => {
      toast.success(t('workspace.invitationRevoked'))
      queryClient.invalidateQueries({ queryKey: ['workspace-invitations', current?.id] })
    },
    onError: (e: unknown) => {
      const detail =
        (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail ||
        (e instanceof Error ? e.message : 'Failed')
      toast.error(detail)
    },
  })

  const copyInviteLink = async (link: string) => {
    try {
      await navigator.clipboard.writeText(link)
      toast.success(t('workspace.invitationLinkCopied'))
    } catch {
      // A blocked clipboard leaves the link on screen to copy by hand.
    }
  }

  const closeInvite = (open: boolean) => {
    setInviteOpen(open)
    if (!open) setInviteLink(null)
  }

  const roleChangeMutation = useMutation({
    mutationFn: ({ member, role }: { member: WorkspaceMember; role: WorkspaceRole }) => {
      if (!current) throw new Error('No workspace')
      return workspacesApi.changeRole(current.id, member.user_id, role)
    },
    onSuccess: () => {
      toast.success(t('workspace.roleUpdated'))
      queryClient.invalidateQueries({ queryKey: ['workspace-members', current?.id] })
    },
    onError: (e: unknown) => {
      const detail =
        (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail ||
        (e instanceof Error ? e.message : 'Failed')
      toast.error(detail)
    },
  })

  if (!current) {
    return (
      <div className="container max-w-5xl py-8 space-y-4">
        <Skeleton className="h-24 w-full" />
        <Skeleton className="h-64 w-full" />
      </div>
    )
  }

  const members = membersQuery.data ?? []
  const pendingInvitations = invitationsQuery.data ?? []
  const stats = statsQuery.data ?? { members: 1, accounts: 0, transactions: 0 }
  const isManaged = !!current.managed_by_user_id
  const isManagerSelf = isManaged && current.managed_by_user_id === currentUser?.id
  const kindLabelKey = WORKSPACE_KIND_LABEL_KEY[current.kind as WorkspaceKind]
  // Seats are counted on the creator's limit; only the creator holds that
  // number here, so only they are stopped before the attempt.
  const seatLimit = current.created_by_user_id === currentUser?.id
    ? quotaNotice.quotas?.counters.find((c) => c.counter === 'max_members_per_workspace')
    : undefined
  const seats = members.filter((m) => m.user_id !== current.created_by_user_id).length
  const seatsFull = seatLimit && !membersQuery.isLoading && seats >= seatLimit.maximum
    ? { counter: seatLimit.counter, current: seats, maximum: seatLimit.maximum }
    : null
  const openInvite = () => (seatsFull ? quotaNotice.show(seatsFull, current) : setInviteOpen(true))

  return (
    <div className="container max-w-5xl py-8 space-y-6">
      {/* Header card — identity + role + stats strip */}
      <section className="rounded-xl border bg-card overflow-hidden">
        <div className="p-6 flex items-center gap-5 border-b">
          <CategoryIcon
            icon={current.icon ?? DEFAULT_WORKSPACE_ICON}
            color={current.color ?? DEFAULT_WORKSPACE_COLOR}
            size="lg"
            className="shrink-0"
          />
          <div className="flex-1 min-w-0">
            <div className="flex items-center gap-2 flex-wrap">
              <h1 className="min-w-0 break-words text-xl font-semibold">{current.name}</h1>
              {/* Fixed at creation, so it reads as identity, not a control. */}
              {kindLabelKey && (
                <Badge variant="outline" className="text-[11px]">
                  {t(kindLabelKey)}
                </Badge>
              )}
              {current.role && (
                <Badge variant="secondary" className="text-[11px]">
                  {labelForRole(current.role, t)}
                </Badge>
              )}
              {isManaged && (
                <Badge variant="outline" className="text-[11px]">
                  {isManagerSelf
                    ? t('workspace.youManageThis')
                    : t('workspace.externallyManaged')}
                </Badge>
              )}
            </div>
            <p className="text-sm text-muted-foreground mt-1">
              {t('workspace.settingsDescription')}
            </p>
          </div>
        </div>
        <div className="grid grid-cols-2 sm:grid-cols-4 divide-x divide-border">
          <StatTile label={t('workspace.members')} value={String(stats.members)} />
          <StatTile label={t('workspace.statAccounts', 'Contas')} value={String(stats.accounts)} />
          <StatTile label={t('workspace.statTransactions', 'Transações')} value={String(stats.transactions)} />
          <StatTile label={t('workspace.statCreatedAt', 'Criado em')} value={formatDate(current.created_at, localeForFormat)} />
        </div>
      </section>

      {/* Details card — 4-column form */}
      <section className="space-y-4 rounded-xl border bg-card p-6">
        <div className="flex items-center justify-between">
          <h2 className="text-base font-semibold">{t('workspace.details')}</h2>
          {canEdit && (
            <Button
              onClick={() => updateMutation.mutate()}
              disabled={updateMutation.isPending}
              className="rounded-lg"
              size="sm"
            >
              <Save className="me-2 h-4 w-4" />
              {updateMutation.isPending ? t('common.loading') : t('common.save')}
            </Button>
          )}
        </div>
        <div className="space-y-4">
          {/* Identity row — icon button + color swatch align with the
              input (not the label) so the label sits over the name
              field only. */}
          <div className="flex items-end gap-2">
            {canEdit ? (
              <>
                <div className="space-y-1.5">
                  <Label className="text-[13px]">
                    {t('workspace.icon', 'Icon')}
                  </Label>
                  <Popover>
                    <PopoverTrigger asChild>
                      <button
                        type="button"
                        className="h-10 w-10 rounded-lg border border-input flex items-center justify-center hover:bg-muted/40 transition-colors shrink-0"
                        title={t('workspace.icon', 'Icon')}
                      >
                        <CategoryIcon icon={editIcon} color={editColor} size="sm" />
                      </button>
                    </PopoverTrigger>
                    <PopoverContent className="w-80 p-3" align="start">
                      <IconPicker value={editIcon} color={editColor} onChange={setEditIcon} />
                    </PopoverContent>
                  </Popover>
                </div>
                <div className="space-y-1.5">
                  <Label htmlFor="ws-color" className="text-[13px]">
                    {t('groups.color', 'Color')}
                  </Label>
                  <input
                    id="ws-color"
                    type="color"
                    value={editColor}
                    onChange={(e) => setEditColor(e.target.value)}
                    className="h-10 w-10 p-1 rounded-lg cursor-pointer border border-input bg-card shrink-0"
                    title={t('groups.color', 'Color')}
                  />
                </div>
              </>
            ) : (
              <div className="h-10 w-10 rounded-lg flex items-center justify-center shrink-0">
                <CategoryIcon icon={editIcon} color={editColor} size="sm" />
              </div>
            )}
            <div className="space-y-1.5 flex-1">
              <Label htmlFor="ws-name" className="text-[13px]">
                {t('workspace.name')}
              </Label>
              <Input
                id="ws-name"
                value={editName}
                onChange={(e) => setEditName(e.target.value)}
                disabled={!canEdit}
                maxLength={100}
                className="h-10 rounded-lg w-full"
              />
            </div>
          </div>

          {/* Region row — currency, language, and where the workspace files */}
          <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-4 gap-4">
            <div className="space-y-1.5">
              <Label htmlFor="ws-currency" className="text-[13px]">
                {t('workspace.defaultCurrency')}
              </Label>
              <Select
                value={editCurrency}
                onValueChange={setEditCurrency}
                disabled={!canEdit}
              >
                <SelectTrigger id="ws-currency" className="h-10 rounded-lg w-full">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {(supportedCurrencies ?? [{ code: editCurrency, symbol: editCurrency, name: editCurrency, flag: '' }]).map((c) => (
                    <SelectItem key={c.code} value={c.code}>
                      <span className="me-2">{c.flag}</span>
                      {c.name}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="ws-locale" className="text-[13px]">
                {t('workspace.locale')}
              </Label>
              <Select
                value={editLocale || '__none__'}
                onValueChange={(v) => setEditLocale(v === '__none__' ? '' : v)}
                disabled={!canEdit}
              >
                <SelectTrigger id="ws-locale" className="h-10 rounded-lg w-full">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="__none__">—</SelectItem>
                  {SUPPORTED_LANGS.map(({ code, label }) => (
                    <SelectItem key={code} value={code}>{label}</SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="ws-jurisdiction" className="text-[13px]">
                {t('workspace.taxJurisdiction', 'Tax jurisdiction')}
              </Label>
              <Select
                value={editJurisdiction || '__none__'}
                onValueChange={(v) => setEditJurisdiction(v === '__none__' ? '' : v)}
                disabled={!canEdit}
              >
                <SelectTrigger id="ws-jurisdiction" className="h-10 rounded-lg w-full">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="__none__">—</SelectItem>
                  {sortedJurisdictions.map((code) => (
                    <SelectItem key={code} value={code}>
                      <span className="me-2">{countryFlag(code)}</span>
                      {countryName(code, i18n.language)}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
              <p className="text-[11px] text-muted-foreground leading-relaxed">
                {t(
                  'workspace.taxJurisdictionHint',
                  'Decides which fiscal documents this workspace is offered. Separate from the interface language.',
                )}
              </p>
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="ws-timezone" className="text-[13px]">
                {t('workspace.timezone')}
              </Label>
              <TimezoneSelect
                id="ws-timezone"
                className="h-10 rounded-lg w-full"
                value={editTimezone}
                onChange={setEditTimezone}
                options={timezoneOptions?.available ?? (editTimezone ? [editTimezone] : [])}
                emptyOption={t('workspace.timezoneDefault', { zone: timezoneOptions?.default ?? 'UTC' })}
                disabled={!canEdit}
              />
              <p className="text-[11px] text-muted-foreground leading-relaxed">
                {t('workspace.timezoneHint')}
              </p>
            </div>
            <FinancialMonthSettings
              value={editFinancialMonth}
              onChange={setEditFinancialMonth}
              today={todayInTimezone(editTimezone || timezoneOptions?.default)}
              disabled={!canEdit}
            />
          </div>
        </div>
      </section>

      {/* Members card */}
      <section className="space-y-4 rounded-xl border bg-card p-6">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <Users className="h-4 w-4 text-muted-foreground" />
            <h2 className="text-base font-semibold">{t('workspace.members')}</h2>
            <Badge variant="outline" className="text-[11px]">
              {members.length}
            </Badge>
          </div>
          {canEdit && (
            <Button onClick={openInvite} size="sm" className="rounded-lg">
              <Plus className="me-2 h-4 w-4" />
              {t('workspace.addMember')}
            </Button>
          )}
        </div>

        {membersQuery.isLoading ? (
          <Skeleton className="h-16 w-full" />
        ) : members.length === 0 ? (
          <p className="text-sm text-muted-foreground">
            {t('workspace.noMembers')} {canEdit && t('workspace.noMembersHint')}
          </p>
        ) : (
          <ul className="divide-y rounded-lg border">
            {members.map((m) => {
              const isMe = m.user_id === currentUser?.id
              return (
                // On a phone the role select and the remove button take a
                // line of their own, so the name and email keep the width
                // they need to stay readable (they wrap there instead of
                // being cut). From `sm` up it is one row, as before.
                <li
                  key={m.id}
                  data-testid="workspace-member"
                  className="py-3 px-4 flex flex-wrap sm:flex-nowrap items-center gap-x-3 gap-y-2 hover:bg-muted/30 transition-colors"
                >
                  <Avatar className="h-9 w-9 shrink-0">
                    <AvatarFallback className="bg-primary/15 text-primary text-xs font-semibold">
                      {(m.display_name || m.email).slice(0, 2).toUpperCase()}
                    </AvatarFallback>
                  </Avatar>
                  <div className="flex-1 min-w-0">
                    <p className="text-sm font-medium break-all sm:truncate">
                      {m.display_name || m.email}
                      {isMe && (
                        <span className="ms-2 text-xs text-muted-foreground">
                          ({t('workspace.you')})
                        </span>
                      )}
                    </p>
                    {m.display_name && (
                      <p className="text-xs text-muted-foreground break-all sm:truncate">{m.email}</p>
                    )}
                  </div>
                  <div
                    data-testid="workspace-member-actions"
                    className="flex w-full sm:w-auto shrink-0 items-center justify-end gap-3"
                  >
                    {canChangeRoles && !isMe ? (
                      <select
                        value={m.role}
                        onChange={(e) =>
                          roleChangeMutation.mutate({
                            member: m,
                            role: e.target.value as WorkspaceRole,
                          })
                        }
                        className="h-9 w-32 rounded-lg border border-input bg-card px-2 text-sm"
                      >
                        {(['owner', 'editor', 'viewer'] as WorkspaceRole[]).map((r) => (
                          <option key={r} value={r}>
                            {labelForRole(r, t)}
                          </option>
                        ))}
                      </select>
                    ) : (
                      <Badge variant="secondary" className="text-[11px]">
                        {labelForRole(m.role, t)}
                      </Badge>
                    )}
                    {canManage && !isMe && (
                      <Button
                        variant="ghost"
                        size="icon"
                        onClick={() => setRemoveTarget(m)}
                        title={t('workspace.remove')}
                        className="rounded-lg"
                      >
                        <Trash2 className="h-4 w-4 text-destructive" />
                      </Button>
                    )}
                  </div>
                </li>
              )
            })}
          </ul>
        )}

        {/* Invitations sent and not yet accepted: nobody joins until the
            person accepts, and the owner can take one back meanwhile. */}
        {canManage && pendingInvitations.length > 0 && (
          <div className="space-y-2 pt-2">
            <h3 className="text-sm font-medium text-muted-foreground">
              {t('workspace.pendingInvitations')}
            </h3>
            <ul className="divide-y rounded-lg border">
              {pendingInvitations.map((inv) => (
                <li key={inv.id} className="py-3 px-4 flex items-center gap-3">
                  <Mail className="h-4 w-4 text-muted-foreground shrink-0" />
                  <div className="flex-1 min-w-0">
                    <p className="text-sm font-medium truncate">{inv.email}</p>
                    <p className="text-xs text-muted-foreground">
                      {t('workspace.invitationExpires', {
                        date: formatDate(inv.expires_at, localeForFormat),
                      })}
                    </p>
                  </div>
                  <Badge variant="secondary" className="text-[11px]">
                    {labelForRole(inv.role, t)}
                  </Badge>
                  <Button
                    variant="ghost"
                    size="icon"
                    onClick={() => revokeMutation.mutate(inv)}
                    disabled={revokeMutation.isPending}
                    title={t('workspace.revokeInvitation')}
                    aria-label={t('workspace.revokeInvitation')}
                    className="rounded-lg"
                  >
                    <X className="h-4 w-4 text-destructive" />
                  </Button>
                </li>
              ))}
            </ul>
          </div>
        )}
      </section>

      {/* Accountant export: the business workspace's books, for the period
          the user picks. Any member may export; the server refuses other
          workspace kinds. */}
      {current.kind === 'business' && <AccountantExportSection />}

      {pluginsEnabled && <PluginsSection />}

      {documentAiEnabled && canManage && <DocumentAiSettingsSection />}

      {voiceInputEnabled && canManage && <VoiceInputSettingsSection />}

      {/* Danger zone — owners only. An account being closed can't archive
          (the server refuses it, ADR 0059); a suspended workspace still can. */}
      {canManage && !currentUser?.closing_on && (
        <section className="space-y-4 rounded-xl border bg-card p-6">
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-2">
              <AlertTriangle className="h-4 w-4 text-muted-foreground" />
              <h2 className="text-base font-semibold">
                {t('workspace.dangerZone', 'Zona de perigo')}
              </h2>
            </div>
          </div>
          <div className="flex items-center justify-between gap-4">
            <div>
              <p className="text-sm font-medium">
                {t('workspace.archiveAction', 'Arquivar workspace')}
              </p>
              <p className="text-xs text-muted-foreground mt-0.5">
                {t(
                  'workspace.archiveHint',
                  'O workspace fica oculto da lista e do switcher. Os dados continuam preservados.',
                )}
              </p>
            </div>
            <Button
              variant="outline"
              size="sm"
              className="rounded-lg text-destructive hover:bg-destructive/10 hover:text-destructive"
              onClick={() => setArchiveOpen(true)}
            >
              <Archive className="me-2 h-4 w-4" />
              {t('workspace.archive', 'Arquivar')}
            </Button>
          </div>
        </section>
      )}

      {/* Invite dialog */}
      <Dialog open={inviteOpen} onOpenChange={closeInvite}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t('workspace.addMemberTitle')}</DialogTitle>
            <DialogDescription>
              {inviteLink
                ? t('workspace.invitationLinkHint', { email: inviteLink.email })
                : t('workspace.addMemberDescription')}
            </DialogDescription>
          </DialogHeader>
          {inviteLink?.link ? (
            <>
              <div className="flex items-center gap-2 py-1">
                <Input
                  readOnly
                  value={inviteLink.link}
                  onFocus={(e) => e.target.select()}
                  aria-label={t('workspace.invitationLink')}
                  className="h-10 rounded-lg font-mono text-xs"
                />
                <Button
                  variant="outline"
                  size="icon"
                  onClick={() => void copyInviteLink(inviteLink.link as string)}
                  title={t('workspace.copyInvitationLink')}
                  aria-label={t('workspace.copyInvitationLink')}
                  className="rounded-lg shrink-0"
                >
                  <Copy className="h-4 w-4" />
                </Button>
              </div>
              <DialogFooter>
                <Button onClick={() => closeInvite(false)} className="rounded-lg">
                  {t('common.close')}
                </Button>
              </DialogFooter>
            </>
          ) : (
          <>
          <div className="space-y-4 py-1">
            <div className="space-y-1.5">
              <Label htmlFor="invite-email" className="text-[13px]">
                {t('admin.users.email', 'Email')}
              </Label>
              <Input
                id="invite-email"
                type="email"
                value={inviteEmail}
                onChange={(e) => setInviteEmail(e.target.value)}
                autoFocus
                className="h-10 rounded-lg"
                placeholder="user@example.com"
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="invite-role" className="text-[13px]">
                {t('workspace.role')}
              </Label>
              <select
                id="invite-role"
                value={inviteRole}
                onChange={(e) => setInviteRole(e.target.value as WorkspaceRole)}
                className="w-full h-10 rounded-lg border border-input bg-card px-3 text-sm"
              >
                {(['owner', 'editor', 'viewer'] as WorkspaceRole[]).map((r) => (
                  <option key={r} value={r}>
                    {labelForRole(r, t)} — {hintForRole(r, t)}
                  </option>
                ))}
              </select>
            </div>
          </div>
          <DialogFooter>
            <Button
              variant="outline"
              onClick={() => closeInvite(false)}
              className="rounded-lg"
            >
              {t('common.cancel')}
            </Button>
            <Button
              onClick={() => inviteMutation.mutate()}
              disabled={inviteMutation.isPending || !inviteEmail.trim()}
              className="rounded-lg"
            >
              {inviteMutation.isPending ? t('common.loading') : t('workspace.sendInvitation')}
            </Button>
          </DialogFooter>
          </>
          )}
        </DialogContent>
      </Dialog>

      {/* Remove member dialog */}
      <Dialog
        open={!!removeTarget}
        onOpenChange={(open) => !open && setRemoveTarget(null)}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t('workspace.removeConfirmTitle')}</DialogTitle>
            <DialogDescription>
              {t('workspace.removeConfirmDescription', { email: removeTarget?.email })}
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button
              variant="outline"
              onClick={() => setRemoveTarget(null)}
              className="rounded-lg"
            >
              {t('common.cancel')}
            </Button>
            <Button
              variant="destructive"
              onClick={() => removeTarget && removeMutation.mutate(removeTarget)}
              disabled={removeMutation.isPending}
              className="rounded-lg"
            >
              {removeMutation.isPending ? t('common.loading') : t('workspace.remove')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Archive workspace dialog */}
      <Dialog open={archiveOpen} onOpenChange={setArchiveOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>
              {t('workspace.archiveConfirmTitle', 'Arquivar workspace?')}
            </DialogTitle>
            <DialogDescription>
              {t(
                'workspace.archiveConfirmDescription',
                'O workspace "{{name}}" será removido da sua lista. Os dados ficam preservados e um admin pode restaurar mais tarde.',
                { name: current.name },
              )}
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button
              variant="outline"
              onClick={() => setArchiveOpen(false)}
              className="rounded-lg"
            >
              {t('common.cancel')}
            </Button>
            <Button
              variant="destructive"
              onClick={() => archiveMutation.mutate()}
              disabled={archiveMutation.isPending}
              className="rounded-lg"
            >
              <Archive className="me-2 h-4 w-4" />
              {archiveMutation.isPending ? t('common.loading') : t('workspace.archive', 'Arquivar')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  )
}

function StatTile({ label, value }: { label: string; value: string }) {
  return (
    <div className="px-6 py-4">
      <p className="text-[11px] uppercase tracking-wider text-muted-foreground">{label}</p>
      <p className="text-lg font-semibold mt-1">{value}</p>
    </div>
  )
}
