import { useEffect, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { ArrowUp, Check, Loader2, Sparkles } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { ShellLogo } from '@/components/shell-logo'
import { useAuth } from '@/contexts/auth-context'
import { useWorkspace } from '@/contexts/workspace-context'
import { useChooseLanguage } from '@/hooks/use-choose-language'
import { connections, onboarding as onboardingApi, workspaces as workspacesApi } from '@/lib/api'
import { extractApiError } from '@/lib/api-errors'
import { resolveSupportedLang, SUPPORTED_LANGS } from '@/lib/i18n'
import { markOnboardingDoneHere } from '@/lib/onboarding-done'
import { cn } from '@/lib/utils'
import type { OnboardingAudience, OnboardingCatalog, UserPreferences } from '@/types'

type Stage =
  | 'name'
  | 'audience'
  | 'businessName'
  | 'intents'
  | 'branch'
  | 'thinking'
  | 'followUp'
  | 'invite'
  | 'inviteEmail'
  | 'numbers'
  | 'finishing'

/** A line of the conversation. Kept as keys, so a language picked midway
 *  rewrites the whole transcript. */
type Line =
  | { from: 'securo'; key?: string; text?: string; params?: Record<string, string>; link?: string }
  | { from: 'me'; key?: string; text?: string; params?: Record<string, string> }

export type OnboardingDestination = 'dashboard' | 'accounts' | 'import'

export interface OnboardingResult {
  destination: OnboardingDestination
  /** The assistant's opening chat, when it spoke first. */
  greeting?: { agentId: string; conversationId: string }
}

interface Props {
  /** The conversation starts handing over to the app: it is still on screen,
   *  moving to where the chat lives, and the app can appear behind it. */
  onLeaving?: (result: OnboardingResult) => void
  onDone: (result: OnboardingResult) => void
}

/** How long the conversation takes to become the chat panel. */
export const ONBOARDING_HANDOVER_MS = 700
/** Time to read the sign-off before the conversation moves. */
const SIGN_OFF_READ_MS = 1600

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms))
const prefersReducedMotion = () =>
  typeof window !== 'undefined' && window.matchMedia?.('(prefers-reduced-motion: reduce)').matches

const K = 'onboardingChat'

/**
 * The first screen after the first sign-in, whether the person signed up or
 * the account was opened for them: a short conversation on an empty page.
 * Who it is for, what they want first (up to two), one follow-up question and
 * where their numbers come from, each answered with a tap. When the workspace
 * has the assistant, a sentence in their own words can answer several at once,
 * and the assistant speaks first once it ends.
 */
