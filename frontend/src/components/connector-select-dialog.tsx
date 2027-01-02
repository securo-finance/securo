import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { useTranslation } from 'react-i18next'
import { useIsMutating, useQuery } from '@tanstack/react-query'
import { useAuth } from '@/contexts/auth-context'
import { connections } from '@/lib/api'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { Building2, ChevronRight, Settings2 } from 'lucide-react'
import { OwnProviderClientForm } from '@/components/own-provider-client-form'
import { PluginAvatar } from '@/components/plugin-avatar'
import { usePluginIcons } from '@/hooks/use-plugin-icons'
import { countryFlag } from '@/lib/country-flag'
import { localized } from '@/lib/localized-text'
import { cn } from '@/lib/utils'
import { workspaceCredentialsMutation } from '@/lib/workspace-credentials'
import type { PluginConnector } from '@/lib/plugin-connectors'

export interface Provider {
  name: string
  display_name: string
  description: string
  flow_type: string
  configured: boolean
  requires_institution_select?: boolean
  supports_asset_sync?: boolean
}

/**
 * On a hosted instance a provider is shown as the region its banks are in,
 * and only the regions offered there are listed (ADR 0045): a customer cannot
 * set one up, so a region they cannot pick is only noise.
 */
const HOSTED_REGIONS: Record<string, { flag: string; offered: boolean }> = {
  pluggy: { flag: countryFlag('BR'), offered: true },
  enable_banking: { flag: countryFlag('EU'), offered: false },
  simplefin: { flag: countryFlag('US') + countryFlag('CA'), offered: false },
}

interface ConnectorSelectDialogProps {
  open: boolean
  onClose: () => void
  onSelect: (provider: Provider) => void
  /** Installed plugins' integrations, offered next to the providers. */
  plugins?: PluginConnector[]
  onSelectPlugin?: (connector: PluginConnector) => void
}

export function ConnectorSelectDialog(props: ConnectorSelectDialogProps) {
  return props.open ? <ConnectorSelectSession {...props} /> : null
}

