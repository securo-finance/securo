import { fireEvent, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { renderWithProviders } from '@/test/utils'

const { getSettings, updateSettings, status, list } = vi.hoisted(() => ({
  getSettings: vi.fn(),
  updateSettings: vi.fn(),
  status: vi.fn(),
  list: vi.fn(),
}))
vi.mock('@/lib/api', () => ({
  agents: { voiceInput: { getSettings, updateSettings, status }, connections: { list } },
}))
vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))

import { VoiceInputSettingsSection } from './voice-input-settings-section'

const conn = (id: string, name: string, kind: string) => ({ id, name, kind, default_model: null })

describe('VoiceInputSettingsSection', () => {
  beforeEach(() => {
    getSettings.mockReset().mockResolvedValue({ connection_id: null, model: null })
    updateSettings.mockReset().mockResolvedValue({ connection_id: 'c2', model: 'Systran/faster-whisper-small' })
    status.mockReset().mockResolvedValue({ enabled: false, connection_name: null, model: null })
    list.mockReset().mockResolvedValue([
      conn('c1', 'Home Ollama', 'ollama'),
      conn('c2', 'Home whisper', 'openai_compatible'),
      conn('c3', 'Claude', 'anthropic'),
      conn('c4', 'OpenAI', 'openai'),
    ])
  })

  it('offers only providers that can transcribe and saves the pick', async () => {
    renderWithProviders(<VoiceInputSettingsSection />)

    const select = await screen.findByLabelText('AI provider')
    await waitFor(() => expect(screen.getByRole('option', { name: 'Home whisper (openai_compatible)' })).toBeInTheDocument())
    expect(screen.getByRole('option', { name: 'OpenAI (openai)' })).toBeInTheDocument()
    expect(screen.queryByRole('option', { name: /Home Ollama/ })).not.toBeInTheDocument()
    expect(screen.queryByRole('option', { name: /Claude/ })).not.toBeInTheDocument()

    // What the server holds once saved: the section reads it back.
    let saved = { connection_id: null as string | null, model: null as string | null }
    updateSettings.mockImplementation(async (payload) => {
      saved = payload
      return payload
    })
    getSettings.mockImplementation(async () => saved)
    status.mockImplementation(async () =>
      saved.connection_id
        ? { enabled: true, connection_name: 'Home whisper', model: saved.model }
        : { enabled: false, connection_name: null, model: null },
    )

    fireEvent.change(select, { target: { value: 'c2' } })
    fireEvent.change(screen.getByLabelText('Transcription model'), { target: { value: ' Systran/faster-whisper-small ' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))

    await waitFor(() =>
      expect(updateSettings).toHaveBeenCalledWith({ connection_id: 'c2', model: 'Systran/faster-whisper-small' }),
    )
    // The section shows what is now in use, read back after the save.
    expect(await screen.findByText('Transcribing with Home whisper · Systran/faster-whisper-small')).toBeInTheDocument()
  })

  it('says when the providers cannot be read, instead of asking to add one', async () => {
    list.mockRejectedValue(new Error('500'))
    renderWithProviders(<VoiceInputSettingsSection />)
    expect(await screen.findByText('Your AI providers could not be read.', {}, { timeout: 4000 })).toBeInTheDocument()
    expect(screen.queryByText(/needs an OpenAI or OpenAI-compatible provider/)).not.toBeInTheDocument()
  })

  it('needs a model spelled out for a self-hosted provider', async () => {
    renderWithProviders(<VoiceInputSettingsSection />)
    const select = await screen.findByLabelText('AI provider')
    await waitFor(() => expect(screen.getByRole('option', { name: 'Home whisper (openai_compatible)' })).toBeInTheDocument())
    await waitFor(() => expect(screen.getByRole('button', { name: 'Save' })).toBeEnabled())

    fireEvent.change(select, { target: { value: 'c2' } })
    expect(screen.getByRole('button', { name: 'Save' })).toBeDisabled()

    fireEvent.change(select, { target: { value: 'c4' } })
    expect(screen.getByRole('button', { name: 'Save' })).toBeEnabled()
  })

  it('starts a newly picked provider from an empty model', async () => {
    getSettings.mockResolvedValue({ connection_id: 'c4', model: 'whisper-1' })
    renderWithProviders(<VoiceInputSettingsSection />)
    const select = await screen.findByLabelText('AI provider')
    await waitFor(() => expect(screen.getByLabelText('Transcription model')).toHaveValue('whisper-1'))

    // whisper-1 belongs to OpenAI; the self-hosted server needs its own name.
    fireEvent.change(select, { target: { value: 'c2' } })
    expect(screen.getByLabelText('Transcription model')).toHaveValue('')
    expect(screen.getByRole('button', { name: 'Save' })).toBeDisabled()

    // Back to the saved provider, back to its saved model.
    fireEvent.change(select, { target: { value: 'c4' } })
    expect(screen.getByLabelText('Transcription model')).toHaveValue('whisper-1')
  })

  it('says when the saved choice cannot be read, instead of showing Off', async () => {
    getSettings.mockRejectedValue(new Error('500'))
    renderWithProviders(<VoiceInputSettingsSection />)
    expect(await screen.findByText('The voice input settings could not be read.', {}, { timeout: 4000 })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Save' })).toBeDisabled()
    getSettings.mockResolvedValue({ connection_id: null, model: null })
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    await waitFor(() => expect(screen.getByRole('button', { name: 'Save' })).toBeEnabled())
  })

  it('points to the providers page when none can transcribe', async () => {
    list.mockResolvedValue([conn('c1', 'Home Ollama', 'ollama')])
    renderWithProviders(<VoiceInputSettingsSection />)

    expect(await screen.findByText(/needs an OpenAI or OpenAI-compatible provider/)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Save' })).not.toBeInTheDocument()
  })

  it('shows what is in use', async () => {
    status.mockResolvedValue({ enabled: true, connection_name: 'Home whisper', model: 'whisper-1' })
    renderWithProviders(<VoiceInputSettingsSection />)
    expect(await screen.findByText('Transcribing with Home whisper · whisper-1')).toBeInTheDocument()
  })
})