export function OnboardingConversation({ onLeaving, onDone }: Props) {
  const { t, i18n } = useTranslation()
  const { user } = useAuth()
  const { current, workspaces, hasModule, refresh, switchWorkspace } = useWorkspace()
  const chooseLanguage = useChooseLanguage()
  const queryClient = useQueryClient()
  const language = resolveSupportedLang(i18n.resolvedLanguage ?? i18n.language)

  const { data: state } = useQuery({ queryKey: ['onboarding'], queryFn: onboardingApi.get, staleTime: Infinity })
  const { data: providers } = useQuery({
    queryKey: ['connections', 'providers'],
    queryFn: connections.getProviders,
    enabled: hasModule('accounts'),
    staleTime: 1000 * 60 * 10,
  })
  const catalog: OnboardingCatalog | undefined = state?.catalog
  const assistant = Boolean(state?.assistant)
  const startsInBusiness = current?.kind === 'business'
  const audiences = (catalog?.audiences ?? []).filter((a) => a !== 'business' || state?.can_open_business)

  // A name the account already has (an operator sends it) is not asked again.
  const knownName = (user?.preferences?.display_name ?? '').trim()
  const [lines, setLines] = useState<Line[]>(() =>
    knownName
      ? [
          { from: 'securo', key: 'helloNamed', params: { name: knownName.split(/\s+/)[0] } },
          { from: 'securo', key: startsInBusiness ? 'askIntentsBusiness' : 'askAudience' },
        ]
      : [
          { from: 'securo', key: 'hello' },
          { from: 'securo', key: 'askName' },
        ],
  )
  const [stage, setStage] = useState<Stage>(knownName ? (startsInBusiness ? 'intents' : 'audience') : 'name')
  const [name, setName] = useState(knownName)
  const [audience, setAudienceState] = useState<OnboardingAudience | null>(startsInBusiness ? 'business' : null)
  // Read by steps that run before the next render (a sentence can answer it
  // and the questions after it at once).
  const audienceRef = useRef<OnboardingAudience | null>(audience)
  const setAudience = (next: OnboardingAudience | null) => {
    audienceRef.current = next
    setAudienceState(next)
  }
  const [businessName, setBusinessName] = useState('')
  const [intents, setIntents] = useState<string[]>([])
  const [branch, setBranch] = useState<Record<string, string>>({})
  const [source, setSource] = useState<'chips' | 'assistant'>('chips')
  const [freeText, setFreeText] = useState('')
  const [reading, setReading] = useState(false)
  // Handing over: to the chat panel (the assistant spoke), or fading out.
  const [leaving, setLeaving] = useState<'chat' | 'fade' | null>(null)
  const [followUp, setFollowUp] = useState<{
    question: string
    suggestions: { label: string; value: string | null }[]
  } | null>(null)
  // People invited from the conversation, and the address being typed.
  const [invited, setInvited] = useState(0)
  const [inviteEmail, setInviteEmail] = useState('')
  const [inviting, setInviting] = useState(false)
  const [copiedLink, setCopiedLink] = useState<string | null>(null)
  const [notes, setNotes] = useState<{ question: string; answer: string; value?: string }[]>([])
  // What a sentence answered before the business name was asked.
  const pendingRead = useRef<{ intents: string[]; branch: Record<string, string> } | null>(null)
  const bottomRef = useRef<HTMLDivElement>(null)
  // Set once the conversation starts ending: an answer from the assistant
  // that lands after it must not bring the questions back.
  const endingRef = useRef(false)

  // First the welcome: the logo and a greeting written letter by letter.
  const [intro, setIntro] = useState(() => !prefersReducedMotion())

  // Securo's lines arrive one at a time, after a moment of typing; the
  // person's own appear at once. Choices wait for the question they answer.
  const [shown, setShown] = useState(() => (prefersReducedMotion() ? lines.length : 0))
  const typing = !intro && shown < lines.length && lines[shown].from === 'securo'
  useEffect(() => {
    if (intro || shown >= lines.length) return
    const next = lines[shown]
    if (next.from === 'me' || prefersReducedMotion()) {
      setShown((n) => n + 1)
      return
    }
    // Longer lines take a little longer, within reason.
    const text = next.text ?? t(`${K}.${next.key}`, next.params)
    const timer = setTimeout(() => setShown((n) => n + 1), Math.min(400 + text.length * 8, 1100))
    return () => clearTimeout(timer)
  }, [intro, shown, lines, t])
  const settled = shown >= lines.length

  useEffect(() => {
    bottomRef.current?.scrollIntoView?.({ behavior: 'smooth', block: 'end' })
  }, [lines, stage, reading])

  const say = (...next: Line[]) => setLines((prev) => [...prev, ...next])
  const intentLabel = (id: string) => t(`${K}.intents.${id}`)
  const answerLabel = (question: string, answer: string) => t(`${K}.answers.${question}.${answer}`)

  const questionsOf = (intent: string | undefined, given: Record<string, string>) =>
    Object.keys((intent && catalog?.branches[intent]) || {}).filter((q) => !(q in given))

  const goToAudience = () => {
    if (startsInBusiness) {
      say({ from: 'securo', key: 'askIntentsBusiness' })
      setStage('intents')
    } else {
      say({ from: 'securo', key: 'askAudience' })
      setStage('audience')
    }
  }

  const goToBranch = (chosen: string[], given: Record<string, string>) => {
    const [question] = questionsOf(chosen[0], given)
    if (question) {
      say({ from: 'securo', key: `questions.${question}` })
      setStage('branch')
    } else {
      void afterQuestions(chosen, given)
    }
  }

  /** With the assistant, at most one question of its own before the numbers,
   *  only when it thinks one would help. */
  const afterQuestions = async (chosen: string[], given: Record<string, string>) => {
    const who = audienceRef.current
    if (!assistant || chosen.length === 0 || !who) {
      goToNumbers(chosen, given)
      return
    }
    setStage('thinking')
    try {
      const asked = await onboardingApi.followUp({ audience: who, intents: chosen, branch: given })
      if (endingRef.current) return
      if (asked.question) {
        setFollowUp({ question: asked.question, suggestions: asked.suggestions })
        say({ from: 'securo', text: asked.question })
        setStage('followUp')
        return
      }
    } catch {
      // A follow-up is a bonus: without one the conversation goes on.
    }
    if (!endingRef.current) goToNumbers(chosen, given)
  }

  /** A suggestion picked keeps the amount it stands for; a written answer is kept as said. */
  const answerFollowUp = (answer: string | null, value?: string | null) => {
    if (answer && followUp) {
      setNotes((prev) => [...prev, { question: followUp.question, answer, ...(value ? { value } : {}) }])
      say({ from: 'me', text: answer })
    } else {
      say({ from: 'me', key: 'skipped' })
    }
    setFollowUp(null)
    goToNumbers(intents)
  }

  /** A couple, or a business where more people spend, are offered to invite
   *  them before the numbers: they share this workspace, each with a login.
   *  Only where the account may (the owner, a seat left). A business that
   *  opens on save is invited into later, from the first steps. */
  const offersInvite = (given: Record<string, string>) =>
    Boolean(state?.can_invite) &&
    invited === 0 &&
    (audienceRef.current === 'couple' ||
      (audienceRef.current === 'business' && startsInBusiness && (given.people === 'few' || given.people === 'many')))

  const goToNumbers = (chosen: string[], given: Record<string, string> = branch) => {
    if (offersInvite(given)) {
      say({ from: 'securo', key: audienceRef.current === 'couple' ? 'invitePartner' : 'inviteTeam' })
      setStage('invite')
      return
    }
    showNumbers(chosen)
  }

  const showNumbers = (chosen: string[]) => {
    const lead = chosen[0] ? `numbers.${chosen[0]}` : 'numbers.default'
    say({ from: 'securo', key: lead })
    setStage('numbers')
  }

  const sendInvite = async () => {
    const email = inviteEmail.trim()
    if (!email || inviting || !current) return
    say({ from: 'me', text: email })
    setInviting(true)
    try {
      const invitation = await workspacesApi.invite(current.id, { email, role: 'editor' })
      setInvited((n) => n + 1)
      setInviteEmail('')
      // Without email on this instance the link comes back, to pass on by hand.
      say(
        invitation.link
          ? { from: 'securo', key: 'inviteLink', params: { email }, link: invitation.link }
          : { from: 'securo', key: 'invited', params: { email } },
      )
      showNumbers(intents)
    } catch (error) {
      say({ from: 'securo', key: 'inviteFailed', params: { reason: extractApiError(error, t('common.error')) } })
    } finally {
      setInviting(false)
    }
  }

  const copyLink = async (link: string) => {
    try {
      await navigator.clipboard.writeText(link)
      setCopiedLink(link)
    } catch {
      // The link stays on screen to copy by hand.
    }
  }

  // --- Answers -------------------------------------------------------------

  const answerName = (skip: boolean) => {
    const typed = name.trim()
    if (skip || !typed) {
      setName('')
      say({ from: 'me', key: 'skipped' }, { from: 'securo', key: 'niceAnon' })
    } else {
      say({ from: 'me', text: typed }, { from: 'securo', key: 'niceNamed', params: { name: typed.split(/\s+/)[0] } })
    }
    goToAudience()
  }

  const answerAudience = (chosen: OnboardingAudience) => {
    setAudience(chosen)
    say({ from: 'me', key: `audiences.${chosen}` })
    // The account already has a business workspace (one opened with it):
    // the answers go there, so there is no name to ask.
    const hasBusiness = workspaces.some(
      (w) => w.kind === 'business' && (w.role === 'owner' || w.role === 'manager') && !w.is_archived,
    )
    if (chosen === 'business' && hasBusiness) {
      continueAfterAudience('business')
      return
    }
    if (chosen === 'business') {
      say({ from: 'securo', key: 'askBusinessName' })
      setBusinessName(t(`${K}.defaultBusinessName`))
      setStage('businessName')
      return
    }
    continueAfterAudience(chosen)
  }

  /** On to the intents, unless a sentence already gave them. */
  const continueAfterAudience = (chosen: OnboardingAudience) => {
    const read = pendingRead.current
    pendingRead.current = null
    if (read && read.intents.length > 0) {
      goToBranch(read.intents, read.branch)
      return
    }
    const key = chosen === 'business' ? 'askIntentsBusiness' : chosen === 'couple' ? 'askIntentsCouple' : 'askIntents'
    say({ from: 'securo', key })
    setStage('intents')
  }

  const answerBusinessName = () => {
    const typed = businessName.trim() || t(`${K}.defaultBusinessName`)
    setBusinessName(typed)
    say({ from: 'me', text: typed })
    continueAfterAudience('business')
  }

  const toggleIntent = (id: string) => {
    setIntents((prev) => {
      if (prev.includes(id)) return prev.filter((i) => i !== id)
      if (prev.length >= (catalog?.max_intents ?? 2)) return [...prev.slice(1), id]
      return [...prev, id]
    })
  }

  const confirmIntents = (chosenIntents: string[] = intents) => {
    if (chosenIntents.length === 0) {
      say({ from: 'me', key: 'skipped' })
      goToNumbers([])
      return
    }
    say({ from: 'me', text: chosenIntents.map(intentLabel).join(' · ') })
    goToBranch(chosenIntents, branch)
  }

  const answerBranch = (question: string, answer: string) => {
    const next = { ...branch, [question]: answer }
    setBranch(next)
    say({ from: 'me', text: answerLabel(question, answer) })
    goToBranch(intents, next)
  }

  const skipBranch = () => {
    say({ from: 'me', key: 'skipped' })
    goToNumbers(intents)
  }

  /** The assistant reads the sentence into the tree's ids, skipping the
   *  questions it answers. Anything it cannot place stays a question. */
  const readFreeText = async () => {
    const text = freeText.trim()
    if (!text || reading) return
    setFreeText('')
    say({ from: 'me', text })
    if (stage === 'followUp') {
      answerFollowUp(text)
      return
    }
    setReading(true)
    try {
      const read = await onboardingApi.interpret(text, audience ?? undefined)
      if (endingRef.current) return
      // Who it is for comes from the sentence when not asked yet; a business
      // only where one may be opened.
      const readAudience =
        audience ??
        (read.audience && audiences.includes(read.audience) ? read.audience : null)
      const chosen = readAudience
        ? (read.intents ?? []).filter((i) => catalog?.intents[readAudience]?.includes(i))
        : []
      if (!readAudience || (audience && chosen.length === 0)) {
        say({ from: 'securo', key: 'notUnderstood' })
        return
      }
      const given = read.branch ?? {}
      setIntents(chosen)
      setBranch(given)
      setSource('assistant')
      // Repeat what was read, answers included, so a wrong guess shows.
      const heard = [
        ...(audience ? [] : [t(`${K}.audiences.${readAudience}`)]),
        ...chosen.map(intentLabel),
        ...Object.entries(given).map(([q, a]) => answerLabel(q, a)),
      ]
      say({ from: 'securo', key: 'understood', params: { intents: heard.join(' · ') } })
      if (!audience) {
        // Answered "who is it for" in passing: go on from there.
        pendingRead.current = { intents: chosen, branch: given }
        setAudience(readAudience)
        const hasBusiness = workspaces.some(
          (w) => w.kind === 'business' && (w.role === 'owner' || w.role === 'manager') && !w.is_archived,
        )
        if (readAudience === 'business' && !hasBusiness) {
          say({ from: 'securo', key: 'askBusinessName' })
          setBusinessName(t(`${K}.defaultBusinessName`))
          setStage('businessName')
          return
        }
        continueAfterAudience(readAudience)
        return
      }
      goToBranch(chosen, given)
    } catch {
      if (!endingRef.current) say({ from: 'securo', key: 'notUnderstood' })
    } finally {
      setReading(false)
    }
  }

  const finish = async (destination: OnboardingDestination) => {
    endingRef.current = true
    say({ from: 'me', key: `numbersChoice.${destination}` })
    setStage('finishing')
    const extra: Partial<UserPreferences> = {
      first_access_confirmed: true,
      onboarding_completed: true,
      getting_started: 'active',
      ...(name.trim() ? { display_name: name.trim() } : {}),
    }
    // The language is kept on the account with the rest, in one save.
    await chooseLanguage(language, extra)
    if (user) markOnboardingDoneHere(user.id)
    let greeting: OnboardingResult['greeting']
    try {
      const saved = await onboardingApi.save({
        audience: audience ?? 'personal',
        intents,
        branch,
        notes,
        invited,
        source,
        ...(audience === 'business' && !startsInBusiness ? { business_name: businessName } : {}),
      })
      if (saved.switched) {
        await refresh()
        await switchWorkspace(saved.workspace_id)
      }
      // The first steps read the answers just saved.
      await queryClient.invalidateQueries({ queryKey: ['onboarding'] })
      if (assistant) {
        // Its last words point at where the assistant lives from now on, and
        // open the chat it hands over to; written here, not by the model.
        const signOff = t(`${K}.signOff`)
        say({ from: 'securo', key: 'signOff' })
        try {
          const [opened] = await Promise.all([
            onboardingApi.greeting(signOff),
            prefersReducedMotion() ? Promise.resolve() : sleep(SIGN_OFF_READ_MS),
          ])
          greeting = { agentId: opened.agent_id, conversationId: opened.conversation_id }
        } catch {
          // No assistant here after all: the dashboard speaks instead.
        }
      }
    } catch {
      // The answers did not save; the first steps still show, and nothing asks again.
    }
    await handOver({ destination, greeting })
  }

  /** Become the chat panel when the assistant spoke, fade out otherwise,
   *  with the app appearing behind either way. */
  const handOver = async (result: OnboardingResult) => {
    setLeaving(result.greeting ? 'chat' : 'fade')
    onLeaving?.(result)
    if (!prefersReducedMotion()) await sleep(result.greeting ? ONBOARDING_HANDOVER_MS : 300)
    onDone(result)
  }

  const skipAll = async () => {
    endingRef.current = true
    setStage('finishing')
    await chooseLanguage(language, { first_access_confirmed: true, onboarding_completed: true, getting_started: 'active' })
    if (user) markOnboardingDoneHere(user.id)
    try {
      await onboardingApi.skip()
    } catch {
      // Nothing to keep; the first steps show either way.
    }
    await handOver({ destination: 'dashboard' })
  }

  // --- Rendering -------------------------------------------------------------

  const offered = audience && catalog ? catalog.intents[audience] : []
  const [openQuestion] = questionsOf(intents[0], branch)
  const bankProviders = hasModule('accounts') && (providers ?? []).some((p) => p.configured)
  const canImport = hasModule('import')
  const busy = stage === 'finishing'

  // With the assistant, any open question also takes a sentence.
  const freeTextForm = assistant ? (
    <form
                  className="relative"
                  onSubmit={(e) => {
                    e.preventDefault()
                    void readFreeText()
                  }}
                >
                  <Sparkles size={14} className="pointer-events-none absolute start-3 top-1/2 -translate-y-1/2 text-primary" />
                  <Input
                    value={freeText}
                    maxLength={500}
                    disabled={reading}
                    aria-label={t(`${K}.freeTextLabel`)}
                    placeholder={t(stage === 'followUp' ? `${K}.followUpPlaceholder` : `${K}.freeTextPlaceholder`)}
                    className="ps-9 pe-11"
                    onChange={(e) => setFreeText(e.target.value)}
                  />
                  <Button
                    type="submit"
                    size="icon"
                    className="absolute end-1 top-1/2 size-7 -translate-y-1/2"
                    aria-label={t(`${K}.send`)}
                    disabled={!freeText.trim() || reading}
                  >
                    <ArrowUp size={14} />
                  </Button>
                </form>
  ) : null

  if (intro) {
    const firstName = knownName.split(/\s+/)[0]
    return (
      <OnboardingIntro
        text={firstName ? t(`${K}.introWelcomeNamed`, { name: firstName }) : t(`${K}.introWelcome`)}
        tagline={t(`${K}.introTagline`)}
        skipLabel={t(`${K}.introSkip`)}
        onDone={() => setIntro(false)}
      />
    )
  }

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-labelledby="onboarding-title"
      className={cn(
        'fixed inset-0 z-[70] transition-[background-color,backdrop-filter,opacity] ease-out motion-reduce:transition-none',
        'animate-in fade-in duration-500 motion-reduce:animate-none',
        leaving ? 'pointer-events-none' : 'bg-background',
        leaving === 'chat' && 'bg-background/40 backdrop-blur-[3px] duration-700',
        leaving === 'fade' && 'opacity-0 duration-300',
      )}
    >
      <header
        className={cn(
          'relative z-10 flex items-center justify-between gap-2 px-4 py-4 transition-opacity duration-300 sm:px-5',
          // The transcript scrolls under it: keep the controls readable.
          'bg-background/85 backdrop-blur supports-[backdrop-filter]:bg-background/70',
          leaving && 'opacity-0',
        )}
      >
        <div className="flex items-center gap-2">
          <ShellLogo size={22} className="text-primary" />
          <h1 id="onboarding-title" className="sr-only text-sm font-semibold sm:not-sr-only">Securo</h1>
        </div>
        <div className="flex items-center gap-2">
          <Select value={language} onValueChange={(lng) => void i18n.changeLanguage(lng)}>
            <SelectTrigger size="sm" className="h-8 w-auto gap-1.5" aria-label={t('setup.language')}>
              <SelectValue />
            </SelectTrigger>
            <SelectContent className="z-[80]">
              {SUPPORTED_LANGS.map(({ code, label }) => (
                <SelectItem key={code} value={code}>{label}</SelectItem>
              ))}
            </SelectContent>
          </Select>
          <Button variant="ghost" size="sm" className="px-2 text-muted-foreground" disabled={busy} onClick={() => void skipAll()}>
            {t(`${K}.skipAll`)}
          </Button>
        </div>
      </header>

      {/* The column the conversation lives in; on the way out it slides to
          where the chat panel opens, at the panel's width. */}
      <div
        data-testid="onboarding-column"
        data-leaving={leaving ?? undefined}
        className={cn(
          'absolute inset-y-0 flex flex-col [--col-w:min(36rem,100%)] [--panel-w:100%] sm:[--panel-w:440px] md:[--panel-w:560px]',
          'transition-[left,width,box-shadow,background-color] duration-700 ease-in-out motion-reduce:transition-none',
          leaving === 'chat' && 'border-s bg-background shadow-xl',
        )}
        style={
          leaving === 'chat'
            ? { left: 'calc(100% - var(--panel-w))', width: 'var(--panel-w)' }
            : { left: 'calc(50% - var(--col-w) / 2)', width: 'var(--col-w)' }
        }
      >
      <div className="flex-1 overflow-y-auto">
        <ol className="flex flex-col gap-3 px-5 pb-6 pt-[calc(4rem+8vh)]" aria-live="polite">
          {lines.slice(0, shown).map((line, i) => (
            <li
              key={i}
              className={cn(
                'flex animate-in fade-in slide-in-from-bottom-1 duration-300',
                line.from === 'me' ? 'justify-end' : 'justify-start',
              )}
            >
              {line.from === 'securo' ? (
                <div className="flex min-w-0 max-w-[85%] items-end gap-2">
                  <span className="mb-0.5 flex size-7 shrink-0 items-center justify-center rounded-full bg-primary/10 text-primary">
                    <ShellLogo size={14} />
                  </span>
                  <div className="min-w-0 rounded-2xl rounded-bl-md bg-muted px-4 py-2.5 text-[15px] leading-relaxed">
                    <p>{line.text ?? t(`${K}.${line.key}`, line.params)}</p>
                    {line.link && (
                      <div className="mt-2 flex items-center gap-2">
                        <code className="min-w-0 flex-1 truncate rounded bg-background px-2 py-1 text-xs">{line.link}</code>
                        <Button size="sm" variant="outline" className="h-7 shrink-0" onClick={() => void copyLink(line.link!)}>
                          {copiedLink === line.link ? t(`${K}.copied`) : t(`${K}.copyLink`)}
                        </Button>
                      </div>
                    )}
                  </div>
                </div>
              ) : (
                <p className="max-w-[85%] rounded-2xl rounded-br-md bg-primary px-4 py-2.5 text-[15px] leading-relaxed text-primary-foreground">
                  {line.text ?? t(`${K}.${line.key}`, line.params)}
                </p>
              )}
            </li>
          ))}
          {typing && (
            <li className="flex items-end gap-2 animate-in fade-in duration-200" aria-label={t(`${K}.typing`)}>
              <span className="mb-0.5 flex size-7 shrink-0 items-center justify-center rounded-full bg-primary/10 text-primary">
                <ShellLogo size={14} />
              </span>
              <span className="flex items-center gap-1 rounded-2xl rounded-bl-md bg-muted px-4 py-3.5">
                {[0, 150, 300].map((delay) => (
                  <span
                    key={delay}
                    className="size-1.5 animate-bounce rounded-full bg-muted-foreground/60 motion-reduce:animate-none"
                    style={{ animationDelay: `${delay}ms` }}
                  />
                ))}
              </span>
            </li>
          )}
          {(reading || busy || stage === 'thinking') && !leaving && settled && (
            <li className="flex items-center gap-2 text-sm text-muted-foreground">
              <Loader2 size={14} className="animate-spin" />
              {t(busy ? `${K}.settingUp` : stage === 'thinking' ? `${K}.thinking` : `${K}.reading`)}
            </li>
          )}
          <div ref={bottomRef} />
        </ol>
      </div>

      <div
        className={cn(
          'border-t bg-card/60 backdrop-blur transition-opacity duration-300',
          (leaving || !settled) && 'pointer-events-none opacity-0',
        )}
        inert={!settled || Boolean(leaving)}
      >
        <div className="space-y-3 px-5 py-4">
          {stage === 'name' && (
            <form
              className="flex flex-wrap gap-2 sm:flex-nowrap"
              onSubmit={(e) => {
                e.preventDefault()
                answerName(false)
              }}
            >
              <Input
                autoFocus
                value={name}
                maxLength={80}
                autoComplete="given-name"
                aria-label={t(`${K}.namePlaceholder`)}
                placeholder={t(`${K}.namePlaceholder`)}
                className="basis-full sm:basis-auto"
                onChange={(e) => setName(e.target.value)}
              />
              <Button type="submit" className="flex-1 sm:flex-none" disabled={!name.trim()}>{t(`${K}.continue`)}</Button>
              <Button type="button" variant="ghost" onClick={() => answerName(true)}>{t(`${K}.skip`)}</Button>
            </form>
          )}

          {stage === 'audience' && (
            <>
              <Chips>
                {audiences.map((a) => (
                  <Chip key={a} onClick={() => answerAudience(a)}>{t(`${K}.audiences.${a}`)}</Chip>
                ))}
              </Chips>
              {freeTextForm}
            </>
          )}

          {stage === 'businessName' && (
            <form
              className="flex gap-2"
              onSubmit={(e) => {
                e.preventDefault()
                answerBusinessName()
              }}
            >
              <Input
                autoFocus
                value={businessName}
                maxLength={100}
                aria-label={t(`${K}.businessNameLabel`)}
                onChange={(e) => setBusinessName(e.target.value)}
              />
              <Button type="submit">{t(`${K}.continue`)}</Button>
            </form>
          )}

          {stage === 'intents' && (
            <>
              <Chips>
                {offered.map((id) => (
                  <Chip key={id} selected={intents.includes(id)} onClick={() => toggleIntent(id)}>
                    {intents.includes(id) && <Check size={14} className="me-1" />}
                    {intentLabel(id)}
                  </Chip>
                ))}
              </Chips>
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="text-xs text-muted-foreground">
                  {t(assistant ? `${K}.pickUpToOrWrite` : `${K}.pickUpTo`, { count: catalog?.max_intents ?? 2 })}
                </span>
                <div className="flex gap-2">
                  <Button variant="ghost" size="sm" onClick={() => { setIntents([]); confirmIntents([]) }}>{t(`${K}.skip`)}</Button>
                  <Button size="sm" disabled={intents.length === 0} onClick={() => confirmIntents()}>{t(`${K}.continue`)}</Button>
                </div>
              </div>
              {freeTextForm}
            </>
          )}

          {stage === 'branch' && openQuestion && (
            <div className="flex flex-wrap items-center justify-between gap-2">
              <Chips>
                {(catalog?.branches[intents[0]]?.[openQuestion] ?? []).map((answer) => (
                  <Chip key={answer} onClick={() => answerBranch(openQuestion, answer)}>
                    {answerLabel(openQuestion, answer)}
                  </Chip>
                ))}
              </Chips>
              <Button variant="ghost" size="sm" onClick={skipBranch}>{t(`${K}.skip`)}</Button>
            </div>
          )}

          {stage === 'followUp' && followUp && (
            <>
              <div className="flex flex-wrap items-center justify-between gap-2">
                <Chips>
                  {followUp.suggestions.map((suggestion) => (
                    <Chip key={suggestion.label} onClick={() => answerFollowUp(suggestion.label, suggestion.value)}>
                      {suggestion.label}
                    </Chip>
                  ))}
                </Chips>
                <Button variant="ghost" size="sm" onClick={() => answerFollowUp(null)}>{t(`${K}.skip`)}</Button>
              </div>
              {freeTextForm}
            </>
          )}

          {stage === 'invite' && (
            <Chips>
              <Chip primary onClick={() => { say({ from: 'me', key: 'inviteNow' }, { from: 'securo', key: 'inviteAskEmail' }); setStage('inviteEmail') }}>
                {t(`${K}.inviteNow`)}
              </Chip>
              <Chip onClick={() => { say({ from: 'me', key: 'inviteLater' }); showNumbers(intents) }}>
                {t(`${K}.inviteLater`)}
              </Chip>
            </Chips>
          )}

          {stage === 'inviteEmail' && (
            <form
              className="flex flex-wrap gap-2 sm:flex-nowrap"
              onSubmit={(e) => {
                e.preventDefault()
                void sendInvite()
              }}
            >
              <Input
                autoFocus
                type="email"
                value={inviteEmail}
                maxLength={320}
                aria-label={t(`${K}.inviteEmailLabel`)}
                placeholder={t(`${K}.inviteEmailLabel`)}
                className="basis-full sm:basis-auto"
                onChange={(e) => setInviteEmail(e.target.value)}
              />
              <Button type="submit" className="flex-1 sm:flex-none" disabled={!inviteEmail.trim() || inviting}>
                {t(`${K}.inviteSend`)}
              </Button>
              <Button type="button" variant="ghost" onClick={() => { say({ from: 'me', key: 'inviteLater' }); showNumbers(intents) }}>
                {t(`${K}.skip`)}
              </Button>
            </form>
          )}

          {stage === 'numbers' && (
            <Chips>
              {bankProviders && <Chip primary onClick={() => void finish('accounts')}>{t(`${K}.numbersChoice.accounts`)}</Chip>}
              {canImport && <Chip primary={!bankProviders} onClick={() => void finish('import')}>{t(`${K}.numbersChoice.import`)}</Chip>}
              <Chip onClick={() => void finish('dashboard')}>{t(`${K}.numbersChoice.dashboard`)}</Chip>
            </Chips>
          )}
        </div>
      </div>
      </div>
    </div>
  )
}

