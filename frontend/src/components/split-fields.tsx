import { useId } from 'react'
import { useTranslation } from 'react-i18next'
import { AlertTriangle } from 'lucide-react'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { MAX_SPLIT_UNITS, parseSplitUnits } from '@/lib/asset-split'

// Units-before → units-after inputs for a split, shared by both transaction
// dialogs.
export function SplitFields({
  oldUnits,
  newUnits,
  onOldUnitsChange,
  onNewUnitsChange,
}: {
  oldUnits: string
  newUnits: string
  onOldUnitsChange: (value: string) => void
  onNewUnitsChange: (value: string) => void
}) {
  const { t } = useTranslation()
  const id = useId()
  const ratio = parseSplitUnits(oldUnits, newUnits)

  return (
    <>
      <div className="space-y-2">
        <div className="grid grid-cols-2 gap-4">
          <div className="space-y-2">
            <Label htmlFor={`${id}-old`}>{t('assets.splitOldUnits')}</Label>
            <Input
              id={`${id}-old`}
              type="number"
              inputMode="numeric"
              step="1"
              min="1"
              max={MAX_SPLIT_UNITS}
              value={oldUnits}
              onChange={(e) => onOldUnitsChange(e.target.value)}
            />
          </div>
          <div className="space-y-2">
            <Label htmlFor={`${id}-new`}>{t('assets.splitNewUnits')}</Label>
            <Input
              id={`${id}-new`}
              type="number"
              inputMode="numeric"
              step="1"
              min="1"
              max={MAX_SPLIT_UNITS}
              value={newUnits}
              onChange={(e) => onNewUnitsChange(e.target.value)}
            />
          </div>
        </div>
        <p className="text-xs text-muted-foreground">{t('assets.splitHint')}</p>
      </div>
      {oldUnits && newUnits && !ratio && (
        <p className="flex items-center gap-1.5 text-xs text-amber-600 dark:text-amber-400">
          <AlertTriangle size={13} className="shrink-0" />
          {t('assets.splitInvalid')}
        </p>
      )}
    </>
  )
}
