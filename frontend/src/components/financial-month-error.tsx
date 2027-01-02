import { useTranslation } from 'react-i18next'

import { Button } from '@/components/ui/button'

/** Shown where the financial month's dates would be when they could not be loaded. */
export function FinancialMonthError({ onRetry }: { onRetry: () => void }) {
  const { t } = useTranslation()
  return (
    <div role="alert" className="flex flex-wrap items-center gap-3 text-[13px] text-destructive">
      <span>{t('workspace.financialMonthLoadError')}</span>
      <Button type="button" variant="outline" size="sm" onClick={onRetry}>
        {t('common.retry')}
      </Button>
    </div>
  )
}
