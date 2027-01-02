import i18n from 'i18next'
import { beforeAll, describe, expect, it } from 'vitest'

import de from '@/locales/de.json'
import en from '@/locales/en.json'
import ptBR from '@/locales/pt-BR.json'

import { extractApiError, extractApiErrorAsync } from './api-errors'

const legacyFallback = 'An unexpected error occurred'

function apiError(detail: unknown): unknown {
  return { response: { data: { detail } } }
}

describe('extractApiError', () => {
  it('returns a string detail verbatim', () => {
    expect(extractApiError(apiError('Category is still in use'))).toBe(
      'Category is still in use',
    )
  })

  it('formats FastAPI validation details using the legacy format', () => {
    expect(
      extractApiError(
        apiError([
          { loc: ['body', 'name'], msg: 'Field required' },
          { loc: ['body', 'amount'] },
        ]),
      ),
    ).toBe('name: Field required, amount: invalid')
  })

  it('uses the legacy fallback when detail is missing', () => {
    expect(extractApiError({ response: { data: {} } })).toBe(legacyFallback)
  })

  it('uses the legacy fallback for non-API errors', () => {
    expect(extractApiError(new Error('network failure'))).toBe(legacyFallback)
    expect(extractApiError(null)).toBe(legacyFallback)
  })

  it('preserves an empty string detail', () => {
    expect(extractApiError(apiError(''))).toBe('')
  })

  it('preserves a whitespace-only string detail', () => {
    expect(extractApiError(apiError('   '))).toBe('   ')
  })

  it('uses an explicit fallback when no detail is available', () => {
    expect(extractApiError(new Error('network failure'), 'Localized fallback')).toBe(
      'Localized fallback',
    )
  })
})

describe('extractApiErrorAsync', () => {
  it('decodes FastAPI JSON returned as a Blob', async () => {
    const error = {
      response: {
        data: new Blob([
          JSON.stringify({ detail: [{ loc: ['body', 'file'], msg: 'Invalid ZIP' }] }),
        ]),
      },
    }
    await expect(extractApiErrorAsync(error, 'Fallback')).resolves.toBe(
      'file: Invalid ZIP',
    )
  })

  it('preserves locally-thrown error messages', async () => {
    await expect(
      extractApiErrorAsync(new Error('Choose a backup ZIP first.'), 'Fallback'),
    ).resolves.toBe('Choose a backup ZIP first.')
  })

  it('uses the translated fallback for Axios transport failures', async () => {
    const error = Object.assign(new Error('Network Error'), { isAxiosError: true })
    await expect(extractApiErrorAsync(error, 'Localized fallback')).resolves.toBe(
      'Localized fallback',
    )
  })
})

