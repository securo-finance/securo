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
import { connections, onboarding as onboardingApi } from '@/lib/api'
import { resolveSupportedLang, SUPPORTED_LANGS } from '@/lib/i18n'
import { cn } from '@/lib/utils'
import type { OnboardingAudience, OnboardingCatalog, UserPreferences } from '@/types'

type Stage = 'name' | 'audience' | 'businessName' | 'intents' | 'branch' | 'thinking' | 'followUp' | 'numbers' | 'finishing'

/** A line of the conversation. Kept as keys, so a language picked midway
 *  rewrites the whole transcript. */
type Line =
  | { from: 'securo'; key?: string; text?: string; params?: Record<string, string> }
  | { from: 'me'; key?: string; text?: string; params?: Record<string, string> }

export type OnboardingDestination = 'dashboard' | 'accounts' | 'import'

export interface OnboardingResult {
  destination: OnboardingDestination
  /** The assistant's opening chat, when it spoke first. */
  greeting?: { agentId: string; conversationId: string }
}

interface Props {
  onDone: (result: OnboardingResult) => void
}

const K = 'onboardingChat'

/**
 * The first screen after the first sign-in, whether the person signed up or
 * the account was opened for them: a short conversation on an empty page.
 * Who it is for, what they want first (up to two), one follow-up question and
 * where their numbers come from, each answered with a tap. When the workspace
 * has the assistant, a sentence in their own words can answer several at once,
 * and the assistant speaks first once it ends.
 */
export function OnboardingConversation({ onDone }: Props) {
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
  const [audience, setAudience] = useState<OnboardingAudience | null>(startsInBusiness ? 'business' : null)
  const [businessName, setBusinessName] = useState('')
  const [intents, setIntents] = useState<string[]>([])
  const [branch, setBranch] = useState<Record<string, string>>({})
  const [source, setSource] = useState<'chips' | 'assistant'>('chips')
  const [freeText, setFreeText] = useState('')
  const [reading, setReading] = useState(false)
  const [followUp, setFollowUp] = useState<{ question: string; suggestions: string[] } | null>(null)
  const [notes, setNotes] = useState<{ question: string; answer: string }[]>([])
  // What a sentence answered before the business name was asked.
  const pendingRead = useRef<{ intents: string[]; branch: Record<string, string> } | null>(null)
  const bottomRef = useRef<HTMLDivElement>(null)
  // Set once the conversation starts ending: an answer from the assistant
  // that lands after it must not bring the questions back.
  const endingRef = useRef(false)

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
    if (!assistant || chosen.length === 0 || !audience) {
      goToNumbers(chosen)
      return
    }
    setStage('thinking')
    try {
      const asked = await onboardingApi.followUp({ audience, intents: chosen, branch: given })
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
    if (!endingRef.current) goToNumbers(chosen)
  }

  const answerFollowUp = (answer: string | null) => {
    if (answer && followUp) {
      setNotes((prev) => [...prev, { question: followUp.question, answer }])
      say({ from: 'me', text: answer })
    } else {
      say({ from: 'me', key: 'skipped' })
    }
    setFollowUp(null)
    goToNumbers(intents)
  }

  const goToNumbers = (chosen: string[]) => {
    const lead = chosen[0] ? `numbers.${chosen[0]}` : 'numbers.default'
    say({ from: 'securo', key: lead })
    setStage('numbers')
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
    localStorage.setItem('onboarding_completed', 'true')
    let greeting: OnboardingResult['greeting']
    try {
      const saved = await onboardingApi.save({
        audience: audience ?? 'personal',
        intents,
        branch,
        notes,
        source,
        ...(audience === 'business' && !startsInBusiness ? { business_name: businessName } : {}),
      })
      if (saved.switched) {
        await refresh()
        await switchWorkspace(saved.workspace_id)
      }
      // The first steps read the answers just saved.
      await queryClient.invalidateQueries({ queryKey: ['onboarding'] })
      if (assistant && intents.length > 0) {
        try {
          const opened = await onboardingApi.greeting()
          greeting = { agentId: opened.agent_id, conversationId: opened.conversation_id }
        } catch {
          // No assistant here, or its model did not answer: the dashboard speaks instead.
        }
      }
    } catch {
      // The answers did not save; the first steps still show, and nothing asks again.
    }
    onDone({ destination, greeting })
  }

  const skipAll = async () => {
    endingRef.current = true
    setStage('finishing')
    await chooseLanguage(language, { first_access_confirmed: true, onboarding_completed: true, getting_started: 'active' })
    localStorage.setItem('onboarding_completed', 'true')
    try {
      await onboardingApi.skip()
    } catch {
      // Nothing to keep; the first steps show either way.
    }
    onDone({ destination: 'dashboard' })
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

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-labelledby="onboarding-title"
      className="fixed inset-0 z-[70] flex flex-col bg-background"
    >
      <header className="flex items-center justify-between gap-2 px-4 py-4 sm:px-5">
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

      <div className="flex-1 overflow-y-auto">
        <ol className="mx-auto flex max-w-xl flex-col gap-3 px-5 pb-6 pt-[8vh]" aria-live="polite">
          {lines.map((line, i) => (
            <li
              key={i}
              className={cn(
                'flex animate-in fade-in slide-in-from-bottom-1 duration-300',
                line.from === 'me' ? 'justify-end' : 'justify-start',
              )}
            >
              {line.from === 'securo' ? (
                <div className="flex max-w-[85%] items-end gap-2">
                  <span className="mb-0.5 flex size-7 shrink-0 items-center justify-center rounded-full bg-primary/10 text-primary">
                    <ShellLogo size={14} />
                  </span>
                  <p className="rounded-2xl rounded-bl-md bg-muted px-4 py-2.5 text-[15px] leading-relaxed">
                    {line.text ?? t(`${K}.${line.key}`, line.params)}
                  </p>
                </div>
              ) : (
                <p className="max-w-[85%] rounded-2xl rounded-br-md bg-primary px-4 py-2.5 text-[15px] leading-relaxed text-primary-foreground">
                  {line.text ?? t(`${K}.${line.key}`, line.params)}
                </p>
              )}
            </li>
          ))}
          {(reading || busy || stage === 'thinking') && (
            <li className="flex items-center gap-2 text-sm text-muted-foreground">
              <Loader2 size={14} className="animate-spin" />
              {t(busy ? `${K}.settingUp` : stage === 'thinking' ? `${K}.thinking` : `${K}.reading`)}
            </li>
          )}
          <div ref={bottomRef} />
        </ol>
      </div>

      <div className="border-t bg-card/60 backdrop-blur">
        <div className="mx-auto max-w-xl space-y-3 px-5 py-4">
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
                    <Chip key={suggestion} onClick={() => answerFollowUp(suggestion)}>{suggestion}</Chip>
                  ))}
                </Chips>
                <Button variant="ghost" size="sm" onClick={() => answerFollowUp(null)}>{t(`${K}.skip`)}</Button>
              </div>
              {freeTextForm}
            </>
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
