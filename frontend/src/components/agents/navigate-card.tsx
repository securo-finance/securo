import { useTranslation } from 'react-i18next'
import { useNavigate } from 'react-router-dom'
import { ArrowUpRight, Compass } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { useOpenPageHandler, type NavigateResult } from '@/lib/agent-navigation'

/** A page the assistant opened or offers: what it shows, and a button to go. */
export function NavigateCard({ data }: { data: NavigateResult }) {
  const { t } = useTranslation()
  const navigate = useNavigate()
  const handler = useOpenPageHandler()
  const open = () => (handler ? handler(data.url) : navigate(data.url))
  return (
    <div className="flex items-center gap-3 rounded-lg border border-border bg-card px-3 py-2" data-testid="navigate-card">
      <Compass className="h-4 w-4 shrink-0 text-primary" />
      <div className="min-w-0 flex-1">
        <p className="truncate text-sm font-medium">{data.label}</p>
        <p className="truncate text-xs text-muted-foreground">{data.title}</p>
      </div>
      <Button size="sm" variant={data.open ? 'ghost' : 'outline'} className="h-7 shrink-0 gap-1 text-xs" onClick={open}>
        {t(data.open ? 'agents.navigate.again' : 'agents.navigate.open')} <ArrowUpRight className="h-3.5 w-3.5" />
      </Button>
    </div>
  )
}
