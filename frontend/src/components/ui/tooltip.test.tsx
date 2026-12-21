import * as React from 'react'
import { describe, expect, it, vi } from 'vitest'
import { render, screen } from '@testing-library/react'

// jsdom lays nothing out, so floating-ui cannot place the hint against the window
// edge here. Record what the content is given instead: the collision padding is
// what keeps a hint near the edge (the dashboard widget buttons) inside it.
const contentProps = vi.hoisted(() => [] as Array<Record<string, unknown>>)

vi.mock('radix-ui', async (importOriginal) => {
  const actual = await importOriginal<typeof import('radix-ui')>()
  const Content = React.forwardRef<HTMLDivElement, React.ComponentProps<typeof actual.Tooltip.Content>>(
    (props, ref) => {
      contentProps.push(props as Record<string, unknown>)
      return <actual.Tooltip.Content ref={ref} {...props} />
    },
  )
  return { ...actual, Tooltip: { ...actual.Tooltip, Content } }
})

import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from '@/components/ui/tooltip'

function renderOpen(content: React.ReactElement) {
  contentProps.length = 0
  render(
    <TooltipProvider>
      <Tooltip open>
        <TooltipTrigger>Remove</TooltipTrigger>
        {content}
      </Tooltip>
    </TooltipProvider>,
  )
}

describe('TooltipContent', () => {
  it('keeps the hint 8px inside the window edge by default', () => {
    renderOpen(<TooltipContent>Remove this widget</TooltipContent>)
    expect(screen.getByRole('tooltip')).toHaveTextContent('Remove this widget')
    expect(contentProps.at(-1)).toMatchObject({ collisionPadding: 8, sideOffset: 6 })
  })

  it('lets a caller choose its own padding', () => {
    renderOpen(<TooltipContent collisionPadding={16}>Width</TooltipContent>)
    expect(contentProps.at(-1)).toMatchObject({ collisionPadding: 16 })
  })
})
