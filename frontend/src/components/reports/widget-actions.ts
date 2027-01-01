import type { QueryClient } from '@tanstack/react-query'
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
type Answer = { result: unknown } | { error: string }

/** How many may wait behind the one under way. Only a script that asks at every step of a slider gets there. */
const MOST_WAITING = 5
/** What the manifest allows as a key. Anything else, such as "..", could make another address of the request's. */
const KEY = /^[a-z0-9][a-z0-9_-]{0,63}$/

/** A sentence of Securo's for each way an action ends without an answer. What a plugin refuses has its own words. */
const SENTENCES = {
  failed: 'customWidget.action.failed',
  slow: 'customWidget.action.slow',
  busy: 'customWidget.action.busy',
  updated: 'customWidget.action.updated',
  gone: 'customWidget.action.gone',
  unavailable: 'customWidget.action.unavailable',
  unasked: 'customWidget.action.unasked',
}
type Problem = keyof typeof SENTENCES
export const problemText = (problem: Problem, t: TFunction) => t(SENTENCES[problem])

/** Runs an action where the widget's data came from, whichever workspace the tab shows by then. */
export async function runWidgetAction(widget: CustomWidget, action: string, args: string, t: TFunction, queryClient: QueryClient): Promise<Answer> {
  try {
    return { result: await plugins.runAction(widget, action, JSON.parse(args)) }
  } catch (error) {
    const response = isAxiosError(error) ? error.response : undefined
    const { code, message } = response?.data?.detail ?? {}
    if (code === 'plugin_action_refused' && typeof message === 'string') return { error: message }
    // For the plugin's author.
    console.warn(`Widget action ${action}:`, message ?? error)
    const named = String(code).replace('plugin_action_', '')
    // Without a word from Securo itself it is the connection, or the server.
    const problem = Object.hasOwn(SENTENCES, named) ? (named as Problem) : !response || response.status >= 500 ? 'unavailable' : 'failed'
    // What is on the screen is out of date. Read again, it says so and offers the new version.
    if (problem === 'updated' || problem === 'gone') {
      void invalidatePluginViews(queryClient, widget.plugin_id)
      void queryClient.invalidateQueries({ queryKey: ['plugins', 'installed'] })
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
