import { describe, expect, it, vi } from 'vitest'
import { randomUUID } from './random-id'

const UUID_V4 = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/

describe('randomUUID', () => {
  it('uses crypto.randomUUID when the browser has it', () => {
    expect(randomUUID()).toMatch(UUID_V4)
  })

  it('falls back to getRandomValues over plain http, where crypto.randomUUID is missing', () => {
    const { crypto } = globalThis
    vi.stubGlobal('crypto', { getRandomValues: crypto.getRandomValues.bind(crypto) })
    try {
      const ids = new Set([randomUUID(), randomUUID()])
      expect(ids.size).toBe(2)
      for (const id of ids) expect(id).toMatch(UUID_V4)
    } finally {
      vi.stubGlobal('crypto', crypto)
    }
  })
})
