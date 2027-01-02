import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { AlertCircle, Loader2, Search } from 'lucide-react'
import { toast } from 'sonner'

import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { BackTo, ClientForm, Row } from '@/components/provider-client-form'
import { DeleteConfirmationDialog } from '@/components/delete-confirmation-dialog'
import { admin, type MemberProviderCredentialStatus, type WorkspaceProviderCredentialStatus } from '@/lib/api'
import { workspaceCredentialsMutation } from '@/lib/workspace-credentials'

/** A list this short is read at a glance. */
const SEARCH_FROM = 6

const listClass = 'divide-y divide-border/40 overflow-hidden rounded-lg border border-border/60'

const queryKey = (provider: string) => ['admin', 'workspace-credentials', provider]

/** Whose credentials are being changed: a workspace's, or with `member` those of one person in it. */
type Target = { workspace: WorkspaceProviderCredentialStatus; member?: MemberProviderCredentialStatus }

const targetName = ({ workspace, member }: Target) => (member ? `${member.email} (${workspace.name})` : workspace.name)

// Do not retain Axios errors containing the credential request body.
function credentialError(error: unknown) {
  const detail = (error as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail
  return new Error(detail === 'provider_account_change' ? 'accountChange' : 'failed')
}

function useErrorToast(provider: string) {
  const { t } = useTranslation()
  return (error: Error, target: Target | null) =>
    toast.error(
      error.message === 'accountChange'
        ? t(`providerSettings.workspaces.${provider}.${target?.member ? 'memberClientChanged' : 'clientChanged'}`)
        : t('common.error'),
    )
}

/** One client's form, in place of the list it was opened from. */
function CredentialsForm({
  title,
  provider,
  fields,
  target,
  canStoreSecrets,
  onClose,
  onRemove,
}: {
  title: string
  provider: string
  fields: string[]
  target: Target
  canStoreSecrets: boolean
  onClose: () => void
  onRemove: () => void
}) {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const showError = useErrorToast(provider)
  const { workspace, member } = target
  const current = member ?? workspace
  const name = targetName(target)

  const save = useMutation({
    mutationKey: workspaceCredentialsMutation,
    gcTime: 0,
    mutationFn: async (values: Record<string, string>) => {
      try {
        if (member) await admin.setMemberProviderCredentials(provider, workspace.workspace_id, member.user_id, values)
        else await admin.setWorkspaceProviderCredentials(provider, workspace.workspace_id, values)
      } catch (error) {
        throw credentialError(error)
      }
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: queryKey(provider) })
      // The connection picker answers per workspace.
      void queryClient.invalidateQueries({ queryKey: ['connections', 'providers'] })
      toast.success(t('admin.settings.updated'))
      onClose()
    },
    onError: (error) => showError(error, target),
  })

  return (
    <>
      <BackTo name={title} disabled={save.isPending} takesFocus={!canStoreSecrets} onBack={onClose} />
      <p className="-mt-2 text-sm leading-relaxed text-muted-foreground">
        {t(`providerSettings.workspaces.${provider}.${member ? 'memberDialogDescription' : 'dialogDescription'}`)}
      </p>
      <ClientForm
        label={name}
        provider={provider}
        fields={fields}
        current={current}
        canStoreSecrets={canStoreSecrets}
        isSaving={save.isPending}
        onSave={save.mutate}
        onRemove={onRemove}
      />
    </>
  )
}

/**
 * Which credentials each workspace, and each member of a shared one, uses for one provider, shown in that
 * provider's settings dialog. A shared workspace opens to its members. The fields come from the API
 * (`workspace_fields`); the texts live under `providerSettings.workspaces.<provider>`.
 */
