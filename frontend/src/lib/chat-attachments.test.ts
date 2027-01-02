import { describe, expect, it, vi } from 'vitest'
import { addAttachments, MAX_CHAT_ATTACHMENT_BYTES } from './chat-attachments'

const file = (name: string, type: string, size = 10) => new File([new Uint8Array(size)], name, { type })

describe('addAttachments', () => {
  it('takes photos and PDFs', () => {
    const { next, problem } = addAttachments([], [file('a.jpg', 'image/jpeg'), file('b.pdf', 'application/pdf')])
    expect(problem).toBeNull()
    expect(next.map((a) => a.kind)).toEqual(['image', 'pdf'])
  })

  it('refuses other kinds, a fourth file and more than 10 MB, keeping what was there', () => {
    const one = addAttachments([], [file('a.jpg', 'image/jpeg')]).next
    expect(addAttachments(one, [file('a.txt', 'text/plain')])).toEqual({ next: one, problem: 'type' })

    const three = addAttachments([], [file('1.png', 'image/png'), file('2.png', 'image/png'), file('3.png', 'image/png')]).next
    expect(addAttachments(three, [file('4.png', 'image/png')]).problem).toBe('count')

    expect(addAttachments([], [file('big.pdf', 'application/pdf', MAX_CHAT_ATTACHMENT_BYTES + 1)]).problem).toBe('size')
  })

  it('attaches files over plain http, where crypto.randomUUID is missing', () => {
    const { crypto } = globalThis
    vi.stubGlobal('crypto', { getRandomValues: crypto.getRandomValues.bind(crypto) })
    try {
      const { next, problem } = addAttachments([], [file('a.png', 'image/png'), file('b.pdf', 'application/pdf')])
      expect(problem).toBeNull()
      expect(next).toHaveLength(2)
      expect(next[0].id).not.toBe(next[1].id)
    } finally {
      vi.stubGlobal('crypto', crypto)
    }
  })
})
