import { useId } from 'react'
import { ExternalLink } from 'lucide-react'
import { useTranslation } from 'react-i18next'

import { PluginReadme } from '@/components/plugin-readme'
import { relativeDate } from '@/lib/plugin-format'
import type { PluginCatalogEntry, PluginReleaseNotes } from '@/types'

/** What an update brings: the author's notes for every release after the installed one, newest first. */
export function PluginWhatsNew({ plugin, releases }: { plugin: PluginCatalogEntry; releases: PluginReleaseNotes[] }) {
  const { t, i18n } = useTranslation()
  const titleId = useId()
  if (!releases.length) return null
  return (
    <section aria-labelledby={titleId} className="space-y-3">
      <h2 id={titleId} className="text-base font-semibold">
        {t('plugins.detail.whatsNew', { version: plugin.installed_version })}
      </h2>
      <ol className="divide-y rounded-xl border bg-card">
        {releases.map((release) => (
          <li key={release.version} className="px-4 py-4">
            <div className="mb-2 flex flex-wrap items-baseline gap-x-3">
              <h3 className="text-sm font-semibold tabular-nums">
                <a
                  href={`${plugin.repository}/releases/tag/${encodeURIComponent(release.release)}`}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="inline-flex items-center gap-1.5 hover:underline"
                >
                  {release.version}
                  <ExternalLink size={12} className="text-muted-foreground" />
                </a>
              </h3>
              {release.published_at && (
                <span className="text-xs text-muted-foreground">{relativeDate(release.published_at, i18n.language)}</span>
              )}
            </div>
            {release.notes.trim() ? (
              <PluginReadme markdown={release.notes} repository={plugin.repository} commit={plugin.commit} nested />
            ) : (
              <p className="text-sm text-muted-foreground">{t('plugins.detail.noReleaseNotes')}</p>
            )}
          </li>
        ))}
      </ol>
    </section>
  )
}
