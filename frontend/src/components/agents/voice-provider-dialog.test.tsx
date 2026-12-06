import { fireEvent, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import { renderWithProviders } from '@/test/utils'
import type { LlmConnection } from '@/lib/api'
import { VoiceProviderDialog } from './voice-provider-dialog'

const provider = (kind: string) => ({ id: 'p1', name: 'Home whisper', kind } as unknown as LlmConnection)

describe('VoiceProviderDialog', () => {
  it('asks for the model on a self-hosted provider instead of guessing', () => {
    const onConfirm = vi.fn()
    renderWithProviders(
      <VoiceProviderDialog provider={provider('openai_compatible')} currentModel={null} pending={false} onConfirm={onConfirm} onClose={vi.fn()} />,
    )
    const confirm = screen.getByRole('button', { name: 'Use for voice input' })
    expect(screen.getByLabelText('Transcription model')).toHaveValue('')
    expect(confirm).toBeDisabled()

    fireEvent.change(screen.getByLabelText('Transcription model'), { target: { value: ' Systran/faster-whisper-small ' } })
    fireEvent.click(confirm)
    expect(onConfirm).toHaveBeenCalledWith('Systran/faster-whisper-small')
  })

  it('starts from whisper-1 on OpenAI, and from the saved model when there is one', () => {
    const { unmount } = renderWithProviders(
      <VoiceProviderDialog provider={provider('openai')} currentModel={null} pending={false} onConfirm={vi.fn()} onClose={vi.fn()} />,
    )
    expect(screen.getByLabelText('Transcription model')).toHaveValue('whisper-1')
    unmount()

    renderWithProviders(
      <VoiceProviderDialog provider={provider('openai')} currentModel="gpt-4o-transcribe" pending={false} onConfirm={vi.fn()} onClose={vi.fn()} />,
    )
    expect(screen.getByLabelText('Transcription model')).toHaveValue('gpt-4o-transcribe')
  })
})
