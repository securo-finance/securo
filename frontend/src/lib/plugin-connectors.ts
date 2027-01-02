import axios from 'axios'

import type { InstalledPlugin, PluginIntegration } from '@/types'

/** An installed plugin's integration that syncs as a connected bank. */
export interface PluginConnector {
  plugin: InstalledPlugin
  integration: PluginIntegration
}

/** Integrations of the installed plugins that are on and provide records, in catalog order. */
export function pluginConnectors(installed: InstalledPlugin[] | undefined): PluginConnector[] {
  return (installed ?? []).filter((plugin) => plugin.enabled !== false).flatMap((plugin) =>
    plugin.integrations
      .filter((integration) => integration.provides?.length)
      .map((integration) => ({ plugin, integration })),
  )
}

/** Why nothing runs a plugin's connection for now, or null when something does. */
export type ConnectionPause = 'off' | 'waits'

/**
 * A connection is paused while its plugin is off, and waits while only the
 * other copy of the plugin, public or local, has its integration. Neither is a
 * failure: there's nothing to fix or to retry.
 */
export function connectionPause(plugin: InstalledPlugin | undefined, integration: string | null | undefined): ConnectionPause | null {
  if (!plugin) return null
  if (plugin.enabled === false) return 'off'
  return integration && !plugin.integrations.some((i) => i.key === integration) ? 'waits' : null
}

/** What each pause says, as a translation key. */
export const PAUSE_MESSAGE_KEY: Record<ConnectionPause, string> = {
  off: 'plugins.local.pausedOff',
  waits: 'plugins.local.pausedWaiting',
}

/** The pause a call was refused for, when that's why it failed: it began after the page was read. */
export function pauseFromError(err: unknown): ConnectionPause | null {
  const detail = axios.isAxiosError(err) ? err.response?.data?.detail : undefined
  if (detail?.code !== 'plugin_off') return null
  return detail.waiting ? 'waits' : 'off'
}
