import { useState, useEffect, useCallback, useRef } from 'react'
import { useTranslation } from 'react-i18next'
import { Button } from '@/components/ui/button'

interface TourStep {
  target: string
  titleKey: string
  descKey: string
}

const STEPS: TourStep[] = [
  { target: '[data-tour="sidebar"]', titleKey: 'onboarding.sidebar', descKey: 'onboarding.sidebarDesc' },
  { target: '[data-tour="nav-dashboard"]', titleKey: 'onboarding.dashboard', descKey: 'onboarding.dashboardDesc' },
  { target: '[data-tour="nav-accounts"]', titleKey: 'onboarding.accounts', descKey: 'onboarding.accountsDesc' },
  { target: '[data-tour="nav-transactions"]', titleKey: 'onboarding.transactions', descKey: 'onboarding.transactionsDesc' },
  { target: '[data-tour="nav-import"]', titleKey: 'onboarding.import', descKey: 'onboarding.importDesc' },
  { target: '[data-tour="nav-categories"]', titleKey: 'onboarding.categories', descKey: 'onboarding.categoriesDesc' },
  { target: '[data-tour="getting-started"]', titleKey: 'onboarding.gettingStarted', descKey: 'onboarding.gettingStartedDesc' },
]

/** The steps whose target is on the screen: a module turned off hides its
 *  sidebar item, and the first steps card only shows on the dashboard. */
function presentSteps(): TourStep[] {
  const present = STEPS.filter((s) => document.querySelector(s.target))
  return present.length > 0 ? present : STEPS.slice(0, 1)
}

interface Props {
  onComplete: () => void
}

export function OnboardingTour({ onComplete }: Props) {
  const { t } = useTranslation()
  const [current, setCurrent] = useState(0)
  const [steps, setSteps] = useState<TourStep[]>(STEPS)
  const [rect, setRect] = useState<DOMRect | null>(null)
  const tooltipRef = useRef<HTMLDivElement>(null)

  const updateRect = useCallback(() => {
    const step = steps[current]
    const el = step && document.querySelector(step.target)
    if (el) {
      // Bring a target below the fold (the first steps card on a short
      // screen) into view before measuring it.
      const box = el.getBoundingClientRect()
      if (box.bottom > window.innerHeight || box.top < 0) {
        el.scrollIntoView?.({ block: 'center' })
        setRect(el.getBoundingClientRect())
      } else {
        setRect(box)
      }
    }
  }, [current, steps])

  useEffect(() => {
    // Small delay to let the sidebar and the dashboard render; the steps are
    // settled then, once.
    const timer = setTimeout(() => setSteps(presentSteps()), 100)
    return () => clearTimeout(timer)
  }, [])

  useEffect(() => {
    // Small delay to let the sidebar render
    const timer = setTimeout(updateRect, 100)
    window.addEventListener('resize', updateRect)
    window.addEventListener('scroll', updateRect, true)
    return () => {
      clearTimeout(timer)
      window.removeEventListener('resize', updateRect)
      window.removeEventListener('scroll', updateRect, true)
    }
  }, [updateRect])

  // The page keeps rendering while the tour runs (the first steps card waits
  // for its data), so each move looks again at which targets are there.
  const move = (delta: 1 | -1) => {
    // The button said "finish" for the list on screen: finish, even if a
    // target appeared since.
    if (delta === 1 && current >= steps.length - 1) {
      onComplete()
      return
    }
    const present = presentSteps()
    const at = present.findIndex((s) => s.target === steps[current]?.target)
    const to = (at === -1 ? current : at) + delta
    setSteps(present)
    if (to >= present.length) onComplete()
    else setCurrent(Math.max(0, to))
  }
  const next = () => move(1)
  const back = () => move(-1)

  const step = steps[Math.min(current, steps.length - 1)]
  const pad = 6

  // Tooltip position: to the right of the target element. A fixed width
  // (never wider than the viewport) so the footer wraps inside the card
  // instead of pushing a long label past its edge (issue #1036).
  const tooltipWidth = Math.min(320, window.innerWidth - 16)
  const tooltipStyle: React.CSSProperties = rect
    ? {
        position: 'fixed',
        top: Math.max(8, Math.min(rect.top, window.innerHeight - 220)),
        left: Math.max(8, rect.right + 16),
        zIndex: 10001,
        width: tooltipWidth,
      }
    : { display: 'none' }

  // If tooltip would go off screen right, put it to the left of the target
  // (right-to-left layouts, where the sidebar is on the right) or below it.
  if (rect && rect.right + 16 + tooltipWidth > window.innerWidth) {
    if (rect.left - 16 - tooltipWidth >= 8) {
      tooltipStyle.left = rect.left - 16 - tooltipWidth
    } else {
      tooltipStyle.left = Math.max(8, Math.min(rect.left, window.innerWidth - tooltipWidth - 8))
      tooltipStyle.top = Math.max(8, Math.min(rect.bottom + 12, window.innerHeight - 220))
    }
  }

  return (
    <>
      {/* Overlay: 4 rectangles around the spotlight */}
      {rect && (
        <div className="fixed inset-0 z-[10000] pointer-events-none">
          {/* Top */}
          <div
            className="absolute bg-black/50 pointer-events-auto transition-all duration-300"
            style={{ top: 0, left: 0, right: 0, height: Math.max(0, rect.top - pad) }}
          />
          {/* Bottom */}
          <div
            className="absolute bg-black/50 pointer-events-auto transition-all duration-300"
            style={{ top: rect.bottom + pad, left: 0, right: 0, bottom: 0 }}
          />
          {/* Left */}
          <div
            className="absolute bg-black/50 pointer-events-auto transition-all duration-300"
            style={{
              top: Math.max(0, rect.top - pad),
              left: 0,
              width: Math.max(0, rect.left - pad),
              height: rect.height + pad * 2,
            }}
          />
          {/* Right */}
          <div
            className="absolute bg-black/50 pointer-events-auto transition-all duration-300"
            style={{
              top: Math.max(0, rect.top - pad),
              left: rect.right + pad,
              right: 0,
              height: rect.height + pad * 2,
            }}
          />
          {/* Spotlight border */}
          <div
            className="absolute rounded-lg ring-2 ring-primary/50 transition-all duration-300"
            style={{
              top: rect.top - pad,
              left: rect.left - pad,
              width: rect.width + pad * 2,
              height: rect.height + pad * 2,
            }}
          />
        </div>
      )}

      {/* Tooltip */}
      <div ref={tooltipRef} style={tooltipStyle} className="pointer-events-auto">
        <div className="bg-popover text-popover-foreground rounded-xl shadow-lg border p-5 space-y-3">
          <div className="flex items-center justify-between">
            <h3 className="font-semibold text-base">{t(step.titleKey)}</h3>
            <span className="text-xs text-muted-foreground tabular-nums">
              {current + 1}/{steps.length}
            </span>
          </div>
          <p className="text-sm text-muted-foreground leading-relaxed">{t(step.descKey)}</p>
          <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
            <Button variant="ghost" size="sm" onClick={onComplete} className="text-muted-foreground">
              {t('onboarding.skip')}
            </Button>
            <div className="ms-auto flex gap-2">
              {current > 0 && (
                <Button variant="outline" size="sm" onClick={back}>
                  {t('onboarding.back')}
                </Button>
              )}
              <Button size="sm" onClick={next}>
                {current === steps.length - 1 ? t('onboarding.finish') : t('onboarding.next')}
              </Button>
            </div>
          </div>
        </div>
      </div>
    </>
  )
}
