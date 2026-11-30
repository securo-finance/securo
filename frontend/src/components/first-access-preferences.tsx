import { useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useTheme } from 'next-themes'
import { Globe, Monitor, Moon, Sun } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Label } from '@/components/ui/label'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { useChooseLanguage } from '@/hooks/use-choose-language'
import { resolveSupportedLang, SUPPORTED_LANGS } from '@/lib/i18n'
import { THEME_CHOICES, THEME_LABEL_KEY, themeChoice } from '@/lib/theme-choice'
import { cn } from '@/lib/utils'

const THEME_ICONS = { light: Sun, dark: Moon, system: Monitor } as const

/**
 * The first screen after the first sign-in: confirm the language and theme
 * before the tour. Both preview as they change; continuing keeps the language
 * on the account.
 */
export function FirstAccessPreferences({ onDone }: { onDone: () => void }) {
  const { t, i18n } = useTranslation()
  const { theme, setTheme } = useTheme()
  const chooseLanguage = useChooseLanguage()
  const [saving, setSaving] = useState(false)
  const language = resolveSupportedLang(i18n.resolvedLanguage ?? i18n.language)
  const current = themeChoice(theme)

  const confirm = async () => {
    setSaving(true)
    setTheme(current)
    await chooseLanguage(language, { first_access_confirmed: true })
    onDone()
  }

  return (
    <Dialog open>
      <DialogContent
        showCloseButton={false}
        onEscapeKeyDown={(e) => e.preventDefault()}
        onPointerDownOutside={(e) => e.preventDefault()}
        className="sm:max-w-md"
      >
        <DialogHeader>
          <DialogTitle>{t('onboarding.firstAccessTitle')}</DialogTitle>
          <DialogDescription>{t('onboarding.firstAccessDesc')}</DialogDescription>
        </DialogHeader>
        <div className="space-y-5">
          <div className="space-y-1.5">
            <Label htmlFor="first-access-language" className="flex items-center gap-1.5">
              <Globe size={14} />
              {t('setup.language')}
            </Label>
            <Select value={language} onValueChange={(lng) => void i18n.changeLanguage(lng)}>
              <SelectTrigger id="first-access-language" className="w-full">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {SUPPORTED_LANGS.map(({ code, label }) => (
                  <SelectItem key={code} value={code}>{label}</SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
          <div className="space-y-1.5">
            <Label id="first-access-theme">{t('setup.theme')}</Label>
            <div role="radiogroup" aria-labelledby="first-access-theme" className="grid grid-cols-3 gap-2">
              {THEME_CHOICES.map((choice) => {
                const Icon = THEME_ICONS[choice]
                const selected = current === choice
                return (
                  <button
                    key={choice}
                    type="button"
                    role="radio"
                    aria-checked={selected}
                    onClick={() => setTheme(choice)}
                    className={cn(
                      'flex flex-col items-center gap-1.5 rounded-lg border px-3 py-3 text-sm transition-colors',
                      selected
                        ? 'border-primary bg-primary/10 text-primary'
                        : 'border-border text-muted-foreground hover:text-foreground',
                    )}
                  >
                    <Icon size={16} />
                    {t(THEME_LABEL_KEY[choice])}
                  </button>
                )
              })}
            </div>
          </div>
        </div>
        <DialogFooter>
          <Button onClick={() => void confirm()} disabled={saving}>
            {t('onboarding.firstAccessContinue')}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
