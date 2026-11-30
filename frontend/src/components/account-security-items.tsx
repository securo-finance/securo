import { useTranslation } from 'react-i18next'
import {
  Fingerprint,
  HardDriveDownload,
  History,
  KeyRound,
  LockKeyhole,
  ShieldCheck,
} from 'lucide-react'
import {
  DropdownMenuItem,
  DropdownMenuPortal,
  DropdownMenuSub,
  DropdownMenuSubContent,
  DropdownMenuSubTrigger,
} from '@/components/ui/dropdown-menu'

interface AccountSecurityItemsProps {
  /** A hosted instance (ADR 0045). */
  managed: boolean
  localAuthEnabled: boolean
  /** Enrolled factors outlive the switch to OIDC-only. */
  twoFactorEnabled: boolean
  onChangePassword: () => void
  onTwoFactor: () => void
  onPasskeys: () => void
  onBackup: () => void
  onAccessLog: () => void
}

/**
 * The account's sign-in, data and access-log entries of a user menu.
 *
 * Self-hosted they sit flat in the menu. On a hosted instance the sign-in
 * entries and the access log go under "Security and privacy", and the
 * backup reads as the customer's own data export.
 */
export function AccountSecurityItems({
  managed,
  localAuthEnabled,
  twoFactorEnabled,
  onChangePassword,
  onTwoFactor,
  onPasskeys,
  onBackup,
  onAccessLog,
}: AccountSecurityItemsProps) {
  const { t } = useTranslation()

  const signIn = (
    <>
      {localAuthEnabled && (
        <DropdownMenuItem onClick={onChangePassword} className="flex items-center gap-2">
          <KeyRound size={14} />
          {t('auth.changePassword')}
        </DropdownMenuItem>
      )}
      {/* Hiding this would strand a user with a factor and no way to remove
          it, since the product has no recovery codes. */}
      {(localAuthEnabled || twoFactorEnabled) && (
        <DropdownMenuItem onClick={onTwoFactor} className="flex items-center gap-2">
          <ShieldCheck size={14} />
          {t(localAuthEnabled ? 'auth.twoFactorTitle' : 'auth.disable2fa')}
        </DropdownMenuItem>
      )}
      <DropdownMenuItem onClick={onPasskeys} className="flex items-center gap-2">
        <Fingerprint size={14} />
        {t('auth.passkeysTitle')}
      </DropdownMenuItem>
    </>
  )
  const backup = (
    <DropdownMenuItem onClick={onBackup} className="flex items-center gap-2">
      <HardDriveDownload size={14} />
      {t(managed ? 'backup.exportMyData' : 'backup.button')}
    </DropdownMenuItem>
  )
  const accessLog = (
    <DropdownMenuItem onClick={onAccessLog} className="flex items-center gap-2">
      <History size={14} />
      {t('accessLog.title')}
    </DropdownMenuItem>
  )

  if (!managed) {
    return (
      <>
        {signIn}
        {backup}
        {accessLog}
      </>
    )
  }

  return (
    <>
      <DropdownMenuSub>
        <DropdownMenuSubTrigger className="flex items-center gap-2">
          <LockKeyhole size={14} />
          {t('auth.securityAndPrivacy')}
        </DropdownMenuSubTrigger>
        <DropdownMenuPortal>
          <DropdownMenuSubContent className="w-56">
            {signIn}
            {accessLog}
          </DropdownMenuSubContent>
        </DropdownMenuPortal>
      </DropdownMenuSub>
      {backup}
    </>
  )
}
