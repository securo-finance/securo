/**
 * Hover states for icon-only buttons, one pair for the whole app (ADR 0075):
 * muted at rest; on hover an ordinary action takes the text colour on a light
 * grey, and a destructive one (delete, remove) the theme's destructive red on
 * a light red. Spread with `cn()` next to the button's own size and padding.
 */
export const iconAction =
  'rounded-md text-muted-foreground transition-colors hover:bg-muted hover:text-foreground disabled:opacity-40 disabled:hover:bg-transparent disabled:hover:text-muted-foreground'

export const iconDanger =
  'rounded-md text-muted-foreground transition-colors hover:bg-destructive/10 hover:text-destructive disabled:opacity-40 disabled:hover:bg-transparent disabled:hover:text-muted-foreground'
