import { useEffect, useState } from 'react'
import { Link, useNavigate, useSearchParams } from 'react-router-dom'
import { useTranslation } from 'react-i18next'
import { useQuery } from '@tanstack/react-query'
import { toast } from 'sonner'
import type { AxiosError } from 'axios'
import { useAuth } from '@/contexts/auth-context'
import { useWorkspace } from '@/contexts/workspace-context'
import { useLocalAuthEnabled } from '@/hooks/use-local-auth'
import { invitations as invitationsApi } from '@/lib/api'
import { isServerUnreachable } from '@/lib/auth-errors'
import { forgetPendingInvitation, rememberPendingInvitation } from '@/lib/pending-invitation'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Card, CardContent, CardFooter } from '@/components/ui/card'
import { ShellLogo } from '@/components/shell-logo'
import type { InvitationPreview, WorkspaceRole } from '@/types'

const ROLE_KEY: Record<WorkspaceRole, string> = {
  owner: 'workspace.roleOwner',
  editor: 'workspace.roleEditor',
  viewer: 'workspace.roleViewer',
  manager: 'workspace.roleManager',
}

function statusOf(err: unknown): number | undefined {
  return (err as AxiosError)?.response?.status
}

/**
 * Where an invitation link lands (ADR 0062). Outside the protected routes:
 * the person may have no account yet, and the token is the credential. They
 * join only by accepting here, signed in with the address it was sent to or
 * by creating the account for it with a password they choose.
 */
export default function InvitationPage() {
  const { t, i18n } = useTranslation()
  const navigate = useNavigate()
  const [searchParams] = useSearchParams()
  const token = searchParams.get('token') ?? ''
  const { token: session, user, isLoading: sessionLoading, loginWithToken, logout } = useAuth()
  const { refresh, switchWorkspace } = useWorkspace()
  const localAuthEnabled = useLocalAuthEnabled()

  const [password, setPassword] = useState('')
  const [confirmPassword, setConfirmPassword] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)

  // Signed in now: whatever brought the person back here is handled.
  useEffect(() => {
    if (session) forgetPendingInvitation()
  }, [session])

  const previewQuery = useQuery({
    queryKey: ['invitation', token],
    queryFn: () => invitationsApi.preview(token),
    enabled: !!token,
    retry: false,
  })

  const fail = (err: unknown) => {
    const detail = (err as AxiosError<{ detail?: string }>)?.response?.data?.detail
    if (isServerUnreachable(err)) setError(t('auth.serverError'))
    else if (statusOf(err) === 429) setError(t('auth.tooManyAttempts'))
    else if (statusOf(err) === 404) setError(t('invitation.gone'))
    else if (statusOf(err) === 409 && !session) setError(t('invitation.accountExists'))
    else setError(typeof detail === 'string' ? detail : t('auth.serverError'))
  }

  const joined = async (workspaceId: string, workspaceName: string) => {
    await refresh()
    await switchWorkspace(workspaceId)
    toast.success(t('invitation.joined', { workspace: workspaceName }))
    navigate('/', { replace: true })
  }

  const accept = async () => {
    setError('')
    setBusy(true)
    try {
      const workspace = await invitationsApi.accept(token)
      await joined(workspace.id, workspace.name)
    } catch (err) {
      fail(err)
    } finally {
      setBusy(false)
    }
  }

  const createAccount = async (e: React.FormEvent) => {
    e.preventDefault()
    setError('')
    if (password !== confirmPassword) {
      setError(t('auth.passwordMismatch'))
      return
    }
    if (password.length < 8) {
      setError(t('auth.passwordTooShort'))
      return
    }
    if (password.length > 72) {
      setError(t('auth.passwordTooLong'))
      return
    }
    setBusy(true)
    try {
      const result = await invitationsApi.acceptWithNewAccount(token, password, i18n.language)
      loginWithToken(result.access_token)
      toast.success(t('invitation.joined', { workspace: previewQuery.data?.workspace_name ?? '' }))
      navigate('/', { replace: true })
    } catch (err) {
      fail(err)
    } finally {
      setBusy(false)
    }
  }

  const signIn = () => {
    rememberPendingInvitation(token)
    navigate('/login')
  }

  const signOut = () => {
    rememberPendingInvitation(token)
    logout()
    navigate('/login')
  }

  let body: React.ReactNode
  if (!token) {
    body = <Notice tone="error">{t('invitation.missing')}</Notice>
  } else if (previewQuery.isLoading || sessionLoading) {
    body = <Notice>{t('common.loading')}</Notice>
  } else if (previewQuery.isError) {
    body = (
      <Notice tone="error">
        {statusOf(previewQuery.error) === 404 ? t('invitation.gone') : t('auth.serverError')}
      </Notice>
    )
  } else if (previewQuery.data) {
    body = (
      <InvitationBody
        invitation={previewQuery.data}
        error={error}
        busy={busy}
        signedInAs={session ? (user?.email ?? null) : undefined}
        canCreateAccount={localAuthEnabled}
        password={password}
        confirmPassword={confirmPassword}
        onPassword={(value) => {
          setPassword(value)
          setError('')
        }}
        onConfirmPassword={setConfirmPassword}
        onAccept={() => void accept()}
        onCreateAccount={createAccount}
        onSignIn={signIn}
        onSignOut={signOut}
      />
    )
  }

  return (
    <div className="flex flex-col items-center justify-center min-h-screen bg-background px-4">
      <Card className="w-full max-w-[420px] shadow-sm">
        <div className="flex flex-col items-center pt-8 pb-2 px-8">
          <div className="w-11 h-11 rounded-xl bg-primary/10 flex items-center justify-center mb-4">
            <ShellLogo size={22} className="text-primary" />
          </div>
          <h1 className="text-xl font-semibold tracking-tight">{t('invitation.title')}</h1>
        </div>
        {body}
        {!session && (
          <CardFooter className="px-8 pb-8 pt-0">
            <p className="text-sm text-muted-foreground">
              <Link
                to="/login"
                // Like the sign-in button: come back to this invitation after.
                onClick={() => token && rememberPendingInvitation(token)}
                className="text-primary font-medium hover:underline"
              >
                {t('auth.login')}
              </Link>
            </p>
          </CardFooter>
        )}
      </Card>
    </div>
  )
}