describe('localized API errors', () => {
  beforeAll(async () => {
    await i18n.init({
      lng: 'en',
      fallbackLng: false,
      resources: {
        de: { translation: de },
        en: { translation: en },
        'pt-BR': { translation: ptBR },
      },
    })
  })

  it.each([
    ['en', 'The amount or date of a synchronized transaction cannot be changed'],
    ['pt-BR', 'Não é possível alterar o valor ou a data de uma transação sincronizada'],
  ])('shows the synchronized amount/date error in %s', async (language, expected) => {
    await i18n.changeLanguage(language)
    const message = 'Cannot change amount or date on a synchronized transaction'

    expect(extractApiError(apiError(message))).toBe(expected)
    expect(extractApiError(apiError({ message }))).toBe(expected)
  })

  it.each([
    ['en', 'This recurring transaction has already ended. Move its end date to turn it back on.'],
    ['pt-BR', 'Esta recorrência já terminou. Mude a data de fim para ativá-la de novo.'],
  ])('shows the ended recurring transaction error in %s', async (language, expected) => {
    await i18n.changeLanguage(language)
    const message = 'This recurring transaction has already ended. Move its end date to turn it back on.'

    expect(extractApiError(apiError(message))).toBe(expected)
  })

  it.each([
    ['en', 'The end date cannot be before the start date.'],
    ['pt-BR', 'A data de fim não pode ser anterior à data de início.'],
  ])('shows the recurring end before start error in %s', async (language, expected) => {
    await i18n.changeLanguage(language)

    expect(extractApiError(apiError('end_date cannot be before start_date'))).toBe(expected)
  })

  it.each([
    ['en', 'Enter a valid http or https endpoint URL'],
    ['pt-BR', 'Informe uma URL de endpoint http ou https válida'],
  ])('shows the invalid connection base URL error in %s', async (language, expected) => {
    await i18n.changeLanguage(language)

    expect(extractApiError(apiError('Enter a valid http or https endpoint URL'))).toBe(expected)
  })

  it.each([
    ['en', 'Category group is still referenced by rules and cannot be deleted. Update or remove those rules first.'],
    ['pt-BR', 'O grupo de categorias ainda é usado por regras e não pode ser excluído. Atualize ou remova essas regras primeiro.'],
  ])('shows the category group referenced by rules error in %s', async (language, expected) => {
    await i18n.changeLanguage(language)

    expect(
      extractApiError(
        apiError(
          'Category group is still referenced by rules and cannot be deleted. Update or remove those rules first.',
        ),
      ),
    ).toBe(expected)
  })

  // The fixed answers that replaced an unexpected error's own text (task 645).
  it.each([
    ['The goal could not be saved. Try again.', 'Não foi possível salvar a meta. Tente de novo.'],
    [
      'The bank provider could not complete the request. Try again in a moment.',
      'O provedor bancário não conseguiu concluir o pedido. Tente de novo em instantes.',
    ],
    ['The sync failed. Try again in a moment.', 'A sincronização falhou. Tente de novo em instantes.'],
  ])('shows the fixed error "%s" in pt-BR', async (message, expected) => {
    await i18n.changeLanguage('pt-BR')

    expect(extractApiError(apiError(message))).toBe(expected)
  })

  // The goal routes' own refusals (#763).
  it.each([
    ['Goal not found', 'Esta meta não existe mais.'],
    ['Linked account not found', 'A conta vinculada não foi encontrada.'],
    ['Linked asset not found', 'O ativo vinculado não foi encontrado.'],
    ['Linked wallet not found', 'A carteira vinculada não foi encontrada.'],
  ])('shows the goal refusal "%s" in pt-BR', async (message, expected) => {
    await i18n.changeLanguage('pt-BR')

    expect(extractApiError(apiError(message))).toBe(expected)
  })

  // A refused undo carries the numbers the user needs to act on, so the
  // sentence comes from the code and the values from the detail, never from
  // the English message the API spelled them into.
  it.each([
    ['en', "This import can't be undone: an entry that stays in the ledger sells 10 units with 4 held. Edit or delete that entry first."],
    ['pt-BR', 'Não é possível desfazer esta importação: um lançamento que permanece vende 10 unidades com 4 em carteira. Edite ou exclua esse lançamento primeiro.'],
  ])('shows why an undo was refused, with its numbers, in %s', async (language, expected) => {
    await i18n.changeLanguage(language)

    expect(extractApiError(apiError({
      code: 'import_undo_oversell',
      message: 'This import cannot be undone (English text the API built)',
      attempted: '10',
      available: '4',
    }))).toBe(expected)
  })

  it.each([
    ['en', '"Household" has other members and no other owner. Make one of them an owner, or remove them, before deleting this user.'],
    ['pt-BR', '"Household" tem outros membros e nenhum outro dono. Torne um deles dono, ou remova-os, antes de excluir este usuário.'],
  ])('shows why a user deletion was refused, with the workspace, in %s', async (language, expected) => {
    await i18n.changeLanguage(language)

    expect(extractApiError(apiError({
      code: 'user_sole_owner',
      message: 'English text the API built',
      workspace: 'Household',
    }))).toBe(expected)
  })

  it.each([
    ['en', "This import can't be undone: the holding left without it is too large to store."],
    ['pt-BR', 'Não é possível desfazer esta importação: a posição que sobra sem ela é grande demais para armazenar.'],
  ])('shows the too-large undo refusal in %s', async (language, expected) => {
    await i18n.changeLanguage(language)

    expect(extractApiError(apiError({
      code: 'import_undo_too_large',
      message: 'This import cannot be undone (English text the API built)',
    }))).toBe(expected)
  })

  // The budget amount bounds come back as a pydantic 422 with the message in
  // `msg`; the toast must show the sentence alone, translated, not the
  // `amount: ...` prefix built for the validation entries nobody translates.
  it.each([
    ['en', 'The budget limit must be at least 0.01.'],
    ['pt-BR', 'O limite do orçamento deve ser de pelo menos 0,01.'],
  ])('shows the budget minimum from a 422 detail in %s', async (language, expected) => {
    await i18n.changeLanguage(language)

    expect(extractApiError(apiError([
      {
        type: 'budget_amount_not_positive',
        loc: ['body', 'amount'],
        msg: 'The budget limit must be at least 0.01',
        ctx: {},
      },
    ]))).toBe(expected)
  })

  it.each([
    ['en', 'The budget limit is too large.'],
    ['pt-BR', 'O limite do orçamento é grande demais.'],
  ])('shows the budget maximum from a 422 detail in %s', async (language, expected) => {
    await i18n.changeLanguage(language)

    expect(extractApiError(apiError([
      {
        type: 'budget_amount_too_large',
        loc: ['body', 'amount'],
        msg: 'The budget limit is too large',
        ctx: {},
      },
    ]))).toBe(expected)
  })

  it.each([
    ['en', 'The budget limit cannot be negative.'],
    ['pt-BR', 'O limite do orçamento não pode ser negativo.'],
  ])('shows the budget negative-limit error in %s', async (language, expected) => {
    await i18n.changeLanguage(language)

    expect(extractApiError(apiError([
      {
        type: 'budget_amount_negative',
        loc: ['body', 'amount'],
        msg: 'The budget limit cannot be negative',
        ctx: {},
      },
    ]))).toBe(expected)
  })

  // A refused amount comes as a 422 list from pydantic ("Value error, ...")
  // or, when the service works it out, as a plain detail (issue #330).
  it.each([
    ['en', 'The converted amount cannot be negative.'],
    ['pt-BR', 'O valor convertido não pode ser negativo.'],
  ])('shows a refused converted amount in %s', async (language, expected) => {
    await i18n.changeLanguage(language)

    expect(extractApiError(apiError([
      {
        loc: ['body', 'amount_primary'],
        msg: 'Value error, amount_primary must be greater than zero',
      },
    ]))).toBe(expected)
    expect(extractApiError(apiError('amount_primary must be greater than zero'))).toBe(expected)
  })

  // The backend answers the same message for a negative rate (never accepted)
  // and for a zero rate next to a real conversion (only a converted amount that
  // rounds to zero allows it), so the text has to refuse the negative outright
  // and give the zero rule as the exception instead of the other way round.
  it.each([
    ['en', 'The exchange rate cannot be negative. A zero rate is only accepted when the converted amount rounds to zero.'],
    ['pt-BR', 'A taxa de câmbio não pode ser negativa. Uma taxa zero só é aceita quando o valor convertido arredonda para zero.'],
  ])('shows a refused exchange rate in %s', async (language, expected) => {
    await i18n.changeLanguage(language)

    expect(extractApiError(apiError([
      {
        loc: ['body', 'fx_rate_used'],
        msg: 'Value error, fx_rate_used must be greater than zero',
      },
    ]))).toBe(expected)
    expect(extractApiError(apiError('fx_rate_used must be greater than zero'))).toBe(expected)
  })

  it('shows a refused amount in pt-BR and keeps an unknown entry as it was', async () => {
    await i18n.changeLanguage('pt-BR')

    expect(extractApiError(apiError([
      { loc: ['body', 'amount'], msg: 'Value error, amount must be at most 9999999999999.99' },
      { loc: ['body', 'date'], msg: 'Input should be a valid date' },
    ]))).toBe('O valor é maior do que o Securo consegue guardar., date: Input should be a valid date')
  })

  // Linking an incoming transaction to a group settlement, refused by the
  // service: the settle dialog must say why in the user's language (#494).
  // The sentence names the settlement being saved as the one that goes over,
  // since the paybacks already there can still be under the credit.
  it.each([
    ['en', 'The paybacks linked to this credit would add up to more than its amount.'],
    ['pt-BR', 'Os acertos vinculados a este crédito passariam do valor dele.'],
  ])('shows why a payback cannot exceed the credit in %s', async (language, expected) => {
    await i18n.changeLanguage(language)

    expect(
      extractApiError(apiError('Settlements linked to this transaction would exceed its amount')),
    ).toBe(expected)
  })

  it('translates the other refusals of a linked transaction', async () => {
    await i18n.changeLanguage('pt-BR')

    expect(extractApiError(apiError('Only the receiver can link their incoming transaction')))
      .toBe('Só quem recebe o dinheiro pode vincular a transação de entrada.')
    expect(extractApiError(
      apiError("Linked transaction must be your own credit in the settlement's currency"),
    )).toBe('Escolha uma transação de entrada sua, na moeda do acerto.')
  })

  it('falls back to the message of a code it does not know', async () => {
    await i18n.changeLanguage('pt-BR')

    expect(extractApiError(apiError({
      code: 'some_future_code',
      message: 'Cannot change amount or date on a synchronized transaction',
    }))).toBe('Não é possível alterar o valor ou a data de uma transação sincronizada')
  })

  // The calendar refuses a month far from today (#598). Its message spells the
  // window in, so the lookup matches the sentence with the number as a slot:
  // moving the limit must not send the toast back to English (#600).
  it.each([
    ['en', 'This month is too far from today.'],
    ['pt-BR', 'Este mês está longe demais de hoje.'],
  ])('shows the calendar month bound in %s', async (language, expected) => {
    await i18n.changeLanguage(language)

    expect(extractApiError(apiError('month must be within 50 years of today'))).toBe(expected)
    expect(extractApiError(apiError('month must be within 25 years of today'))).toBe(expected)
  })

  it('keeps an English message that only looks like the calendar bound', async () => {
    await i18n.changeLanguage('pt-BR')

    expect(extractApiError(apiError('month must be within 50 days of today'))).toBe(
      'month must be within 50 days of today',
    )
  })

  // The pool refuses with 503 when no database connection is free (#1901).
  it.each([
    ['en', 'The instance is at its database connection limit. Try again in a moment.'],
    ['pt-BR', 'A instância atingiu o limite de conexões com o banco de dados. Tente de novo em instantes.'],
  ])('shows the database pool refusal in %s', async (language, expected) => {
    await i18n.changeLanguage(language)

    expect(
      extractApiError(
        apiError('The instance is at its database connection limit. Try again in a moment.'),
      ),
    ).toBe(expected)
  })

  it.each([
    [
      "Adjustment exceeds the account's available balance",
      'O ajuste excede o saldo disponível da conta.',
    ],
    [
      "Initial allocation exceeds the account's available balance",
      'A alocação inicial excede o saldo disponível da conta.',
    ],
    [
      "Pocket assignments exceed the account's available balance",
      'As atribuições a Pockets excedem o saldo disponível da conta.',
    ],
    [
      'Adjustment would make the pocket balance negative',
      'O ajuste deixaria o saldo do Pocket negativo.',
    ],
    [
      'Pocket withdrawal exceeds its reserved balance',
      'A retirada do Pocket excede o saldo reservado.',
    ],
    [
      "Remove this account's pockets before changing it to a credit card",
      'Remova os Pockets desta conta antes de alterá-la para cartão de crédito.',
    ],
    [
      'Remove pocket assignments before ignoring this category',
      'Remova as atribuições a Pockets antes de ignorar esta categoria.',
    ],
    [
      'Only active pockets can receive new reservations',
      'Apenas Pockets ativos podem receber novas reservas.',
    ],
    [
      'Only posted transactions can be assigned to pockets',
      'Apenas transações efetivadas podem ser atribuídas a Pockets.',
    ],
    [
      'Pocket assignments are not supported for installment series',
      'Atribuições a Pockets não são suportadas para séries parceladas.',
    ],
  ])('translates pocket API error "%s" in pt-BR', async (message, expected) => {
    await i18n.changeLanguage('pt-BR')

    expect(extractApiError(apiError(message))).toBe(expected)
  })

  it('translates paired-transfer pocket errors including the nested reason', async () => {
    await i18n.changeLanguage('pt-BR')

    expect(
      extractApiError(
        apiError(
          'Pocket assignments on the paired transfer are invalid: Only posted transactions can be assigned to pockets',
        ),
      ),
    ).toBe(
      'As atribuições a Pockets na transferência pareada são inválidas: Apenas transações efetivadas podem ser atribuídas a Pockets.',
    )
  })

  it('translates zero pocket adjustment 422 validation detail', async () => {
    await i18n.changeLanguage('pt-BR')

    expect(
      extractApiError(
        apiError([{ loc: ['body', 'amount'], msg: 'Value error, amount must not be zero' }]),
      ),
    ).toBe('O valor do ajuste não pode ser zero.')
  })

  it.each([
    ['en', 'Could not restore backup: Remove pocket assignments before ignoring this category.'],
    ['de', 'Backup konnte nicht wiederhergestellt werden: Entferne zuerst alle Pocket-Zuweisungen, bevor du diese Kategorie ignorierst.'],
    ['pt-BR', 'Não foi possível restaurar o backup: Remova as atribuições a Pockets antes de ignorar esta categoria.'],
  ])('unwraps backup restore error and translates the nested reason in %s', async (language, expected) => {
    await i18n.changeLanguage(language)

    expect(
      extractApiError(
        apiError('Could not restore backup: Remove pocket assignments before ignoring this category'),
      ),
    ).toBe(expected)
  })

  it.each([
    ['en', 'Transaction transfer changed; retry this operation', "The transaction's transfer changed. Try again."],
    ['de', 'Transaction transfer changed; retry this operation', 'Die Umbuchung dieser Buchung hat sich geändert. Bitte versuche es erneut.'],
    ['pt-BR', 'Transaction transfer changed; retry this operation', 'A transferência da transação mudou. Tente novamente.'],
    ['en', 'Connection links changed; retry this operation', "The connection's account links changed. Try again."],
    ['de', 'Connection links changed; retry this operation', 'Die Kontoverknüpfungen dieser Verbindung haben sich geändert. Bitte versuche es erneut.'],
    ['pt-BR', 'Connection links changed; retry this operation', 'Os vínculos de contas da conexão mudaram. Tente novamente.'],
    ['en', 'Linked asset must be a property or vehicle in the same workspace', 'Linked asset must be a property or vehicle in the same workspace.'],
    ['de', 'Linked asset must be a property or vehicle in the same workspace', 'Das verknüpfte Asset muss eine Immobilie oder ein Fahrzeug im selben Workspace sein.'],
    ['pt-BR', 'Linked asset must be a property or vehicle in the same workspace', 'O ativo vinculado deve ser um imóvel ou veículo no mesmo workspace.'],
    ['en', 'Only loan accounts can be linked to a property', 'Only loan accounts can be linked to a property or vehicle.'],
    ['pt-BR', 'Only loan accounts can be linked to a property', 'Somente contas de empréstimo podem ser vinculadas a um imóvel ou veículo.'],
    ['pt-BR', 'Pocket allocations can have at most two decimal places', 'Use no máximo duas casas decimais.'],
    ['en', 'A pocket can have at most one opening allocation', 'A pocket can have at most one opening allocation.'],
    ['pt-BR', 'A pocket can have at most one opening allocation', 'Um Pocket pode ter no máximo uma alocação inicial.'],
    ['en', 'Only transaction pocket allocations can reference a transaction', 'Only transaction pocket allocations can reference a transaction.'],
    ['pt-BR', 'Only transaction pocket allocations can reference a transaction', 'Somente alocações de transação de Pocket podem referenciar uma transação.'],
    ['pt-BR', 'Unsupported pocket allocation source', 'Origem de alocação de Pocket não suportada.'],
    ['pt-BR', 'Invalid pocket allocation amount', 'Valor de alocação de Pocket inválido.'],
    ['pt-BR', 'Invalid pocket allocation entry', 'Entrada de alocação de Pocket inválida no backup.'],
    ['pt-BR', 'Duplicate pocket allocation id', 'Identificador de alocação de Pocket duplicado no backup.'],
    ['pt-BR', 'Transaction type must be debit or credit', 'O tipo da transação deve ser débito ou crédito.'],
    ['pt-BR', 'Transaction not found', 'Transação não encontrada.'],
    ['pt-BR', 'Could not restore backup: Backup pocket 123 has no restorable account', 'Não foi possível restaurar o backup: Um Pocket neste backup não possui conta restaurável.'],
    ['pt-BR', 'Could not restore backup: Backup pocket assignment 456 has no restorable transaction', 'Não foi possível restaurar o backup: Uma atribuição de Pocket neste backup não possui transação restaurável.'],
  ])('translates retryable lock error "%s" in %s', async (language, message, expected) => {
    await i18n.changeLanguage(language)

    expect(extractApiError(apiError(message))).toBe(expected)
  })
})
