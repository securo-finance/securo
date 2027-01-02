import { useState, type ReactNode } from 'react'
import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { ImageOff } from 'lucide-react'
import { repositoryLinkLabel } from '@/lib/plugin-format'
import { readmeImageSrc } from '@/lib/plugin-readme-images'

type NodeProps = { children?: ReactNode }

/** An image that is not loaded, or one that failed to: a link to it, named by its alt text. */
function ImageLink({ href, label }: { href?: string; label: string }) {
  // A file of a folder on the server has no address to link to.
  if (!href) {
    return (
      <span className="inline-flex items-center gap-1 rounded border px-1.5 py-0.5 text-xs text-muted-foreground">
        <ImageOff size={12} />
        {label}
      </span>
    )
  }
  return (
    <a
      href={href}
      target="_blank"
      rel="noopener noreferrer nofollow"
      className="inline-flex items-center gap-1 rounded border px-1.5 py-0.5 text-xs text-muted-foreground hover:text-foreground"
    >
      <ImageOff size={12} />
      {label}
    </a>
  )
}

/** An image from the plugin's own repository at the pinned commit; a link again if it doesn't load. */
function ReadmeImage({ src, alt }: { src: string; alt: string }) {
  const [failed, setFailed] = useState(false)
  if (failed) return <ImageLink href={src} label={alt || src} />
  return (
    <img
      src={src}
      alt={alt}
      loading="lazy"
      referrerPolicy="no-referrer"
      onError={() => setFailed(true)}
      className="my-2 inline-block h-auto max-w-full rounded-md border"
    />
  )
}

/** A README's headings, under the page's own title. */
const README_HEADINGS = {
  h1: ({ children }: NodeProps) => <h2 className="mb-2 mt-6 text-lg font-semibold text-foreground">{children}</h2>,
  h2: ({ children }: NodeProps) => (
    <h3 className="mb-2 mt-6 border-b pb-1.5 text-base font-semibold text-foreground">{children}</h3>
  ),
  h3: ({ children }: NodeProps) => <h4 className="mb-1.5 mt-4 text-sm font-semibold text-foreground">{children}</h4>,
  h4: ({ children }: NodeProps) => <h5 className="mb-1 mt-3 text-sm font-semibold text-foreground">{children}</h5>,
}

function NestedHeading({ children }: NodeProps) {
  return <h4 className="mb-2 mt-5 text-[13px] font-medium text-muted-foreground">{children}</h4>
}

function NestedSubheading({ children }: NodeProps) {
  return <h5 className="mb-1.5 mt-4 text-[13px] font-medium text-muted-foreground">{children}</h5>
}

/** The headings inside one release's notes, under its version (an `h3`). */
const NESTED_HEADINGS = { h1: NestedHeading, h2: NestedHeading, h3: NestedSubheading, h4: NestedSubheading }

/**
 * A plugin's README, or the notes of one of its releases (`nested`). Raw HTML
 * is never rendered: a README shows it as text, and release notes leave it
 * out, since GitHub puts comments and `<img>` tags in them. A README's image
 * loads only from the plugin's own GitHub repository at the commit the catalog
 * pinned (ADR 0074); any other, and every one in release notes, is shown as a
 * link, because loading it would tell its host who opened the plugin. Without
 * a `repository` (a folder on the server) a relative link is plain text.
 */
export function PluginReadme({
  markdown,
  repository,
  commit,
  nested = false,
}: {
  markdown: string
  repository: string | null
  commit: string
  nested?: boolean
}) {
  const base = repository ? `${repository}/blob/${commit}/` : undefined
  /** Relative links point into the repository at the pinned commit, not into Securo. */
  const resolve = (href: unknown): string | undefined => {
    if (typeof href !== 'string' || !href) return undefined
    if (href.startsWith('#')) return href
    try {
      const url = new URL(href, base)
      return ['http:', 'https:', 'mailto:'].includes(url.protocol) ? url.toString() : undefined
    } catch {
      return undefined
    }
  }
  return (
    <div className="break-words text-sm leading-relaxed text-foreground/90 [&>:first-child]:mt-0 [&>:last-child]:mb-0">
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        skipHtml={nested}
        components={{
          ...(nested ? NESTED_HEADINGS : README_HEADINGS),
          p: ({ children }: NodeProps) => <p className="my-3">{children}</p>,
          ul: ({ children }: NodeProps) => <ul className="my-3 list-disc space-y-1 ps-5">{children}</ul>,
          ol: ({ children }: NodeProps) => <ol className="my-3 list-decimal space-y-1 ps-5">{children}</ol>,
          li: ({ children }: NodeProps) => <li className="marker:text-muted-foreground/70">{children}</li>,
          strong: ({ children }: NodeProps) => <strong className="font-semibold text-foreground">{children}</strong>,
          blockquote: ({ children }: NodeProps) => (
            <blockquote className="my-3 border-s-2 ps-3 text-muted-foreground">{children}</blockquote>
          ),
          a: ({ href, children }: NodeProps & { href?: string }) => {
            const target = resolve(href)
            if (!target && !repository) return <span>{children}</span>
            return (
              <a href={target} target="_blank" rel="noopener noreferrer nofollow" className="text-primary underline underline-offset-2 hover:opacity-80">
                {/* A bare address, as GitHub's generated notes have on every line. */}
                {(nested && repository && href && children === href && repositoryLinkLabel(href, repository)) || children}
              </a>
            )
          },
          img: ({ src, alt }: { src?: unknown; alt?: string }) => {
            const allowed = nested || !repository ? null : readmeImageSrc(src, repository, commit)
            return allowed ? (
              <ReadmeImage src={allowed} alt={alt ?? ''} />
            ) : (
              <ImageLink href={resolve(src)} label={alt || String(src ?? '')} />
            )
          },
          hr: () => <hr className="my-5 border-border" />,
          code: ({ children, className }: NodeProps & { className?: string }) =>
            className ? (
              <code className={className}>{children}</code>
            ) : (
              <code className="rounded bg-muted px-1 py-0.5 font-mono text-[0.85em]">{children}</code>
            ),
          pre: ({ children }: NodeProps) => (
            <pre className="my-3 overflow-x-auto rounded-lg border bg-muted/50 p-3 font-mono text-xs leading-relaxed">{children}</pre>
          ),
          table: ({ children }: NodeProps) => (
            <div className="my-3 overflow-x-auto rounded-lg border">
              <table className="w-full text-xs">{children}</table>
            </div>
          ),
          th: ({ children }: NodeProps) => <th className="border-b bg-muted/50 px-3 py-1.5 text-start font-medium">{children}</th>,
          td: ({ children }: NodeProps) => <td className="border-b px-3 py-1.5 last:border-b-0">{children}</td>,
        }}
      >
        {markdown}
      </ReactMarkdown>
    </div>
  )
}
