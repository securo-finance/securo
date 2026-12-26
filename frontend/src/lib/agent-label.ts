import type { TFunction } from 'i18next'
import type { Agent } from '@/lib/api'

/**
 * How an agent is named to the person: a managed instance's one assistant
 * goes by the app's word for it, in the interface's language (its stored name
 * is the operator's, often English); any other agent by the name it was given.
 */
export function agentLabel(agent: Pick<Agent, 'name' | 'is_managed'>, t: TFunction): string {
  return agent.is_managed ? t('nav.assistant') : agent.name
}
