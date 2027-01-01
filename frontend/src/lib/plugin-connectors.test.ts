import { expect, it } from 'vitest'
import { connectionPause, pluginConnectors } from './plugin-connectors'
import type { InstalledPlugin } from '@/types'

it('keeps only the integrations that sync as a bank', () => {
  const base = { key: 'a', name: { en: 'A' }, auth: 'credentials' as const, fields: [], sync_minutes: null }
  const plugin = {
    plugin_id: 'acme/x', integrations: [{ ...base, provides: ['accounts'] }, { ...base, key: 'b' }, { ...base, key: 'c', provides: [] }],
  } as unknown as InstalledPlugin
  expect(pluginConnectors([plugin]).map((c) => c.integration.key)).toEqual(['a'])
  expect(pluginConnectors(undefined)).toEqual([])
})

it('offers nothing of a plugin that is off, and says why a connection is paused', () => {
  const plugin = {
    plugin_id: 'acme/x', enabled: true, integrations: [{ key: 'a', provides: ['accounts'] }],
  } as unknown as InstalledPlugin
  const off = { ...plugin, enabled: false }
  expect(pluginConnectors([off])).toEqual([])
  expect(connectionPause(plugin, 'a')).toBeNull()
  expect(connectionPause(plugin, 'b')).toBe('waits')
  expect(connectionPause(off, 'a')).toBe('off')
  // Not read yet: nothing is known to be wrong.
  expect(connectionPause(undefined, 'a')).toBeNull()
})
