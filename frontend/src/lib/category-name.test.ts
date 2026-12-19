import { describe, expect, it } from 'vitest'

import { isBlankName, isBlankNameError } from './category-name'

describe('isBlankName', () => {
  it.each(['', '   ', '\t\n', '\u200b', ' \ufeff\u200d ', '\u2060', '\u0085', '\u001c\u001f'])(
    'refuses %j, as the API does',
    (name) => {
      expect(isBlankName(name)).toBe(true)
    },
  )

  it.each(['Pets', ' Pets ', '\u200bPets\ufeff', 'a', 'A' + ' '.repeat(16000) + 'B'])('accepts %j', (name) => {
    expect(isBlankName(name)).toBe(false)
  })
})

describe('isBlankNameError', () => {
  const refusal = (msg: string, loc = ['body', 'name']) => ({
    response: { status: 422, data: { detail: [{ loc, msg, type: 'value_error' }] } },
  })

  it('reads the API refusing a blank name', () => {
    expect(isBlankNameError(refusal('Value error, name must not be blank'))).toBe(true)
  })

  it('leaves other refusals alone', () => {
    expect(isBlankNameError(refusal('color must be #rgb or #rrggbb', ['body', 'color']))).toBe(false)
    expect(isBlankNameError({ response: { status: 409, data: { detail: 'taken' } } })).toBe(false)
    expect(isBlankNameError(new Error('network'))).toBe(false)
  })
})
