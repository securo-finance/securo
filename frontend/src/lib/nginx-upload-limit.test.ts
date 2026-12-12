/// <reference types="node" />
import { readFileSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { describe, expect, it } from 'vitest'

const LIB_DIR = path.dirname(fileURLToPath(import.meta.url))
const REPO_ROOT = path.resolve(LIB_DIR, '../../..')

function readRepoFile(relativePath: string): string {
  return readFileSync(path.join(REPO_ROOT, relativePath), 'utf-8')
}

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

/** Strip comments and blank lines so directive parity can be compared directly. */
function normalizeDirectives(nginxSource: string): string[] {
  return nginxSource
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter((line) => line.length > 0 && !line.startsWith('#'))
}

describe('configurable nginx upload limit (#1259)', () => {
  const dockerTemplate = readRepoFile('frontend/default.conf.template')
  const helmConfigMap = readRepoFile('charts/securo/templates/frontend/configmap-nginx.yaml')
  const helmTemplate = extractHelmNginxTemplate(helmConfigMap)

  it('uses ${NGINX_CLIENT_MAX_BODY_SIZE} in both Docker and Helm nginx templates', () => {
    for (const [name, template] of [
      ['frontend/default.conf.template', dockerTemplate],
      ['charts/securo/templates/frontend/configmap-nginx.yaml', helmTemplate],
    ] as const) {
      const directives = normalizeDirectives(template)
      expect(directives, `${name} should use envsubst placeholder`).toContain(
        'client_max_body_size ${NGINX_CLIENT_MAX_BODY_SIZE};',
      )
      expect(
        directives.some((line) => /^client_max_body_size\s+\d+/.test(line)),
        `${name} must not hardcode client_max_body_size`,
      ).toBe(false)
    }

    // Keep Docker and Helm nginx templates directive-for-directive identical.
    expect(normalizeDirectives(helmTemplate)).toEqual(normalizeDirectives(dockerTemplate))
  })

  it('defaults NGINX_CLIENT_MAX_BODY_SIZE to 30m in the frontend Dockerfile and entrypoint guard', () => {
    const dockerfile = readRepoFile('frontend/Dockerfile')
    expect(dockerfile).toMatch(/^ENV NGINX_CLIENT_MAX_BODY_SIZE=30m$/m)
    expect(dockerfile).toMatch(
      /^COPY --chmod=755 docker-entrypoint\.d\/19-client-max-body-size\.envsh \/docker-entrypoint\.d\/$/m,
    )
    // NGINX_ENVSUBST_FILTER must not exclude NGINX_CLIENT_MAX_BODY_SIZE.
    expect(dockerfile).not.toMatch(/NGINX_ENVSUBST_FILTER/)

    const envsh = readRepoFile('frontend/docker-entrypoint.d/19-client-max-body-size.envsh')
    // Must stay LF-only so /bin/sh on Alpine can source it cleanly.
    expect(envsh.includes('\r')).toBe(false)
    expect(envsh).not.toMatch(/^\s*set\s+-[a-z]*e/m)
    expect(envsh).toContain(': "${NGINX_CLIENT_MAX_BODY_SIZE:=30m}"')
    expect(envsh).toContain('export NGINX_CLIENT_MAX_BODY_SIZE')
  })

  it('passes NGINX_CLIENT_MAX_BODY_SIZE through docker-compose.prod.yml with a 30m default', () => {
    const composeProd = readRepoFile('docker-compose.prod.yml')
    const frontendBlock = composeProd.match(/^ {2}frontend:\r?\n([\s\S]*?)(?=^ {2}\w|(?![\s\S]))/m)
    expect(frontendBlock, 'frontend service block not found in docker-compose.prod.yml').not.toBeNull()
    expect(frontendBlock![1]).toMatch(
      /^\s+NGINX_CLIENT_MAX_BODY_SIZE:\s*\$\{NGINX_CLIENT_MAX_BODY_SIZE:-30m\}\s*$/m,
    )
  })

  it('wires frontend.clientMaxBodySize (default 30m when empty) in the Helm chart', () => {
    const values = readRepoFile('charts/securo/values.yaml')
    const frontendValues = values.match(/^frontend:\r?\n([\s\S]*?)(?=^\w|(?![\s\S]))/m)
    expect(frontendValues, 'frontend block not found in charts/securo/values.yaml').not.toBeNull()
    expect(frontendValues![1]).toMatch(/^\s+clientMaxBodySize:\s*"30m"\s*$/m)

    const deployment = readRepoFile('charts/securo/templates/frontend/deployment.yaml')
    expect(deployment).toMatch(
      /-\s*name:\s*NGINX_CLIENT_MAX_BODY_SIZE\r?\n\s+value:\s*\{\{\s*default\s+"30m"\s+\.Values\.frontend\.clientMaxBodySize\s*\|\s*quote\s*\}\}/,
    )
  })

  it('sets every nginx template variable in the Helm deployment, so an older image still starts', () => {
    const deployment = readRepoFile('charts/securo/templates/frontend/deployment.yaml')
    const variables = new Set(
      [...normalizeDirectives(helmTemplate).join('\n').matchAll(/\$\{(\w+)\}/g)].map((match) => match[1]),
    )
    // The image's entrypoint reads the resolver from /etc/resolv.conf.
    variables.delete('NGINX_RESOLVER')
    expect(variables).toContain('PORT')
    for (const name of variables) {
      expect(deployment, `${name} is not set in the frontend deployment`).toMatch(
        new RegExp(`^\\s+- name: ${name}\\r?$`, 'm'),
      )
    }
  })

  it('documents NGINX_CLIENT_MAX_BODY_SIZE in .env.example with multipart headroom above backend defaults', () => {
    const envExample = readRepoFile('.env.example')
    expect(envExample).toMatch(/^#\s*NGINX_CLIENT_MAX_BODY_SIZE=30m\s*$/m)
    expect(envExample).toContain('STORAGE_MAX_FILE_SIZE_MB')
    expect(envExample).toContain('AGENTS_KNOWLEDGE_MAX_FILE_SIZE_MB')

    const coreConfig = readRepoFile('backend/app/core/config.py')
    const agentConfig = readRepoFile('backend/app/agents/config.py')
    const storageMb = Number(coreConfig.match(/storage_max_file_size_mb:\s*int\s*=\s*(\d+)/)?.[1])
    const docAiMb = Number(coreConfig.match(/document_ai_max_file_size_mb:\s*int\s*=\s*(\d+)/)?.[1])
    const knowledgeMb = Number(agentConfig.match(/knowledge_max_file_size_mb:\s*int\s*=\s*(\d+)/)?.[1])

    expect(storageMb).toBeGreaterThan(0)
    expect(docAiMb).toBeGreaterThan(0)
    expect(knowledgeMb).toBeGreaterThan(0)
    // Strictly below 30m so max-size files plus multipart/form-data overhead never hit HTTP 413.
    expect(Math.max(storageMb, docAiMb, knowledgeMb)).toBeLessThan(30)
  })
})
