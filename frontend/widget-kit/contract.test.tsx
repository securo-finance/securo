/**
 * What installed plugins count on (ADR 0114). When this fails, a plugin out
 * there may break: add to securo-ui@1 as much as you like, but a change to
 * what is already here, or taking it away, is a securo-ui@2 beside it.
 */
import { readFileSync } from 'node:fs'
import path from 'node:path'
import { render } from '@testing-library/react'
import { expect, it, vi } from 'vitest'
import * as contract from './contract'
import { Drawing } from './draw'
import { READER, library } from './testing'

const read = (name: string) => readFileSync(path.join(import.meta.dirname, name), 'utf8')

it('is what a script may name', () => {
  const parts = Object.entries(contract.PARTS).map(([name, { props = [], events = [] }]) => `${name}: ${[...props, ...events].join(' ')}`.trim())
  expect(parts).toEqual([
    'div:', 'section:', 'span:', 'p:', 'strong:', 'ul:', 'li:', 'h3:', 'h4:',
    'Button: variant size disabled onClick',
    'Label: htmlFor',
    'Input: value placeholder maxLength disabled onChange onBlur onEnter',
    'AmountField: value placeholder maxLength disabled suffix onChange onBlur onEnter',
    'Select: value options placeholder disabled onValueChange',
    'Slider: value min max step disabled onChange',
  ])
  expect([contract.COMMON, contract.STYLES, contract.STYLE_FUNCTIONS, contract.COLORS].map((all) => all.join(' '))).toEqual([
    'id className role dir style',
    'background backgroundColor accentColor color width height',
    'var rgb rgba hsl oklch color-mix linear-gradient conic-gradient calc',
    'background foreground card card-foreground primary primary-foreground secondary secondary-foreground muted muted-foreground accent accent-foreground '
      + 'destructive border input ring chart-muted chart-income chart-expense chart-1 chart-2 chart-3 chart-4 chart-5 chart-6 chart-7 chart-8 chart-9 chart-10 chart-11 chart-12',
  ])
})

it('has the classes a script may use', () => {
  expect([...read('frame.css').matchAll(/^@source inline\("(.*)"\);$/gm)].map(([, classes]) => classes)).toEqual([
    '{,sm:,md:}{block,inline,inline-block,flex,inline-flex,grid,hidden,flex-row,flex-col,flex-wrap,flex-1,flex-none,shrink-0,grow}',
    '{,sm:,md:}{items-start,items-center,items-end,items-baseline,justify-start,justify-center,justify-end,justify-between}',
    '{,sm:,md:}{grid-cols,col-span}-{1,2,3,4,5,6}',
    '{,sm:,md:}{p,px,py,pt,pb,ps,pe,gap,gap-x,gap-y,space-x,space-y}-{0,0.5,1,1.5,2,2.5,3,4,5,6,8}',
    '{m,mt,mb,mx,my,ms,me}-{0,0.5,1,1.5,2,2.5,3,4,5,6,8,auto}',
    '{,sm:,md:}{w,h,min-w,min-h}-{0,1,1.5,2,2.5,3,4,5,6,8,10,12,16,20,24,28,32,40,48,56,64,full,auto}',
    '{,sm:,md:}w-{1/2,1/3,2/3,1/4,3/4}',
    'max-w-{xs,sm,md,lg,xl,full}',
    '{overflow-hidden,overflow-x-auto,truncate,break-words,whitespace-nowrap,whitespace-pre-line,list-none,list-disc,sr-only}',
    '{,sm:,md:}text-{xs,sm,base,lg,xl,2xl,3xl,start,center,end}',
    'font-{normal,medium,semibold,bold,mono}',
    'leading-{none,tight,snug,normal,relaxed}',
    '{tabular-nums,uppercase,italic,tracking-tight,tracking-wide}',
    'text-{foreground,muted-foreground,primary,destructive,emerald-700,amber-700,rose-700}',
    'dark:text-{emerald-400,amber-400,rose-400}',
    'bg-{background,card,muted,accent,primary,destructive}{,/10,/20,/50}',
    'rounded{,-sm,-md,-lg,-xl,-full}',
    'border{,-t,-b,-dashed,-border,-primary,-destructive}',
    'divide-y',
    'opacity-{50,70}',
  ])
})