function ConnectorSelectSession({ open, onClose, onSelect, plugins = [], onSelectPlugin }: ConnectorSelectDialogProps) {
  const { t, i18n } = useTranslation()
  const lang = i18n.language
  const { user } = useAuth()
  const [providers, setProviders] = useState<Provider[]>([])
  const [managed, setManaged] = useState(false)
  const [loading, setLoading] = useState(true)
  const icons = usePluginIcons(plugins.length > 0)
  const [ownProvider, setOwnProvider] = useState<string | null>(null)
  const [cameFrom, setCameFrom] = useState<string | null>(null)
  const isSavingClient = useIsMutating({ mutationKey: workspaceCredentialsMutation }) > 0
  const { data: ownClients } = useQuery({
    queryKey: ['connections', 'own-credentials'],
    queryFn: connections.ownCredentials,
    // An admin may have changed it since the last time the picker was open.
    staleTime: 0,
  })
  // Where nothing can be saved, offering it would only open a form that can't be used.
  const ownClient = (name: string | null) =>
    ownClients?.find((client) => client.provider === name && (client.can_store_secrets || client.has_credentials))
  const openClient = ownClient(ownProvider)
  const closeClient = () => {
    setCameFrom(ownProvider)
    setOwnProvider(null)
  }

  useEffect(() => {
    let cancelled = false
    connections.getProviderCatalog().then((data) => {
      if (cancelled) return
      setProviders(data.providers)
      setManaged(data.managed)
      setLoading(false)
    }).catch(() => {
      if (cancelled) return
      setProviders([])
      setLoading(false)
    })
    return () => { cancelled = true }
  }, [])

  const canSetUp = !managed && user?.is_superuser
  // What a member connects with follows their own client as soon as they change it;
  // the catalog was read before that.
  const isConfigured = (p: Provider) => {
    const own = ownClients?.find((client) => client.provider === p.name)
    if (!own) return p.configured
    return own.has_credentials ? !own.invalid : own.shared_available
  }
  const isAvailable = (p: Provider) => isConfigured(p) && (!managed || (HOSTED_REGIONS[p.name]?.offered ?? true))
  // Self-hosted keeps unconfigured providers in the list: there an admin can
  // set one up, and a member learns whom to ask.
  const listed = managed ? providers.filter(isAvailable) : providers

  return (
    <Dialog open={open} onOpenChange={(v) => !v && !isSavingClient && onClose()}>
      <DialogContent className="sm:max-w-md" showCloseButton={!isSavingClient}>
        <DialogHeader className={openClient && 'sr-only'}>
          <DialogTitle>{openClient ? t(`providerSettings.workspaces.${openClient.provider}.yours.title`) : t('accounts.connectBank')}</DialogTitle>
          <DialogDescription>{openClient ? t(`providerSettings.workspaces.${openClient.provider}.yours.formDescription`) : t('accounts.selectConnectorDesc')}</DialogDescription>
        </DialogHeader>
        {openClient ? (
          <OwnProviderClientForm
            client={openClient}
            onBack={closeClient}
            onChanged={closeClient}
          />
        ) : <div className="-mx-1 max-h-[65vh] space-y-2 overflow-y-auto px-1 pt-2">
          {loading ? (
            <div className="flex justify-center py-8">
              <div className="h-5 w-5 animate-spin rounded-full border-2 border-primary border-t-transparent" />
            </div>
          ) : listed.length === 0 && plugins.length === 0 ? (
            <p className="text-sm text-muted-foreground text-center py-8">
              {t('accounts.noConnectorsAvailable')}
            </p>
          ) : (
            listed.map((p) => {
              const region = managed ? HOSTED_REGIONS[p.name] : undefined
              const available = isAvailable(p)
              const own = ownClient(p.name)
              const unavailableNote = user?.is_superuser ? t('accounts.connectorNotConfigured') : t('accounts.connectorAskAdmin')
              const content = (
                <>
                  <div className="w-9 h-9 rounded-lg bg-muted flex items-center justify-center shrink-0 mt-0.5" aria-hidden="true">
                    {region ? (
                      <span className="text-base leading-none">{region.flag}</span>
                    ) : (
                      <Building2 size={16} className="text-muted-foreground" />
                    )}
                  </div>
                  <div className="min-w-0 flex-1">
                    <p className="text-sm font-medium text-foreground">
                      {region ? t(`accounts.hostedConnectors.${p.name}.name`) : p.display_name}
                    </p>
                    <p className="text-xs text-muted-foreground mt-0.5">
                      {region
                        ? t(`accounts.hostedConnectors.${p.name}.description`)
                        : t(`accounts.providers.${p.name}.description`, p.description)}
                    </p>
                    {/* A member who can set their own client has no one to ask. */}
                    {!available && (!own || (user?.is_superuser && !own.has_credentials)) && (
                      <p className="text-xs text-amber-700 dark:text-amber-400 mt-1.5">{unavailableNote}</p>
                    )}
                  </div>
                </>
              )

              const card = available ? (
                <button
                  key={p.name}
                  type="button"
                  onClick={() => { onSelect(p); onClose() }}
                  className={cn(
                    'w-full flex items-start gap-3 p-4 text-start transition-colors hover:bg-muted/50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
                    own ? 'focus-visible:ring-inset' : 'rounded-lg border border-border hover:border-primary',
                  )}
                >
                  {content}
                </button>
              ) : (
                <div key={p.name} className={cn('flex items-start gap-3 bg-muted/20 p-4', !own && 'rounded-lg border border-border/60')}>
                  {content}
                  {canSetUp && (
                    <Link
                      to="/admin#provider-connections"
                      onClick={onClose}
                      title={t('providerSettings.catalog.configureProvider', { provider: p.display_name })}
                      aria-label={t('providerSettings.catalog.configureProvider', { provider: p.display_name })}
                      className="inline-flex size-8 shrink-0 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-muted hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                    >
                      <Settings2 className="size-4" aria-hidden="true" />
                    </Link>
                  )}
                </div>
              )
              if (!own) return card
              // Whose client this bank would be connected with, and the way to change it.
              return (
                <div key={p.name} className="overflow-hidden rounded-lg border border-border">
                  {card}
                  <button
                    type="button"
                    autoFocus={cameFrom === p.name}
                    onClick={() => setOwnProvider(p.name)}
                    className="flex min-h-11 w-full items-center gap-2 border-t border-border/60 px-4 py-2 text-start text-xs text-muted-foreground transition-colors hover:bg-muted/50 hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
                  >
                    <span className={cn('min-w-0 flex-1', own.invalid && 'text-destructive')}>
                      {own.invalid
                        ? t(`providerSettings.workspaces.${p.name}.invalid`)
                        : t(`providerSettings.workspaces.${p.name}.yours.${own.has_credentials ? 'own' : own.shared_available ? 'shared' : 'none'}`)}
                    </span>
                    {t(`providerSettings.workspaces.${p.name}.yours.${own.has_credentials ? 'change' : 'useOwn'}`)}
                    <ChevronRight className="size-3.5 shrink-0 rtl:rotate-180" aria-hidden="true" />
                  </button>
                </div>
              )
            })
          )}
          {!loading && plugins.length > 0 && (
            <>
              <p className="pt-2 text-xs font-medium uppercase tracking-wide text-muted-foreground">
                {t('accounts.pluginConnectors')}
              </p>
              {plugins.map((connector) => {
                const name = localized(connector.integration.name, lang)
                const description = connector.integration.description
                return (
                  <button
                    key={`${connector.plugin.plugin_id}:${connector.integration.key}`}
                    type="button"
                    onClick={() => { onSelectPlugin?.(connector); onClose() }}
                    className="w-full flex items-start gap-3 rounded-lg border border-border p-4 text-start transition-colors hover:border-primary hover:bg-muted/50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                  >
                    <PluginAvatar
                      seed={connector.plugin.plugin_id}
                      label={localized(connector.plugin.name, lang)}
                      src={icons.get(connector.plugin.plugin_id)}
                      className="w-9 h-9 rounded-lg text-xs mt-0.5"
                    />
                    <div className="min-w-0 flex-1">
                      <p className="text-sm font-medium text-foreground">{name}</p>
                      <p className="text-xs text-muted-foreground mt-0.5">
                        {description ? localized(description, lang) : localized(connector.plugin.name, lang)}
                      </p>
                    </div>
                  </button>
                )
              })}
            </>
          )}
        </div>}
      </DialogContent>
    </Dialog>
  )
}
