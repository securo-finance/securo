import i18n from 'i18next'
import { beforeAll, describe, expect, it } from 'vitest'

import en from '@/locales/en.json'
import ptBR from '@/locales/pt-BR.json'

import { assetErrorMessage } from './asset-error-message'

function apiError(detail: unknown, status = 422): unknown {
  return { response: { status, data: { detail } } }
}

beforeAll(async () => {
  await i18n.init({
    lng: 'en',
    fallbackLng: 'en',
    resources: { en: { translation: en }, 'pt-BR': { translation: ptBR } },
    interpolation: { escapeValue: false },
  })
})

describe('assetErrorMessage', () => {
  it('names the field and the ceiling of a FastAPI list detail', async () => {
    await i18n.changeLanguage('en')
    const error = apiError([
      {
        type: 'value_error',
        loc: ['body', 'amount'],
        msg: 'Value error, amount must be at most 9999999999999.999999',
      },
    ])
    expect(assetErrorMessage(error, 'Error')).toBe(
      'Amount is too large. The most it can be is 9,999,999,999,999.',
    )
  })

  it('reads every bounded field of the create and edit dialogs', async () => {
    await i18n.changeLanguage('en')
    const error = apiError([
      { loc: ['body', 'current_value'], msg: 'Value error, current_value must be at most 9999999999999.99' },
      { loc: ['body', 'purchase_price'], msg: 'Value error, purchase_price must be at most 9999999999999.99' },
      { loc: ['body', 'sell_price'], msg: 'Value error, sell_price must be at most 9999999999999.99' },
    ])
    expect(assetErrorMessage(error, 'Error')).toBe(
      'Current Value is too large. The most it can be is 9,999,999,999,999. '
        + 'Purchase Price is too large. The most it can be is 9,999,999,999,999. '
        + 'Sell Price is too large. The most it can be is 9,999,999,999,999.',
    )
  })

  it('writes the message and the ceiling in the user language', async () => {
    await i18n.changeLanguage('pt-BR')
    const error = apiError([
      { loc: ['body', 'amount'], msg: 'Value error, amount must be at most 9999999999999.999999' },
    ])
    expect(assetErrorMessage(error, 'Erro')).toBe(
      'Valor é grande demais. O máximo permitido é 9.999.999.999.999.',
    )
    await i18n.changeLanguage('en')
  })

  it('reads the bare sentence a service raises', () => {
    expect(assetErrorMessage(apiError('amount must be at most 9999999999999.999999'), 'Error')).toBe(
      'Amount is too large. The most it can be is 9,999,999,999,999.',
    )
  })

  it('keeps other list errors readable instead of a bare status', () => {
    const error = apiError([{ loc: ['body', 'name'], msg: 'Field required' }])
    expect(assetErrorMessage(error, 'Error')).toBe('name: Field required')
  })

  it('returns a string detail as the API wrote it', () => {
    expect(assetErrorMessage(apiError('Asset not found', 404), 'Error')).toBe('Asset not found')
  })

  it('falls back to the status when nothing is readable', () => {
    expect(assetErrorMessage(apiError(undefined, 500), 'Error')).toBe('Error (500)')
    expect(assetErrorMessage(new Error('boom'), 'Error')).toBe('Error')
  })
})