it("has what a button's looks are called", () => {
  const values = (name: string) => [...read('securo.d.ts').match(new RegExp(`${name}\\?: (('[\\w-]+'( \\| )?)+)`))![1].matchAll(/'([\w-]+)'/g)].map(([, value]) => value)
  const looks = (name: string, all: string[]) => {
    const { container } = render(<Drawing tree={all.map((value, i) => ({ i, c: 'Button', p: { [name]: value }, k: [] }))} />)
    return [...container.children].map((button) => button.className)
  }
  expect(values('variant')).toEqual(['default', 'secondary', 'outline', 'ghost', 'link', 'destructive'])
  expect(values('size')).toEqual(['default', 'xs', 'sm', 'lg', 'icon', 'icon-xs', 'icon-sm', 'icon-lg'])
  // One that Securo's own button lost has the plain look.
  const [none] = looks('variant', ['gone'])
  for (const look of looks('variant', values('variant'))) expect(look).not.toBe(none)
  const [odd] = looks('size', ['gone'])
  for (const look of looks('size', values('size'))) expect(look).not.toBe(odd)
})

it('gives the worker what it says, and no more', async () => {
  const { Securo, tell, listen, sent } = await library()
  expect(contract.LIBRARY).toEqual(['React', 'jsx', 'run', 'start', 'ui', 'useSecuro'])
  expect(Object.keys(Securo).sort()).toEqual([...contract.LIBRARY].sort())
  const given = vi.fn()
  const { React, start, useSecuro } = Securo as unknown as { React: typeof import('react'); start: (view: () => unknown) => void; useSecuro: () => Record<string, unknown> }
  function Look() { given(useSecuro()); return null }
  listen(() => start(() => React.createElement(Look)))
  tell({ data: { value: 1 }, reader: { ...READER, secret: 'no' } })
  await expect.poll(() => sent.length).toBeGreaterThan(0)
  expect(Object.keys(given.mock.lastCall![0]).sort()).toEqual([...contract.READER].sort())
  const { format, parseAmount } = given.mock.lastCall![0] as { format: Record<string, (...args: unknown[]) => string>; parseAmount: (text: string) => number | null }
  expect(Object.keys(format)).toEqual(['currency', 'percent', 'number', 'date'])
  expect([format.currency(1234.5), format.currency(3, 'EUR'), format.percent(12.5), format.percent(12.5, 0), format.number(1234.567), format.number(0.123456, 6)])
    .toEqual(['$1,234.50', '€3.00', '12.50%', '13%', '1234.57', '0.123456'])
  expect(format.date('2026-12-30')).toBe('12/30/2026')
  expect(['1,234.5', '', 'x'].map(parseAmount)).toEqual([1234.5, null, null])
})

it('describes all of it to authors', () => {
  const types = read('securo.d.ts')
  for (const [name, { props = [], events = [] }] of Object.entries(contract.PARTS)) {
    expect(types).toMatch(new RegExp(/^[A-Z]/.test(name) ? `\\b${name}: Part<` : `'${name}'`))
    for (const prop of [...props, ...events]) expect(types).toMatch(new RegExp(`\\b${prop}\\??: `))
  }
  for (const name of [...contract.STYLES, ...contract.READER]) expect(types).toMatch(new RegExp(`\\b${name}\\b`))
  // React has types of its own, and `jsx` is the module after this one.
  const [own] = types.split("declare module 'securo/jsx-runtime'")
  expect([...own.matchAll(/export (?:const|function) (\w+)/g)].map(([, name]) => name).sort())
    .toEqual(contract.LIBRARY.filter((name) => name !== 'React' && name !== 'jsx').sort())
  expect([...types.matchAll(/^ {4}([A-Z]\w+): Part</gm)].map(([, name]) => name).sort())
    .toEqual(Object.keys(contract.PARTS).filter((name) => /^[A-Z]/.test(name)).sort())
})