/** The text split into what a reader sees as letters, so an accent or a
 *  combining mark is never shown half written. */
function letters(text: string): string[] {
  if (typeof Intl !== 'undefined' && 'Segmenter' in Intl) {
    return [...new Intl.Segmenter(undefined, { granularity: 'grapheme' }).segment(text)].map((s) => s.segment)
  }
  return Array.from(text)
}

const INTRO_LOGO_MS = 650
const INTRO_LETTER_MS = 70
const INTRO_HOLD_MS = 1300
const INTRO_FADE_MS = 450

/**
 * The very first screen: the logo, large, then the greeting written one
 * letter at a time in the person's language, then out to the conversation.
 * A click or a key skips it.
 */
function OnboardingIntro({
  text,
  tagline,
  skipLabel,
  onDone,
}: {
  text: string
  tagline: string
  skipLabel: string
  onDone: () => void
}) {
  const chars = letters(text)
  const [count, setCount] = useState(0)
  const [leaving, setLeaving] = useState(false)
  const done = useRef(onDone)
  useEffect(() => {
    done.current = onDone
  })

  useEffect(() => {
    const timers: ReturnType<typeof setTimeout>[] = []
    const total = chars.length
    for (let i = 1; i <= total; i++) {
      timers.push(setTimeout(() => setCount(i), INTRO_LOGO_MS + i * INTRO_LETTER_MS))
    }
    const typed = INTRO_LOGO_MS + total * INTRO_LETTER_MS
    timers.push(setTimeout(() => setLeaving(true), typed + INTRO_HOLD_MS))
    timers.push(setTimeout(() => done.current(), typed + INTRO_HOLD_MS + INTRO_FADE_MS))
    return () => timers.forEach(clearTimeout)
    // Runs once: the greeting is fixed for the moment it is shown.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  useEffect(() => {
    const skip = () => done.current()
    window.addEventListener('keydown', skip)
    return () => window.removeEventListener('keydown', skip)
  }, [])

  const typedAll = count >= chars.length
  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label={text}
      onClick={() => done.current()}
      className={cn(
        'fixed inset-0 z-[75] flex cursor-pointer flex-col items-center justify-center bg-background px-6 transition-opacity ease-out',
        leaving && 'opacity-0',
      )}
      style={{ transitionDuration: `${INTRO_FADE_MS}ms` }}
    >
      <div className="pointer-events-none absolute inset-0 bg-[radial-gradient(circle_at_50%_40%,color-mix(in_oklab,var(--primary)_14%,transparent),transparent_60%)]" />
      <ShellLogo
        size={224}
        className="relative size-32 text-primary drop-shadow-[0_12px_32px_color-mix(in_oklab,var(--primary)_30%,transparent)] animate-in fade-in zoom-in-75 duration-700 ease-out sm:size-44 lg:size-56"
      />
      <p
        aria-hidden
        className="relative mt-10 min-h-[1.2em] text-center text-4xl font-semibold tracking-tight sm:text-6xl lg:text-7xl"
      >
        {chars.slice(0, count).join('')}
        <span
          className={cn(
            'ms-0.5 inline-block h-[0.9em] w-[3px] translate-y-[0.1em] rounded-full bg-primary align-baseline',
            typedAll ? 'animate-pulse' : '',
          )}
        />
      </p>
      <p
        aria-hidden
        className={cn(
          'relative mt-4 text-center text-base text-muted-foreground transition-all duration-700 sm:text-lg',
          typedAll ? 'translate-y-0 opacity-100' : 'translate-y-1 opacity-0',
        )}
      >
        {tagline}
      </p>
      <span className="absolute bottom-6 text-xs text-muted-foreground/70">{skipLabel}</span>
    </div>
  )
}

function Chips({ children }: { children: React.ReactNode }) {
  return <div className="flex flex-wrap gap-2">{children}</div>
}

function Chip({
  children,
  onClick,
  selected,
  primary,
}: {
  children: React.ReactNode
  onClick: () => void
  selected?: boolean
  primary?: boolean
}) {
  return (
    <button
      type="button"
      aria-pressed={selected}
      onClick={onClick}
      className={cn(
        'inline-flex items-center rounded-full border px-4 py-2 text-sm font-medium transition-colors',
        primary
          ? 'border-primary bg-primary text-primary-foreground hover:bg-primary/90'
          : selected
            ? 'border-primary bg-primary/10 text-primary'
            : 'border-border bg-background hover:border-primary/50 hover:bg-primary/5',
      )}
    >
      {children}
    </button>
  )
}
