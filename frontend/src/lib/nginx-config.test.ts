/// <reference types="node" />
import { readFileSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { describe, expect, it } from 'vitest'

const LIB_DIR = path.dirname(fileURLToPath(import.meta.url))
const FRONTEND_NGINX_PATH = path.resolve(LIB_DIR, '../../default.conf.template')
const HELM_NGINX_PATH = path.resolve(
  LIB_DIR,
  '../../../charts/securo/templates/frontend/configmap-nginx.yaml',
)

/** Extract the indented `default.conf.template` block from the Helm ConfigMap. */
function extractHelmNginxTemplate(yamlSource: string): string {
  const lines = yamlSource.split(/\r?\n/)
  const start = lines.findIndex((line) => /^\s*default\.conf\.template:\s*\|/.test(line))
  expect(start, 'default.conf.template block not found in Helm ConfigMap').toBeGreaterThanOrEqual(0)

  const bodyLines = lines.slice(start + 1)
  const firstNonEmpty = bodyLines.find((line) => line.trim().length > 0) ?? ''
  const indent = firstNonEmpty.match(/^(\s*)/)?.[1].length ?? 0
  return bodyLines.map((line) => (line.length >= indent ? line.slice(indent) : '')).join('\n')
}

/** Parse `location <selector> { ... }` blocks using brace depth (safe with `${VAR}`). */
function parseLocations(nginxSource: string): Map<string, string[]> {
  const locations = new Map<string, string[]>()
  const headerRegex = /^\s*location\s+([^{]+?)\s*\{/gm
  for (const match of nginxSource.matchAll(headerRegex)) {
    const selector = match[1].trim()
    const bodyStart = match.index! + match[0].length
    let depth = 1
    let idx = bodyStart
    while (idx < nginxSource.length && depth > 0) {
      if (nginxSource[idx] === '{') depth++
      else if (nginxSource[idx] === '}') depth--
      idx++
    }
    expect(depth, `Unclosed brace in location ${selector}`).toBe(0)
    const body = nginxSource.slice(bodyStart, idx - 1)
    const directives = body
      .split(/\r?\n/)
      .map((line) => line.trim())
      .filter((line) => line.length > 0 && !line.startsWith('#'))
    locations.set(selector, directives)
  }
  return locations
}

/** Simulate nginx location matching precedence for a normalized request URI. */
function resolveNginxLocation(locations: Map<string, string[]>, uri: string): string | null {
  let longestPrefix: { selector: string; length: number; stopRegex: boolean } | null = null
  const regexLocations: Array<{ selector: string; pattern: RegExp }> = []

  for (const selector of locations.keys()) {
    if (selector.startsWith('= ')) {
      if (uri === selector.slice(2).trim()) return selector
    } else if (selector.startsWith('~* ')) {
      regexLocations.push({ selector, pattern: new RegExp(selector.slice(3).trim(), 'i') })
    } else if (selector.startsWith('~ ')) {
      regexLocations.push({ selector, pattern: new RegExp(selector.slice(2).trim()) })
    } else {
      const stopRegex = selector.startsWith('^~ ')
      const prefix = stopRegex ? selector.slice(3).trim() : selector
      if (uri.startsWith(prefix) && (!longestPrefix || prefix.length > longestPrefix.length)) {
        longestPrefix = { selector, length: prefix.length, stopRegex }
      }
    }
  }

  if (longestPrefix?.stopRegex) return longestPrefix.selector
  for (const { selector, pattern } of regexLocations) {
    if (pattern.test(uri)) return selector
  }
  return longestPrefix?.selector ?? null
}

const SYNC_SELECTOR = '~ ^/api/(plugins/)?connections/[^/]+/(sync|routines/[^/]+/run)/?$'
const OAUTH_CALLBACK_SELECTOR = '= /api/connections/oauth/callback'

describe('nginx proxy configuration for manual connection sync (#2016)', () => {
  const dockerConfig = readFileSync(FRONTEND_NGINX_PATH, 'utf-8')
  const helmConfig = extractHelmNginxTemplate(readFileSync(HELM_NGINX_PATH, 'utf-8'))

  const configs: ReadonlyArray<[string, string]> = [
    ['frontend/default.conf.template', dockerConfig],
    ['charts/securo/templates/frontend/configmap-nginx.yaml', helmConfig],
  ]

  it.each(configs)(
    '%s gives manual sync the same 300s proxy_read_timeout and proxy headers as oauth callback',
    (_name, source) => {
      const locations = parseLocations(source)

      // Plain prefix `/api/` (no `^~`) lets nginx evaluate regex locations like
      // the sync one before falling back to `/api/`.
      expect(locations.has('/api/')).toBe(true)
      expect(locations.has('^~ /api/')).toBe(false)

      const callbackDirectives = locations.get(OAUTH_CALLBACK_SELECTOR)
      const syncDirectives = locations.get(SYNC_SELECTOR)

      expect(callbackDirectives).toBeDefined()
      expect(syncDirectives).toBeDefined()
      expect(syncDirectives).toEqual(callbackDirectives)
      expect(syncDirectives).toContain('proxy_read_timeout 300s;')
      expect(syncDirectives).toContain('resolver ${NGINX_RESOLVER} valid=5s;')
      expect(syncDirectives).toContain('set $upstream ${BACKEND_URL};')
      expect(syncDirectives).toContain('proxy_pass $upstream;')
      expect(syncDirectives).toContain('proxy_set_header Host $host;')
      expect(syncDirectives).toContain('proxy_set_header X-Real-IP $remote_addr;')
      expect(syncDirectives).toContain('proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;')
      expect(syncDirectives).toContain('proxy_set_header X-Forwarded-Proto $scheme;')

      // Verify actual nginx location precedence selects the sync block.
      expect(
        resolveNginxLocation(locations, '/api/connections/123e4567-e89b-12d3-a456-426614174000/sync'),
      ).toBe(SYNC_SELECTOR)
      expect(resolveNginxLocation(locations, '/api/connections/oauth/callback')).toBe(
        OAUTH_CALLBACK_SELECTOR,
      )
      expect(resolveNginxLocation(locations, '/api/connections/sync')).toBe('/api/')
      expect(resolveNginxLocation(locations, '/api/connections/conn-1/sync/extra')).toBe('/api/')
      expect(resolveNginxLocation(locations, '/api/connections/conn-1/settings')).toBe('/api/')
      expect(resolveNginxLocation(locations, '/api/accounts')).toBe('/api/')
      expect(resolveNginxLocation(locations, '/accounts')).toBe('/')
    },
  )

  // A plugin connection's sync and routine wait for the plugin (up to the
  // runner's PLUGINS_CALL_TIMEOUT) and then write what it brought in, so they
  // outlast 60s like a bank sync does.
  it.each(configs)('%s gives plugin connection sync and routine runs the long read timeout', (_name, source) => {
    const locations = parseLocations(source)
    const longWait = (uri: string) => {
      const selector = resolveNginxLocation(locations, uri)
      return selector !== null && (locations.get(selector) ?? []).includes('proxy_read_timeout 300s;')
    }
    const id = '123e4567-e89b-12d3-a456-426614174000'

    expect(longWait(`/api/plugins/connections/${id}/sync`)).toBe(true)
    expect(longWait(`/api/plugins/connections/${id}/sync/`)).toBe(true)
    expect(longWait(`/api/connections/${id}/sync/`)).toBe(true)
    expect(longWait(`/api/plugins/connections/${id}/routines/daily-report/run`)).toBe(true)

    // Everything else under the plugin API keeps the default.
    expect(resolveNginxLocation(locations, `/api/plugins/connections/${id}/values`)).toBe('/api/')
    expect(resolveNginxLocation(locations, `/api/plugins/connections/${id}/routines/daily-report`)).toBe('/api/')
    expect(resolveNginxLocation(locations, `/api/plugins/connections/${id}/sync/extra`)).toBe('/api/')
    expect(resolveNginxLocation(locations, '/api/plugins/catalog')).toBe('/api/')
  })

  it('keeps Docker and Helm nginx location blocks in sync', () => {
    const dockerLocations = parseLocations(dockerConfig)
    const helmLocations = parseLocations(helmConfig)
    expect([...helmLocations.entries()]).toEqual([...dockerLocations.entries()])
  })
})