function Notice({ children, tone }: { children: React.ReactNode; tone?: 'error' }) {
  return (
    <CardContent className="px-8 pt-4 pb-8">
      <div
        role={tone === 'error' ? 'alert' : 'status'}
        className={
          tone === 'error'
            ? 'p-3 text-sm text-destructive bg-destructive/10 rounded-lg'
            : 'p-3 text-sm bg-muted rounded-lg'
        }
      >
        {children}
      </div>
    </CardContent>
  )
}

interface InvitationBodyProps {
  invitation: InvitationPreview
  error: string
  busy: boolean
  /** The signed-in account's address, or undefined when nobody is signed in. */
  signedInAs: string | null | undefined
  canCreateAccount: boolean
  password: string
  confirmPassword: string
  onPassword: (value: string) => void
  onConfirmPassword: (value: string) => void
  onAccept: () => void
  onCreateAccount: (e: React.FormEvent) => void
  onSignIn: () => void
  onSignOut: () => void
}

function InvitationBody({
  invitation,
  error,
  busy,
  signedInAs,
  canCreateAccount,
  password,
  confirmPassword,
  onPassword,
  onConfirmPassword,
  onAccept,
  onCreateAccount,
  onSignIn,
  onSignOut,
}: InvitationBodyProps) {
  const { t, i18n } = useTranslation()
  const role = t(ROLE_KEY[invitation.role] ?? 'workspace.roleViewer')
  const expires = new Date(invitation.expires_at).toLocaleDateString(i18n.language, {
    day: '2-digit',
    month: 'short',
    year: 'numeric',
  })
  const sameAddress =
    !!signedInAs && signedInAs.toLowerCase() === invitation.email.toLowerCase()

  return (
    <CardContent className="space-y-4 px-8 pt-4 pb-8">
      <div className="space-y-1 text-center">
        <p className="text-sm">
          {invitation.invited_by
            ? t('invitation.summary', {
                inviter: invitation.invited_by,
                workspace: invitation.workspace_name,
                role,
              })
            : t('invitation.summaryNoInviter', {
                workspace: invitation.workspace_name,
                role,
              })}
        </p>
        <p className="text-xs text-muted-foreground">
          {t('invitation.sentTo', { email: invitation.email, date: expires })}
        </p>
      </div>

      {error && (
        <div role="alert" className="p-3 text-sm text-destructive bg-destructive/10 rounded-lg">
          {error}
        </div>
      )}

      {signedInAs !== undefined ? (
        sameAddress ? (
          <Button className="w-full" onClick={onAccept} disabled={busy}>
            {busy ? t('common.loading') : t('invitation.accept')}
          </Button>
        ) : (
          <div className="space-y-3">
            <p className="text-sm text-muted-foreground">
              {t('invitation.otherAccount', {
                current: signedInAs ?? '',
                email: invitation.email,
              })}
            </p>
            <Button variant="outline" className="w-full" onClick={onSignOut}>
              {t('invitation.switchAccount')}
            </Button>
          </div>
        )
      ) : (
        <div className="space-y-4">
          <Button className="w-full" onClick={onSignIn}>
            {t('invitation.signInToAccept')}
          </Button>
          {canCreateAccount && (
            <form onSubmit={onCreateAccount} className="space-y-3 border-t pt-4">
              <p className="text-sm text-muted-foreground">
                {t('invitation.createAccountHint', { email: invitation.email })}
              </p>
              <div className="space-y-1.5">
                <Label htmlFor="invitation-password" className="text-sm">
                  {t('auth.password')}
                </Label>
                <Input
                  id="invitation-password"
                  type="password"
                  value={password}
                  onChange={(e) => onPassword(e.target.value)}
                  autoComplete="new-password"
                  required
                  minLength={8}
                />
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="invitation-confirm-password" className="text-sm">
                  {t('auth.confirmPassword')}
                </Label>
                <Input
                  id="invitation-confirm-password"
                  type="password"
                  value={confirmPassword}
                  onChange={(e) => onConfirmPassword(e.target.value)}
                  autoComplete="new-password"
                  required
                />
              </div>
              <Button type="submit" variant="outline" className="w-full" disabled={busy}>
                {busy ? t('common.loading') : t('invitation.createAccount')}
              </Button>
            </form>
          )}
        </div>
      )}
    </CardContent>
  )
}
