import { onlineManager, type QueryClient } from '@tanstack/react-query'
import { isAxiosError } from 'axios'
import type { TFunction } from 'i18next'

import { plugins } from '@/lib/api'
import { invalidatePluginViews } from '@/lib/invalidate-queries'
import type { CustomWidget } from '@/types'

/** What the widget's frame says when its script wants an action run (ADR 0116). */
export interface ActionAsked {
  id: number
  action: string
  /** JSON, or nothing when the script sent more than an action takes. */
  args?: string
  /** Whether it follows something the person just did in the widget. */
  asked: boolean
}
/** `fresh`: the plugin's views were read again first, so the widget gets its new data before the answer (ADR 0118). */
type Answer = ({ result: unknown } | { error: string }) & { fresh?: boolean }

/** How many may wait behind the one under way. Only a script that asks at every step of a slider gets there. */
const MOST_WAITING = 5
/** What the manifest allows as a key. Anything else, such as "..", could make another address of the request's. */
const KEY = /^[a-z0-9][a-z0-9_-]{0,63}$/
/** Seconds a save waits for the plugin's views to be read again. Past that its answer goes without them. */
const FRESH_WITHIN = 10

/** A sentence of Securo's for each way an action ends without an answer. What a plugin refuses has its own words. */
const SENTENCES = {
  failed: 'customWidget.action.failed',
  slow: 'customWidget.action.slow',
  busy: 'customWidget.action.busy',
  updated: 'customWidget.action.updated',
  gone: 'customWidget.action.gone',
  unavailable: 'customWidget.action.unavailable',
  unasked: 'customWidget.action.unasked',
  conflict: 'customWidget.action.conflict',
  full: 'customWidget.action.full',
  forbidden: 'customWidget.action.forbidden',
  unknown: 'customWidget.action.unknown',
}
type Problem = keyof typeof SENTENCES
export const problemText = (problem: Problem, t: TFunction) => t(SENTENCES[problem])

/**
 * Reads the plugin's views again, this widget's among them, and waits until the page has them: after a save, what is
 * on the screen is no longer what is kept. The page hears of new data in a task of its own, so it waits for that too.
 * False when they took too long, a read failed, or the browser is offline (where a read waits, and says nothing): the
 * widget then gets them whenever the page does.
 */
async function freshViews(queryClient: QueryClient, pluginId: string): Promise<boolean> {
  let late = 0
  const read = invalidatePluginViews(queryClient, pluginId, { throwOnError: true }).then(() => onlineManager.isOnline(), () => false)
  const fresh = await Promise.race([read, new Promise<boolean>((done) => { late = window.setTimeout(() => done(false), FRESH_WITHIN * 1000) })])
  clearTimeout(late)
  if (fresh) for (let task = 0; task < 2; task++) await new Promise((done) => setTimeout(done, 0))
  return fresh
}

/** Runs an action where the widget's data came from, whichever workspace the tab shows by then. */
export async function runWidgetAction(widget: CustomWidget, action: string, args: string, t: TFunction, queryClient: QueryClient): Promise<Answer> {
  const saves = widget.saves?.includes(action) ?? false
  try {
    const result = await plugins.runAction(widget, action, JSON.parse(args), saves)
    if (!saves) return { result }
    return { result, fresh: await freshViews(queryClient, widget.plugin_id) }
  } catch (error) {
    const response = isAxiosError(error) ? error.response : undefined
    const { code, message } = response?.data?.detail ?? {}
    if (code === 'plugin_action_refused' && typeof message === 'string') return { error: message }
    // For the plugin's author.
    console.warn(`Widget action ${action}:`, message ?? error)
    const named = String(code).replace('plugin_action_', '')
    // Without a word from Securo itself it is the connection, or the server. After a save, that means it may be done.
    // A save the route's own write gate refused: the reader may no longer change the workspace.
    const problem = Object.hasOwn(SENTENCES, named) ? (named as Problem)
      : !response || response.status >= 500 ? (saves ? 'unknown' : 'unavailable')
      : saves && response.status === 403 ? 'forbidden' : 'failed'
    // What is on the screen is out of date. Read again, it says so and offers the new version.
    if (problem === 'updated' || problem === 'gone') {
      void invalidatePluginViews(queryClient, widget.plugin_id)
      void queryClient.invalidateQueries({ queryKey: ['plugins', 'installed'] })
    }
    // Someone saved meanwhile, it may have been saved, or the reader may no longer save: the widget gets what is kept.
    if (saves && (problem === 'conflict' || problem === 'unknown' || problem === 'forbidden')) {
      return { error: problemText(problem, t), fresh: await freshViews(queryClient, widget.plugin_id) }
    }
    return { error: problemText(problem, t) }
  }
}

/**
 * Runs what one widget asks for one after the other, so that a later answer
 * never comes before an earlier one. When too many wait, the oldest gives way:
 * what someone asked for last is what has to be on the screen in the end.
 */
export function actionLine({ run, reply, say }: {
  run: (action: string, args: string) => Promise<Answer>
  reply: (id: number, answer: Answer) => void
  say: (problem: Problem) => string
}) {
  const waiting: { id: number; action: string; args: string }[] = []
  let busy = false, closed = false
  async function work() {
    busy = true
    for (let next = waiting.shift(); next && !closed; next = waiting.shift()) {
      const answer = await run(next.action, next.args)
      if (!closed) reply(next.id, answer)
    }
    busy = false
  }
  return {
    add({ id, action, args, asked }: ActionAsked) {
      // At once, and never in the line: it would take the place of something the person did ask for.
      if (!asked) return reply(id, { error: say('unasked') })
      if (typeof args !== 'string' || !KEY.test(action)) {
        console.warn(`Widget action ${action}: ${typeof args === 'string' ? 'no such key' : 'it takes at most 64 KB'}`)
        return reply(id, { error: say('failed') })
      }
      if (waiting.length >= MOST_WAITING) reply(waiting.shift()!.id, { error: say('busy') })
      waiting.push({ id, action, args })
      if (!busy) void work()
    },
    /** The widget is gone, or starts again: nobody waits for these any more. */
    close() { closed = true },
  }
}
