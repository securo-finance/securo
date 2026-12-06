import { useTranslation } from 'react-i18next'
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from '@/components/ui/dialog'

/** The banks the guide covers, by the name people know them by. The menu
 *  names quoted in each step stay in Portuguese: that is what the bank shows. */
const GUIDE_BANKS = [
  { key: 'nubank', name: 'Nubank' },
  { key: 'itau', name: 'Itaú' },
  { key: 'bradesco', name: 'Bradesco' },
  { key: 'bb', name: 'Banco do Brasil' },
  { key: 'caixa', name: 'Caixa' },
  { key: 'inter', name: 'Inter' },
  { key: 'santander', name: 'Santander' },
] as const

/**
 * How to save a statement as OFX or CSV, for the people who can't connect
 * their bank and have only the PDF the bank emails. A Brazilian workspace
 * gets the steps in the main Brazilian banks; any other gets the general
 * steps, with no bank names. Opened from the import screen, and by the
 * assistant with /import?guide=1.
 */
export function BankExportGuide({
  open, onOpenChange, brazilian,
}: { open: boolean; onOpenChange: (open: boolean) => void; brazilian: boolean }) {
  const { t } = useTranslation()
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-lg max-h-[85vh] overflow-y-auto">
        <DialogHeader>
          <DialogTitle>{t('bankExportGuide.title')}</DialogTitle>
          <DialogDescription>{t('bankExportGuide.intro')}</DialogDescription>
        </DialogHeader>
        {brazilian ? (
          <>
            <dl className="space-y-3 text-sm">
              {GUIDE_BANKS.map((bank) => (
                <div key={bank.key}>
                  <dt className="font-semibold text-foreground">{bank.name}</dt>
                  <dd className="text-muted-foreground">{t(`bankExportGuide.banks.${bank.key}`)}</dd>
                </div>
              ))}
            </dl>
            <p className="text-xs text-muted-foreground">{t('bankExportGuide.tip')}</p>
          </>
        ) : (
          <p className="text-sm text-muted-foreground">{t('bankExportGuide.generic')}</p>
        )}
      </DialogContent>
    </Dialog>
  )
}
