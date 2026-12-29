import { useTranslation } from 'react-i18next'

import { PluginReadme } from '@/components/plugin-readme'
import { relativeDate } from '@/lib/plugin-format'
import type { PluginReleaseNotes } from '@/types'

/** A plugin's releases, newest first: a card each, with its author's notes. */
export function PluginReleases({
  releases,
  repository,
  commit,
  installedVersion,
}: {
  releases: PluginReleaseNotes[]
  repository: string
  commit: string
  /** Marked as the one installed, when it's in the list. */
  installedVersion?: string | null
}) {
  const { t, i18n } = useTranslation()
  return (
    <ol className="space-y-3">
      {releases.map((release) => (
        <li key={release.version} className="rounded-xl border bg-card p-4 sm:p-5">
          <div className="flex items-center gap-2.5">
            <h3 className="text-base font-semibold leading-none tabular-nums">
              <a
                href={`${repository}/releases/tag/${encodeURIComponent(release.release)}`}
                target="_blank"
                rel="noopener noreferrer"
                className="underline-offset-4 hover:underline"
              >
                {release.version}
              </a>
            </h3>
            {release.version === installedVersion && (
              <span className="inline-flex h-5 items-center rounded-full bg-emerald-500/10 px-2 text-[11px] font-medium text-emerald-700 dark:text-emerald-400">
                {t('plugins.installed')}
              </span>
            )}
            {release.published_at && (
              <span className="ms-auto text-xs text-muted-foreground">{relativeDate(release.published_at, i18n.language)}</span>
            )}
          </div>
          <div className="mt-4">
            {release.notes.trim() ? (
              <PluginReadme markdown={release.notes} repository={repository} commit={commit} nested />
            ) : (
              <p className="text-sm text-muted-foreground">{t('plugins.detail.noReleaseNotes')}</p>
            )}
          </div>
        </li>
      ))}
    </ol>
  )
}