export function WorkspaceProviderCredentials({
  provider,
  fields,
  canStoreSecrets,
  disabled = false,
}: {
  provider: string
  fields: string[]
  canStoreSecrets: boolean
  /** While the instance credentials save; the dialog closes when they do. */
  disabled?: boolean
}) {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const showError = useErrorToast(provider)
  // Ids, looked up in the list: a form opened right after a change shows its result once it arrives.
  const [editingIds, setEditingIds] = useState<{ workspace: string; member?: string } | null>(null)
  const [removing, setRemoving] = useState<Target | null>(null)
  const { data, isError, isPending, refetch } = useQuery({
    queryKey: queryKey(provider),
    queryFn: () => admin.workspaceProviderCredentials(provider),
  })
  const [search, setSearch] = useState('')
  const [openId, setOpenId] = useState<string | null>(null)
  const [cameFrom, setCameFrom] = useState<string | null>(null)
  const open = data?.find((workspace) => workspace.workspace_id === openId)
  const edited = data?.find((workspace) => workspace.workspace_id === editingIds?.workspace)
  const editedMember = edited?.members.find((member) => member.user_id === editingIds?.member)
  // Without the member it was opened for, there is nothing left to edit.
  const editing: Target | null = edited && (!editingIds?.member || editedMember) ? { workspace: edited, member: editedMember } : null
  const term = search.trim().toLocaleLowerCase()
  const shown = (data ?? []).filter(
    (workspace) =>
      !term ||
      [workspace.name, workspace.creator_email ?? '', ...workspace.members.map((member) => member.email)].some((value) => value.toLocaleLowerCase().includes(term)),
  )
  // One person's workspace has nobody to tell apart.
  const isShared = ({ members, has_manager }: WorkspaceProviderCredentialStatus) =>
    members.length > 1 || (has_manager && members.length > 0) || members.some((member) => member.has_credentials)
  // Without a place to keep secrets, all that is left to do is remove what is there.
  const isFixed = (status: { has_credentials: boolean }) => disabled || (!canStoreSecrets && !status.has_credentials)
  const text = (key: string, options?: Record<string, unknown>) => t(`providerSettings.workspaces.${provider}.${key}`, options)
  const credentialsTab = t('providerSettings.catalog.credentialsTitle')
  const withBanks = (words: string, count: number) => (count > 0 ? `${words} · ${text('connections', { count })}` : words)
  const closeForm = () => {
    setCameFrom(editingIds?.member ?? editingIds?.workspace ?? null)
    setEditingIds(null)
  }
  // Only what differs from the default is worth a word.
  const statusOf = (status: { invalid: boolean; has_credentials: boolean }) =>
    status.invalid ? text('invalid') : status.has_credentials ? text('own') : null

  const remove = useMutation({
    mutationKey: workspaceCredentialsMutation,
    mutationFn: async ({ workspace, member }: Target) => {
      try {
        if (member) await admin.removeMemberProviderCredentials(provider, workspace.workspace_id, member.user_id)
        else await admin.removeWorkspaceProviderCredentials(provider, workspace.workspace_id)
      } catch (error) {
        throw credentialError(error)
      }
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: queryKey(provider) })
      // The connection picker answers per workspace.
      void queryClient.invalidateQueries({ queryKey: ['connections', 'providers'] })
      toast.success(t('admin.settings.updated'))
      closeForm()
    },
    onError: showError,
    onSettled: () => setRemoving(null),
  })

  return (
    <section
      aria-labelledby={`workspace-credentials-${provider}`}
      className="space-y-3 px-5 py-6 sm:px-6"
    >
      {/* The tab already says it. */}
      <h3 id={`workspace-credentials-${provider}`} className="sr-only">{text('title')}</h3>
      {!open && !editing && <p className="text-sm leading-relaxed text-muted-foreground">{text('description', { tab: credentialsTab })}</p>}
      {/* A failed refetch leaves what is shown, and what is being typed, alone. */}
      {isError && !data ? (
        <div role="alert" className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-destructive/20 bg-destructive/5 p-3">
          <p className="flex items-center gap-2 text-sm text-destructive">
            <AlertCircle className="size-4" aria-hidden="true" />
            {t('providerSettings.workspaceListError')}
          </p>
          <Button type="button" variant="outline" className="h-8 shadow-none" onClick={() => void refetch()}>
            {t('common.retry')}
          </Button>
        </div>
      ) : isPending ? (
        <Loader2 className="size-4 animate-spin text-muted-foreground motion-reduce:animate-none" aria-label={t('common.loading')} />
      ) : editing ? (
        <CredentialsForm
          key={editing.member?.user_id ?? editing.workspace.workspace_id}
          title={editing.member?.email ?? (open ? text('shared') : editing.workspace.name)}
          provider={provider}
          fields={fields}
          target={editing}
          canStoreSecrets={canStoreSecrets}
          onClose={closeForm}
          onRemove={() => setRemoving(editing)}
        />
      ) : open ? (
        <>
          <BackTo name={open.name} takesFocus={!cameFrom} onBack={() => { setCameFrom(open.workspace_id); setOpenId(null) }} />
          <p className="-mt-2 text-sm leading-relaxed text-muted-foreground">{text('memberDescription')}</p>
          <ul aria-label={`${t('workspace.members')}: ${open.name}`} className={listClass}>
            <Row
              name={text('shared')}
              detail={withBanks(open.has_credentials ? text('sharedOwn') : text('sharedInherited', { tab: credentialsTab }), open.connections)}
              status={open.invalid ? text('invalid') : null}
              invalid={open.invalid}
              disabled={isFixed(open)}
              takesFocus={cameFrom === open.workspace_id}
              onOpen={() => setEditingIds({ workspace: open.workspace_id })}
            />
            {open.members.map((member) => (
              <Row
                key={member.user_id}
                name={member.email}
                detail={member.has_credentials ? withBanks(text('own'), member.connections) : text('memberShared')}
                status={member.invalid ? text('invalid') : null}
                invalid={member.invalid}
                disabled={isFixed(member)}
                takesFocus={cameFrom === member.user_id}
                onOpen={() => setEditingIds({ workspace: open.workspace_id, member: member.user_id })}
              />
            ))}
          </ul>
        </>
      ) : (
        <>
          {/* A list that gets shorter must not take away the way to clear its filter. */}
          {(data.length >= SEARCH_FROM || search) && (
            <div className="relative">
              <Search className="pointer-events-none absolute start-2.5 top-1/2 size-4 -translate-y-1/2 text-muted-foreground" aria-hidden="true" />
              <Input
                type="search"
                value={search}
                // A row that comes back into the results must not take the focus.
                onChange={(event) => { setCameFrom(null); setSearch(event.target.value) }}
                placeholder={t('providerSettings.workspaceSearch')}
                aria-label={t('providerSettings.workspaceSearch')}
                className="ps-8"
              />
            </div>
          )}
          {shown.length === 0 ? (
            <p className="rounded-lg border border-dashed border-border/60 px-3 py-6 text-center text-sm text-muted-foreground">
              {t('common.noResults')}
            </p>
          ) : (
            <ul className={listClass}>
              {shown.map((workspace) => {
                const shared = isShared(workspace)
                const ownClients = workspace.members.filter((member) => member.has_credentials).length
                const invalid = workspace.invalid || workspace.members.some((member) => member.invalid)
                return (
                  <Row
                    key={workspace.workspace_id}
                    name={workspace.name}
                    detail={
                      <>
                        {workspace.creator_email && t('providerSettings.workspaceCreatedBy', { email: workspace.creator_email })}
                        {/* No room for it on a phone, where the members are one tap away. */}
                        {ownClients > 0 && (
                          <span className="hidden sm:inline">
                            {workspace.creator_email && ' · '}
                            {text('ownMembers', { count: ownClients })}
                          </span>
                        )}
                      </>
                    }
                    status={statusOf({ ...workspace, invalid })}
                    invalid={invalid}
                    disabled={shared ? disabled : isFixed(workspace)}
                    takesFocus={cameFrom === workspace.workspace_id}
                    onOpen={() => { if (shared) { setCameFrom(null); setOpenId(workspace.workspace_id) } else setEditingIds({ workspace: workspace.workspace_id }) }}
                  />
                )
              })}
            </ul>
          )}
        </>
      )}
      {removing && (
        <DeleteConfirmationDialog
          open
          title={text('removeTitle', { workspace: targetName(removing) })}
          description={removing.member ? text('memberRemoveDescription') : text('removeDescription', { tab: credentialsTab })}
          isPending={remove.isPending}
          confirmLabel={text('remove')}
          onClose={() => setRemoving(null)}
          onConfirm={() => remove.mutate(removing)}
        />
      )}
    </section>
  )
}
