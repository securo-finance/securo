import { useTranslation } from 'react-i18next'

import { PluginReadme } from '@/components/plugin-readme'
import { relativeDate } from '@/lib/plugin-format'
import { cn } from '@/lib/utils'
import type { PluginReleaseNotes } from '@/types'

/**
 * A plugin's releases, newest first, with their author's notes: a plain list
 * on the plugin's page, versions beside the notes, or a card each (`cards`)
 * in a dialog, where there's no room for two columns.
 */
export function PluginReleases({
  releases,
  repository,
  commit,
  installedVersion,
  cards = false,
}: {
  releases: PluginReleaseNotes[]
  repository: string
  commit: string
  /** Marked as the one installed, when it's in the list. */
  installedVersion?: string | null
  cards?: boolean
}) {
  const { t, i18n } = useTranslation()
  return (
    <ol className={cards ? 'space-y-3' : 'divide-y'}>
      {releases.map((release) => (
        <li
          key={release.version}
          className={
            cards
              ? 'rounded-xl border bg-card p-4 sm:p-5'
              : 'py-6 first:pt-0 last:pb-0 sm:grid sm:grid-cols-[8rem_minmax(0,1fr)] sm:gap-x-6'
          }
        >
          <div className={cn('flex items-center gap-2.5', !cards && 'sm:flex-col sm:items-start sm:gap-1.5')}>
            <h3 className="text-base font-semibold leading-snug tabular-nums">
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
              <span
                className={cn(
                  'inline-flex h-5 items-center rounded-full bg-emerald-500/10 px-2 text-[11px] font-medium text-emerald-700 dark:text-emerald-400',
                  !cards && 'sm:order-last',
                )}
              >
                {t('plugins.installed')}
              </span>
            )}
            {release.published_at && (
              <span className={cn('ms-auto text-xs text-muted-foreground', !cards && 'sm:ms-0')}>
                {relativeDate(release.published_at, i18n.language)}
              </span>
            )}
          </div>
          <div className={cn('mt-3', !cards && 'sm:mt-0')}>
            {release.notes.trim() ? (
              <PluginReadme markdown={release.notes} repository={repository} commit={commit} nested />
            ) : (
              <p className="text-sm leading-relaxed text-muted-foreground">{t('plugins.detail.noReleaseNotes')}</p>
            )}
          </div>
        </li>
      ))}
    </ol>
  )
}
