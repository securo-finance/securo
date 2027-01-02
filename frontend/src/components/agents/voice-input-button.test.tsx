import { act, fireEvent, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { renderWithProviders } from '@/test/utils'

const { transcribe } = vi.hoisted(() => ({ transcribe: vi.fn() }))
vi.mock('@/lib/api', () => ({ agents: { transcribe } }))

import { VoiceInputButton } from './voice-input-button'

class FakeRecorder {
  static isTypeSupported = (type: string) => type === 'audio/webm;codecs=opus'
  static last: FakeRecorder | null = null
  state: 'inactive' | 'recording' = 'inactive'
  mimeType: string
  ondataavailable: ((e: { data: Blob }) => void) | null = null
  onstop: (() => void) | null = null
  constructor(_stream: MediaStream, opts?: { mimeType?: string }) {
    this.mimeType = opts?.mimeType ?? ''
    FakeRecorder.last = this
  }
  start() {
    this.state = 'recording'
  }
  stop() {
    this.state = 'inactive'
    this.ondataavailable?.({ data: new Blob(['voice'], { type: this.mimeType }) })
    this.onstop?.()
  }
}

const stopTrack = vi.fn()
const getUserMedia = vi.fn()

describe('VoiceInputButton', () => {
  beforeEach(() => {
    transcribe.mockReset()
    stopTrack.mockReset()
    getUserMedia.mockReset().mockResolvedValue({ getTracks: () => [{ stop: stopTrack }] })
    vi.stubGlobal('MediaRecorder', FakeRecorder)
    Object.defineProperty(navigator, 'mediaDevices', { value: { getUserMedia }, configurable: true })
  })
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('records, transcribes and hands back the text', async () => {
    transcribe.mockResolvedValue({ text: 'how much did I spend on groceries?' })
    const onText = vi.fn()
    const onError = vi.fn()
    renderWithProviders(<VoiceInputButton onText={onText} onError={onError} />)

    fireEvent.click(screen.getByRole('button', { name: 'Speak your message' }))
    const stop = await screen.findByRole('button', { name: 'Stop and transcribe' })
    expect(stop).toHaveTextContent('0:00')

    await act(async () => {
      fireEvent.click(stop)
    })
    await waitFor(() => expect(onText).toHaveBeenCalledWith('how much did I spend on groceries?'))

    // Only the clip: the interface language is no hint of the spoken one.
    expect(transcribe.mock.calls[0]).toHaveLength(1)
    expect((transcribe.mock.calls[0][0] as Blob).type).toBe('audio/webm;codecs=opus')
    expect(stopTrack).toHaveBeenCalled()
    expect(onError).not.toHaveBeenCalled()
    expect(await screen.findByRole('button', { name: 'Speak your message' })).toBeEnabled()
  })

  it('discards the clip on cancel without transcribing', async () => {
    const onText = vi.fn()
    renderWithProviders(<VoiceInputButton onText={onText} onError={vi.fn()} />)

    fireEvent.click(screen.getByRole('button', { name: 'Speak your message' }))
    const button = await screen.findByRole('button', { name: 'Discard recording' })
    await act(async () => {
      fireEvent.click(button)
    })

    expect(await screen.findByRole('button', { name: 'Speak your message' })).toBeInTheDocument()
    expect(transcribe).not.toHaveBeenCalled()
    expect(onText).not.toHaveBeenCalled()
    expect(stopTrack).toHaveBeenCalled()
  })

  it('opens one microphone stream when clicked twice before permission resolves', async () => {
    let grant: (stream: unknown) => void = () => {}
    getUserMedia.mockImplementation(() => new Promise((resolve) => (grant = resolve)))
    renderWithProviders(<VoiceInputButton onText={vi.fn()} onError={vi.fn()} />)

    const mic = screen.getByRole('button', { name: 'Speak your message' })
    fireEvent.click(mic)
    fireEvent.click(mic)
    await act(async () => {
      grant({ getTracks: () => [{ stop: stopTrack }] })
    })

    expect(await screen.findByRole('button', { name: 'Stop and transcribe' })).toBeInTheDocument()
    expect(getUserMedia).toHaveBeenCalledTimes(1)
  })

  it('explains a blocked microphone', async () => {
    getUserMedia.mockRejectedValue(Object.assign(new Error('denied'), { name: 'NotAllowedError' }))
    const onError = vi.fn()
    renderWithProviders(<VoiceInputButton onText={vi.fn()} onError={onError} />)

    fireEvent.click(screen.getByRole('button', { name: 'Speak your message' }))
    await waitFor(() =>
      expect(onError).toHaveBeenCalledWith(
        "Microphone access is blocked. Allow it in your browser's site settings.",
      ),
    )
  })

  it('shows the translated API refusal when transcription fails', async () => {
    transcribe.mockRejectedValue({ response: { status: 502, data: { detail: 'The transcription service could not be reached.' } } })
    const onError = vi.fn()
    renderWithProviders(<VoiceInputButton onText={vi.fn()} onError={onError} />)

    fireEvent.click(screen.getByRole('button', { name: 'Speak your message' }))
    const button = await screen.findByRole('button', { name: 'Stop and transcribe' })
    await act(async () => {
      fireEvent.click(button)
    })
    await waitFor(() =>
      expect(onError).toHaveBeenCalledWith('The transcription service is not available right now.'),
    )
  })
})
