/**
 * Which images of a plugin's README and release notes load (ADR 0074, 0105).
 *
 * Only a file of the plugin's own GitHub repository, at the commit the catalog
 * pinned, and always from raw.githubusercontent.com: GitHub gives repository
 * owners no per-visitor log of raw files, so the author can't learn who opened
 * the plugin, and a pinned commit means the image can't change without a new
 * release. Every other image stays a link.
 */

const REPOSITORY = /^https:\/\/github\.com\/([A-Za-z0-9-]+)\/([A-Za-z0-9._-]+)$/
const COMMIT = /^[0-9a-f]{40}$/

/** The raw.githubusercontent.com address an image may load from, or null to show it as a link. */
export function readmeImageSrc(src: unknown, repository: string, commit: string): string | null {
  const repo = REPOSITORY.exec(repository)
  if (!repo || !COMMIT.test(commit) || typeof src !== 'string') return null
  const [, owner, name] = repo
  const ref = src.trim()
  if (!ref || ref.startsWith('#')) return null

  // A path from the repository root ("/docs/a.png") reads as GitHub reads it, not as one on github.com.
  const relative = ref.startsWith('/') && !ref.startsWith('//') ? ref.slice(1) : ref
  let url: URL
  try {
    url = new URL(relative, `https://github.com/${owner}/${name}/blob/${commit}/`)
  } catch {
    return null
  }
  if (url.protocol !== 'https:' || url.username || url.password || url.port) return null

  const parts = url.pathname.split('/').slice(1)
  const sameRepo = (o?: string, n?: string) =>
    o?.toLowerCase() === owner.toLowerCase() && n?.toLowerCase() === name.toLowerCase()

  let file: string[]
  if (url.hostname === 'github.com') {
    // /<owner>/<repo>/blob|raw/<commit>/<path>
    const [o, n, kind, c, ...rest] = parts
    if (!sameRepo(o, n) || (kind !== 'blob' && kind !== 'raw') || c !== commit) return null
    file = rest
  } else if (url.hostname === 'raw.githubusercontent.com') {
    // /<owner>/<repo>/<commit>/<path>
    const [o, n, c, ...rest] = parts
    if (!sameRepo(o, n) || c !== commit) return null
    file = rest
  } else {
    return null
  }
  // An encoded slash or dot segment could step out of the commit once GitHub decodes it.
  if (!file.length || file.some((segment) => !segment || /%2f|%5c|%2e/i.test(segment) || segment === '..')) return null
  return `https://raw.githubusercontent.com/${owner}/${name}/${commit}/${file.join('/')}`
}
